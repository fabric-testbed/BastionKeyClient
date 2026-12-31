import http.server
import json
import logging
import threading

import pytest
import requests

from bastion_key_client.core_api import (ConfigError, Credential, FetchError, fetch_bastion_keys,
                                         load_credential, parse_ssl_validate, parse_timeout)
from conftest import HOST, SECRET, TOKEN, TOKEN_ID, TOKEN_SECRET, URL

OTHER_TOKEN = "fabt_fedcba9876543210_other"
OK = {"results": [], "size": 0, "status": 200}


# --- credentials

def test_token_file_is_read_and_stripped(tmp_path):
    path = tmp_path / "token"
    path.write_text(f"  {TOKEN}\r\n\n")
    credential = load_credential({"UIS_API_TOKEN_FILE": str(path)})
    assert credential.token == TOKEN
    assert credential.token_id == TOKEN_ID


def test_token_variable_is_stripped():
    assert load_credential({"UIS_API_TOKEN": f" {TOKEN} "}).token == TOKEN


def test_token_file_wins_over_variable_and_secret(tmp_path):
    path = tmp_path / "token"
    path.write_text(TOKEN)
    credential = load_credential({"UIS_API_TOKEN_FILE": str(path), "UIS_API_TOKEN": OTHER_TOKEN,
                                  "UIS_API_SECRET": SECRET})
    assert credential == Credential(token=TOKEN)


def test_environment_is_a_fallback_for_the_config(tmp_path, monkeypatch):
    monkeypatch.setenv("UIS_API_TOKEN", TOKEN)
    assert load_credential({"UIS_API_SECRET": SECRET}).token == TOKEN
    assert load_credential({"UIS_API_TOKEN": OTHER_TOKEN}).token == OTHER_TOKEN
    path = tmp_path / "token"
    path.write_text(TOKEN)
    monkeypatch.setenv("UIS_API_TOKEN_FILE", str(path))
    assert load_credential({"UIS_API_TOKEN": OTHER_TOKEN}).token == TOKEN


def test_secret_is_used_without_a_token():
    assert load_credential({"UIS_API_SECRET": SECRET, "UIS_API_TOKEN": ""}) == Credential(secret=SECRET)


def test_secret_use_is_warned_about(caplog):
    load_credential({"UIS_API_SECRET": SECRET, "UIS_API_TOKEN_FILE": ""})
    assert "UIS_API_SECRET. It is deprecated" in caplog.text
    assert SECRET not in caplog.text
    caplog.clear()
    load_credential({"UIS_API_TOKEN": TOKEN, "UIS_API_SECRET": SECRET})
    assert "deprecated" not in caplog.text


@pytest.mark.parametrize("mode, warned", [(0o600, False), (0o400, False), (0o640, True), (0o604, True)])
def test_token_file_open_to_others_is_warned_about(mode, warned, tmp_path, caplog):
    path = tmp_path / "token"
    path.write_text(TOKEN)
    path.chmod(mode)
    assert load_credential({"UIS_API_TOKEN_FILE": str(path)}).token == TOKEN
    assert ("accessible by group or others" in caplog.text) is warned
    assert TOKEN_SECRET not in caplog.text


def test_no_credential():
    with pytest.raises(ConfigError):
        load_credential({})


@pytest.mark.parametrize("value", [
    TOKEN_SECRET,
    f"fabt_{TOKEN_ID}_",
    f"fabt_{TOKEN_ID}",
    f"fabt_{TOKEN_ID[:-1]}_{TOKEN_SECRET}",
    f"fabt_{TOKEN_ID}0_{TOKEN_SECRET}",
    f"fabt_{TOKEN_ID[:-1]}g_{TOKEN_SECRET}",
    f"FABT_{TOKEN_ID}_{TOKEN_SECRET}",
    f"Bearer {TOKEN}",
    f"{TOKEN}\n{TOKEN}",
    f"{TOKEN}\u00e9",
    "   ",
])
def test_malformed_token_is_refused_without_falling_back(value, tmp_path):
    path = tmp_path / "token"
    path.write_text(value, encoding="utf-8")
    for setting in ({"UIS_API_TOKEN": value}, {"UIS_API_TOKEN_FILE": str(path)}):
        with pytest.raises(ConfigError) as e:
            load_credential({**setting, "UIS_API_SECRET": SECRET})
        assert TOKEN_SECRET not in str(e.value)


@pytest.mark.parametrize("content", [None, b"", b" \n", b"\xff\xfe\x00"])
def test_unusable_token_file_is_refused_without_falling_back(content, tmp_path):
    path = tmp_path / "token"
    if content is not None:
        path.write_bytes(content)
    with pytest.raises(ConfigError):
        load_credential({"UIS_API_TOKEN_FILE": str(path), "UIS_API_TOKEN": TOKEN, "UIS_API_SECRET": SECRET})


def test_credential_repr_and_str_hide_the_value():
    for credential in (Credential(token=TOKEN), Credential(secret=SECRET)):
        assert TOKEN_SECRET not in f"{credential} {credential!r}"
        assert SECRET not in f"{credential} {credential!r}"


# --- settings

