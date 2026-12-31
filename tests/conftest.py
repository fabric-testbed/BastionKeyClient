import atexit
import importlib.util
import logging
import sys
from pathlib import Path

import pytest
import responses

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

HOST = "https://coreapi.invalid"
URL = HOST + "/bastionkeys"
TOKEN_ID = "0123456789abcdef"
TOKEN_SECRET = "tokenSECRETpart_with_underscore"
TOKEN = f"fabt_{TOKEN_ID}_{TOKEN_SECRET}"
SECRET = "legacySECRETvalue"
OLD_TIMESTAMP = "2026-01-02 03:04:05+0000"


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in ("UIS_API_TOKEN_FILE", "UIS_API_TOKEN", "UIS_API_SECRET", "UIS_API_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def http():
    """Any request that is not registered raises ConnectionError, nothing reaches the network"""
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        yield mock


class Runner:
    """Runs main() of the script against a temporary configuration"""

    def __init__(self, module, tmp_path):
        self.module = module
        self.tmp_path = tmp_path
        self.timestamp = tmp_path / "timestamp"
        self.timestamp.write_text(OLD_TIMESTAMP)
        self.extra_vars = tmp_path / "users.json"
        self.log = tmp_path / "client.log"
        (tmp_path / "exclude").write_text("root")
        (tmp_path / "home").mkdir()
        self.playbook_runs = []
        self.playbook_status = 0
        self.scans = []
        self.config = {
            "UIS_HOST_URL": HOST,
            "TIMESTAMP_FILE": self.timestamp,
            "LOCK_FILE": tmp_path / "lock",
            "EXTRA_VARS_FILE": self.extra_vars,
            "LOG_FILE": self.log,
            "EXCLUDE_LIST_FILE": tmp_path / "exclude",
            "HOME_PREFIX": tmp_path / "home",
        }

    def __call__(self, *args, **config):
        """Return the exit code"""
        env = self.tmp_path / "env"
        merged = {**self.config, **config}
        env.write_text("".join(f"{k}='{v}'\n" for k, v in merged.items() if v is not None))
        try:
            self.module.main(["-c", str(env), *args])
        except SystemExit as e:
            return e.code
        finally:
            if self.module.lock:
                self.module.lock.release()
        return 0


@pytest.fixture
def run(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("update_bastion_keys",
                                                  ROOT / "utilities" / "update_bastion_keys.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    atexit.unregister(module.exit_handler)
    runner = Runner(module, tmp_path)

    def run_command(**kwargs):
        runner.playbook_runs.append(runner.extra_vars.read_text())
        return "", "", runner.playbook_status

    real_scan = module.HomedirScanner.scan

    def scan(self):
        runner.scans.append(self.home_prefix)
        return real_scan(self)

    monkeypatch.setattr(module.ansible_runner, "run_command", run_command)
    monkeypatch.setattr(module.HomedirScanner, "scan", scan)
    monkeypatch.setenv("ANSIBLE_CONFIG", "")

    logger = logging.getLogger("bastion-key-client")
    before = list(logger.handlers)
    yield runner
    for handler in [h for h in logger.handlers if h not in before]:
        logger.removeHandler(handler)
        handler.close()
