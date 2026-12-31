import configparser
import os
import subprocess
import sys
from pathlib import Path

import ansible.plugins.callback

from conftest import ROOT

CFG = ROOT / "bastion_key_client" / "ansible" / "fabric-bastion" / "ansible.cfg"

PLAYBOOK = """
- hosts: localhost
  connection: local
  gather_facts: no
  tasks:
    - debug:
        msg: {first: 1, second: 2}
"""


def test_callbacks_are_part_of_ansible_core():
    """Callbacks from collections come and go with the version of the ansible package"""
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(CFG)
    defaults = parser["defaults"]
    names = [defaults["stdout_callback"]]
    names += [n.strip() for n in defaults.get("callbacks_enabled", "").split(",") if n.strip()]
    plugins = Path(ansible.plugins.callback.__file__).parent
    for name in names:
        assert (plugins / f"{name.removeprefix('ansible.builtin.')}.py").is_file(), \
            f"callback {name} is not in ansible-core"


def test_playbook_runs_with_the_packaged_config(tmp_path):
    playbook = tmp_path / "playbook.yml"
    playbook.write_text(PLAYBOOK)
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANSIBLE_")}
    env.update(ANSIBLE_CONFIG=str(CFG), ANSIBLE_LOG_PATH=str(tmp_path / "ansible.log"),
               ANSIBLE_LOCAL_TEMP=str(tmp_path / "tmp"), ANSIBLE_NOCOLOR="1",
               PATH=os.pathsep.join([str(Path(sys.executable).parent), env.get("PATH", "")]))
    result = subprocess.run(["ansible-playbook", "-i", "localhost,", str(playbook)], env=env,
                            cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    # YAML, not JSON
    assert "first: 1" in result.stdout
    assert '"first"' not in result.stdout