@pytest.mark.parametrize("value, expected", [
    (None, True), ("", True), ("True", True), ("true", True), ("TRUE", True), ("1", True), ("yes", True),
    ("False", False), ("false", False), ("0", False), ("No", False), (" no ", False), ("maybe", True),
])
def test_parse_ssl_validate(value, expected, caplog):
    assert parse_ssl_validate(value) is expected
    assert ("NOT verified" in caplog.text) is not expected


def test_parse_timeout():
    assert parse_timeout(None) == 30
    assert parse_timeout("2.5") == 2.5
    for bad in ("0", "-1", "nan", "inf", "soon"):
        with pytest.raises(ConfigError):
            parse_timeout(bad)


# --- request

def test_bearer_header_and_no_secret(http):
    http.get(URL, json=OK)
    assert fetch_bastion_keys(HOST, Credential(token=TOKEN), "then") == OK
    request = http.calls[0].request
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert request.params == {"since_date": "then"}


def test_token_over_plain_http_is_warned_about(http, caplog):
    plain = HOST.replace("https://", "http://")
    http.get(URL, json=OK)
    http.get(plain + "/bastionkeys", json=OK)
    fetch_bastion_keys(HOST, Credential(token=TOKEN), "then")
    fetch_bastion_keys(plain, Credential(secret=SECRET), "then")
    assert "unencrypted" not in caplog.text
    fetch_bastion_keys(plain, Credential(token=TOKEN), "then")
    assert "the token is sent unencrypted" in caplog.text


def test_netrc_does_not_replace_the_bearer_header(http, tmp_path, monkeypatch):
    netrc = tmp_path / "netrc"
    netrc.write_text("default login someone password something\n")
    monkeypatch.setenv("NETRC", str(netrc))
    http.get(URL, json=OK)
    fetch_bastion_keys(HOST, Credential(token=TOKEN), "then")
    assert http.calls[0].request.headers["Authorization"] == f"Bearer {TOKEN}"


def test_secret_fallback_has_no_authorization_header(http):
    http.get(URL, json=OK)
    fetch_bastion_keys(HOST + "/", Credential(secret=SECRET), "then")
    request = http.calls[0].request
    assert "Authorization" not in request.headers
    assert request.params == {"secret": SECRET, "since_date": "then"}


def test_timeout_and_verification_are_passed_on(http):
    http.get(URL, json=OK)
    fetch_bastion_keys(HOST, Credential(token=TOKEN), "then")
    fetch_bastion_keys(HOST, Credential(token=TOKEN), "then", verify_ssl=False, timeout=5)
    assert [c.request.req_kwargs["timeout"] for c in http.calls] == [30, 5]
    assert [c.request.req_kwargs["verify"] for c in http.calls] == [True, False]


def test_redirect_is_a_failure_and_not_followed(http):
    http.get(URL, status=302, headers={"Location": "https://elsewhere.invalid/"})
    with pytest.raises(FetchError, match="302"):
        fetch_bastion_keys(HOST, Credential(token=TOKEN), "then")
    assert len(http.calls) == 1


def test_exception_does_not_carry_the_url(http):
    http.get(URL, body=requests.ConnectionError(f"Max retries exceeded with url: /bastionkeys?secret={SECRET}"))
    with pytest.raises(FetchError) as e:
        fetch_bastion_keys(HOST, Credential(secret=SECRET), "then")
    assert SECRET not in str(e.value)
    assert e.value.__suppress_context__


@pytest.fixture
def local_api(monkeypatch):
    """A real HTTP server on the loopback interface, so that urllib3 itself writes the log lines"""
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            body = json.dumps(OK).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    monkeypatch.setenv("NO_PROXY", "*")
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    server.seen = seen
    server.url = f"http://127.0.0.1:{server.server_port}"
    yield server
    server.shutdown()
    server.server_close()
    thread.join()


def test_real_requests_leave_no_credential_in_the_logs(local_api, caplog):
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="urllib3.connectionpool")
    assert fetch_bastion_keys(local_api.url, Credential(secret=SECRET), "then") == OK
    assert fetch_bastion_keys(local_api.url, Credential(token=TOKEN), "then") == OK
    # both arrived as intended, and the token request carried no secret
    assert local_api.seen == [(f"/bastionkeys?since_date=then&secret={SECRET}", None),
                              ("/bastionkeys?since_date=then", f"Bearer {TOKEN}")]
    # urllib3 logged both requests, with the query string redacted
    assert "/bastionkeys?since_date=then&secret=REDACTED" in caplog.text
    assert '"GET /bastionkeys?since_date=then HTTP' in caplog.text
    assert SECRET not in caplog.text
    assert TOKEN_SECRET not in caplog.text


def test_real_connection_failure_leaves_no_credential_in_the_logs(local_api, caplog):
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="urllib3.connectionpool")
    local_api.shutdown()
    local_api.server_close()  # nothing listens on the port any more
    for credential in (Credential(secret=SECRET), Credential(token=TOKEN)):
        with pytest.raises(FetchError) as e:
            fetch_bastion_keys(local_api.url, credential, "then", timeout=5)
        assert "ConnectionError" in str(e.value)
        assert SECRET not in str(e.value) + caplog.text
        assert TOKEN_SECRET not in str(e.value) + caplog.text
    assert local_api.seen == []
