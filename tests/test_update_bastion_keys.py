import json
import logging
import os
import stat
from datetime import datetime, timedelta, timezone

import pytest
import requests

from conftest import OLD_TIMESTAMP, SECRET, TOKEN, TOKEN_ID, TOKEN_SECRET, URL

KEY = {"gecos": "Jo Doe", "login": "jdoe", "public_openssh": "ssh-rsa AAAA comment", "status": "active"}
FORMAT = "%Y-%m-%d %H:%M:%S%z"
CONFIG_ERROR, FETCH_ERROR, PLAYBOOK_ERROR = -1, -3, -4

FAILURES = {
    "401": dict(status=401, json={"errors": []}),
    "403": dict(status=403, json={"errors": []}),
    "429 from nginx": dict(status=429, body="<html>429 Too Many Requests</html>", content_type="text/html"),
    "500": dict(status=500, body="oops"),
    "500 with results": dict(status=500, json={"results": [KEY], "size": 1, "status": 200}),
    "redirect": dict(status=302, headers={"Location": URL}),
    "invalid JSON": dict(status=200, body="<html></html>"),
    "empty body": dict(status=200, body=""),
    "missing results": dict(status=200, json={"size": 0, "status": 200}),
    "null results": dict(status=200, json={"results": None}),
    "JSON list": dict(status=200, json=[]),
    "connection error": dict(body=requests.ConnectionError(f"url: /bastionkeys?secret={SECRET}")),
    "connect timeout": dict(body=requests.ConnectTimeout(f"url: /bastionkeys?secret={SECRET}")),
    "read timeout": dict(body=requests.ReadTimeout(f"url: /bastionkeys?secret={SECRET}")),
}


def ok(*keys):
    return {"results": list(keys), "size": len(keys), "status": 200}


def assert_nothing_happened(run):
    assert run.timestamp.read_text() == OLD_TIMESTAMP
    assert run.playbook_runs == []
    assert run.scans == []
    assert not run.extra_vars.exists()


@pytest.mark.parametrize("credential", [{"UIS_API_TOKEN": TOKEN}, {"UIS_API_SECRET": SECRET}],
                         ids=["token", "secret"])
@pytest.mark.parametrize("reply", FAILURES.values(), ids=FAILURES.keys())
def test_failed_fetch_changes_nothing(run, http, reply, credential):
    http.get(URL, **reply)
    assert run(**credential) == FETCH_ERROR
    assert_nothing_happened(run)
    assert len(http.calls) == 1  # no retries
    log = run.log.read_text()
    if "status" in reply:
        assert f"HTTP status {reply['status']}" in log
    assert (TOKEN_ID in log) == ("UIS_API_TOKEN" in credential)


def test_failure_does_not_create_a_timestamp(run, http):
    run.timestamp.unlink()
    http.get(URL, status=401)
    assert run(UIS_API_TOKEN=TOKEN) == FETCH_ERROR
    assert not run.timestamp.exists()


@pytest.mark.parametrize("config", [
    {},
    {"UIS_API_TOKEN": "not-a-token", "UIS_API_SECRET": SECRET},
    {"UIS_API_TOKEN_FILE": "/nonexistent/token", "UIS_API_SECRET": SECRET},
    {"UIS_API_TOKEN": TOKEN, "EXCLUDE_LIST_FILE": None},
    {"UIS_API_TOKEN": TOKEN, "UIS_API_TIMEOUT": "never"},
], ids=["no credential", "malformed token", "unreadable token file", "no exclude list", "bad timeout"])
def test_configuration_error_stops_before_the_request(run, http, config):
    assert run(**config) == CONFIG_ERROR
    assert_nothing_happened(run)
    assert len(http.calls) == 0
    assert "ERROR" in run.log.read_text()


def test_success_runs_playbook_and_saves_the_pre_request_time(run, http, monkeypatch):
    clock = [datetime(2026, 5, 6, 7, 8, 9, tzinfo=timezone.utc)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    def reply(request):
        assert run.timestamp.read_text() == OLD_TIMESTAMP
        clock[0] += timedelta(seconds=20)  # a slow answer
        return 200, {}, json.dumps(ok(KEY))

    monkeypatch.setattr(run.module, "datetime", Clock)
    http.add_callback("GET", URL, callback=reply)
    assert run(UIS_API_TOKEN=TOKEN, UIS_API_SECRET=SECRET) == 0

    assert http.calls[0].request.params == {"since_date": OLD_TIMESTAMP}
    assert run.timestamp.read_text() == "2026-05-06 07:08:09+0000"
    (extra_vars,) = run.playbook_runs
    (user,) = json.loads(extra_vars)["community"]["experimenter"]
    assert user["username"] == "jdoe"
    assert user["ssh_key"] == [{"key": KEY["public_openssh"], "state": "present"}]


def test_success_without_changes_advances_the_timestamp(run, http):
    http.get(URL, json=ok())
    assert run(UIS_API_SECRET=SECRET) == 0
    assert run.scans and not run.playbook_runs
    assert run.timestamp.read_text() != OLD_TIMESTAMP


def test_crash_after_the_request_keeps_the_timestamp(run, http, monkeypatch):
    def crash(**kwargs):
        raise RuntimeError("no ansible-playbook")
    monkeypatch.setattr(run.module.ansible_runner, "run_command", crash)
    http.get(URL, json=ok(KEY))
    with pytest.raises(RuntimeError):
        run(UIS_API_TOKEN=TOKEN)
    assert run.timestamp.read_text() == OLD_TIMESTAMP


@pytest.mark.parametrize("content", ["", "garbage", None])
def test_unusable_timestamp_uses_the_backoff_period(run, http, content):
    run.timestamp.unlink() if content is None else run.timestamp.write_text(content)
    http.get(URL, json=ok())
    assert run(UIS_API_TOKEN=TOKEN, BACKOFF_PERIOD=60) == 0
    since = datetime.strptime(http.calls[0].request.params["since_date"], FORMAT)
    age = datetime.now(timezone.utc) - since
    assert timedelta(minutes=59) < age < timedelta(minutes=62)


def test_malformed_entries_do_not_stop_the_others(run, http):
    bad = [{"login": "nokey"}, {**KEY, "login": "short", "public_openssh": "ssh-rsa"},
           {**KEY, "login": "nogecos", "gecos": None}, "text", {**KEY, "login": None}]
    http.get(URL, json=ok(*bad, KEY))
    assert run(UIS_API_TOKEN=TOKEN) == 0
    users = json.loads(run.playbook_runs[0])["community"]["experimenter"]
    assert [u["username"] for u in users] == ["jdoe"]


def test_test_mode_writes_the_file_but_does_not_run_the_playbook(run, http):
    http.get(URL, json=ok(KEY))
    assert run("-t", UIS_API_TOKEN=TOKEN) == 0
    assert run.playbook_runs == []
    assert run.extra_vars.exists()
    assert run.timestamp.read_text() == OLD_TIMESTAMP


def test_test_mode_does_not_create_a_timestamp(run, http):
    run.timestamp.unlink()
    http.get(URL, json=ok())
    assert run("-t", UIS_API_TOKEN=TOKEN) == 0
    assert not run.timestamp.exists()


def test_failed_playbook_is_repeated_until_it_succeeds(run, http):
    http.get(URL, json=ok(KEY))
    run.playbook_status = 2
    for _ in range(2):
        assert run(UIS_API_TOKEN=TOKEN) == PLAYBOOK_ERROR
        assert run.timestamp.read_text() == OLD_TIMESTAMP
        assert "jdoe" in run.extra_vars.read_text()
    assert "ERROR - Ansible playbook failed with status 2" in run.log.read_text()

    run.playbook_status = 0
    assert run(UIS_API_TOKEN=TOKEN) == 0
    assert [c.request.params["since_date"] for c in http.calls] == [OLD_TIMESTAMP] * 3
    assert run.timestamp.read_text() != OLD_TIMESTAMP
    assert not run.extra_vars.exists()


def test_token_from_the_environment_does_not_reach_the_playbook(run, http, monkeypatch):
    seen = []
    mocked = run.module.ansible_runner.run_command

    def run_command(**kwargs):
        seen.append(os.environ.get("UIS_API_TOKEN"))
        return mocked(**kwargs)

    monkeypatch.setattr(run.module.ansible_runner, "run_command", run_command)
    monkeypatch.setenv("UIS_API_TOKEN", TOKEN)
    http.get(URL, json=ok(KEY))
    assert run() == 0
    assert http.calls[0].request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert seen == [None]


@pytest.mark.parametrize("args", [(), ("-d",)], ids=["normal", "debug"])
@pytest.mark.parametrize("reply", [dict(json=ok(KEY)), *FAILURES.values()], ids=["success", *FAILURES.keys()])
@pytest.mark.parametrize("config", [
    {"UIS_API_TOKEN": TOKEN, "UIS_API_SECRET": SECRET},
    {"UIS_API_SECRET": SECRET},
    {"UIS_API_TOKEN": TOKEN + " x", "UIS_API_SECRET": SECRET},
], ids=["token", "secret", "malformed token"])
def test_no_secret_material_is_logged(run, http, caplog, capfd, config, reply, args):
    caplog.set_level(logging.DEBUG)
    http.get(URL, **reply)
    run(*args, **config)
    out, err = capfd.readouterr()
    everything = caplog.text + out + err + (run.log.read_text() if run.log.exists() else "")
    assert everything
    assert TOKEN_SECRET not in everything
    assert SECRET not in everything


def test_state_files_are_written_with_private_mode(run, http):
    http.get(URL, json=ok(KEY))
    assert run("-t", UIS_API_TOKEN=TOKEN) == 0
    assert stat.S_IMODE(run.extra_vars.stat().st_mode) == 0o600
    http.get(URL, json=ok())
    assert run(UIS_API_TOKEN=TOKEN) == 0
    assert stat.S_IMODE(run.timestamp.stat().st_mode) == 0o600
