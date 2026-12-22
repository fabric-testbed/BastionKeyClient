![PyPI](https://img.shields.io/pypi/v/bastion-key-client?style=plastic)


# BastionKeyClient
Client for automatically managing SSH keys in bastion hosts

## Release notes

### 1.10.0
- Authenticates to CoreAPI with a managed service token sent as `Authorization: Bearer`. The `UIS_API_SECRET`
  query parameter remains as a fallback for when no token is configured.
- A failed API call now stops the run with a non-zero exit code: no home directory scan, no playbook, and
  the saved timestamp stays where it was so that the next run repeats the query.
- A failed Ansible playbook now exits with code 252, keeps the extra-vars file and leaves the timestamp where it was.
- `-t` no longer advances the timestamp.
- The built-in `ansible.cfg` no longer uses the `yaml` callback, which was removed from recent Ansible releases and
  stopped the playbook from running at all.
- `UIS_HOST_SSL_VALIDATE` is case-insensitive. See [Upgrading to 1.10.0](#upgrading-to-1100).
- Added a request timeout (`UIS_API_TIMEOUT`).
- Raised the minimum versions of `requests`, `urllib3`, `filelock` and `python-dotenv` past known advisories.
- Logs a warning when the legacy `UIS_API_SECRET` is used, when the token file is accessible by group or others,
  and when a token is sent to an address that is not `https://`.
- A token set as `UIS_API_TOKEN` in the process environment is no longer passed on to the Ansible playbook.

### 1.9.0
- Removed vulnerable Authlib dependency (CVE-2026-27962).
- Slimmed `requirements.txt` to direct dependencies with refreshed minimum versions.
- Bumped `python_requires` to `>=3.10`.

## Requirements.

Python 3.10+, Ansible 9.0+ (installed automatically as a dependency)

## Principle of operation
The script is designed to be run as a cron job/systemd timer from every bastion host
UIS/CoreAPI (*UIS* name is used throughout the document, however the new permanent name
of the service is CoreAPI). CoreAPI maintains nearly drop-in compatibility with UIS, which
has been deprecated.

The scripts periodically interrogates `bastionkeys` endpoint for new and expired bastion SSH keys. 
It then uses [Ansible](bastion_key_client/ansible/README.md) to update ~/.ssh/authorized_keys file for each
user whose key has changed, creating user accounts if necessary. 
In addition to avoid stale keys it checks the comments on the keys which have
their expiration date encoded as `..._(2021-11-11 11:11:11+0000)_` and expires/removes those as well.

UIS/CoreAPI provides the keys including the comment-encoded expiration date, login and full name of
each affected user as part of the return of the `bastionkeys_get` endpoint. 

The script saves the query time of its last successful run as UTC timestamp in a file and uses that as a parameter in the next
invocation. If the API call or the playbook fails, or in test mode (`-t`), the file is left alone. If no valid file exists it uses a preconfigured _backoff_ period to scan for keys. 

The script can reach into any home directory avoiding those that are
specified on a special exclude list as part of its configuration. 
It is assumed accounts listed there do not require automatic key rotation via UIS. 

In addition the script uses a `prejudice` setting to decide how to deal with keys found in ~/.ssh/authorized_keys
that do not have expiration timestamps in the comments. If True, those keys are removed when they are found,
if False they are left alone. 

Formally, the script runs in stages:

1. Execute a call against `bastionkeys_get` and get a list of new and expired keys
2. Collect all new keys and user accounts
3. Scan allowed home directories for expired keys and build a list of keys that need to be expired by appending to 
the list of expired keys received from UIS/CoreAPI
4. Create a single configuration file for the Ansible role with accounts and keys
to be added and removed
5. Execute the ansible playbook to affect the changes

## Design, packaging, permissions and deployment considerations

While it is possible to design the script to run fully remotely, it is more efficient
to have it run locally, since it needs to scan the contents of multiple 
/home/.../.ssh/authorized_keys files on the bastion host itself (in Stage 3).

Since the script must modify the state of the bastion host's /etc/passwd, /etc/group and 
/home/.../.ssh/authorized_keys, it runs native to the bastion host (not in a container).
The script does not run on the root account. The script runs with sufficient privilege to
see/modify inside /home/.../.ssh/authorized_keys of all accounts and is able to sudo via 
[Ansible](bastion_key_client/ansible/README.md) playbooks to modify create new accounts. 

It is assumed that Python3, Ansible (built-in and posix packages) are installed and available
to the user executing the script (Ansible is installed as a dependency).

## Directory Structure and Dev Installation

Note: the client no longer relies on auto-generated Swagger client stubs and invokes the CoreAPI directly.

To push Bastion Key Client to PyPi, do
```shell
$ rm dist/*
$ python -m build
$ twine upload dist/*
```
from the top level directory

## Production installation and invocation

Since the script must be executed as sudo, it is recommended that the script package is
installed via sudo (Ansible is installed automatically as a dependency):
```bash
$ sudo pip3 install bastion-key-client
```

If deploying as non root, it is recommended that `/usr/local/bin` is added to `secure_path` in `/etc/sudoers/` 
or else the script is symlinked to `/usr/bin` (a more secure approach). The script can then be invoked 
(using absolute paths, after creating appropriate configuration files):
```
$ sudo /usr/local/bin/update_bastion_keys.py -c /home/vagrant/bastion-env
```
For crontab deployment, remember that cron jobs have no access to environment variables, including PATH
so be sure to add /usr/local/bin to PATH for crontab configuration:
```
PATH=/bin:/sbin/:/usr/bin:/usr/sbin:/usr/local/bin
* * * * * /usr/local/bin/update_bastion_keys.py -c /root/.update_bastion_keys.env
```
or alternatively
```
* * * * * export PATH=/usr/bin:/usr/local/bin; /usr/local/bin/update_bastion_keys.py -c /root/.update_bastion_keys.env
```

Note that SSHd must be configured to disallow SCP and SFTP for all users whose keys are managed by this script 
otherwise they can manipulate allowed keys outside of the control of UIS. Additionally TTY creation must be
disallowed  (selectively for accounts managed by this script or globally for the host) in order to prevent 
users from logging into the bastion host and directly manipulating the keys. The following options can be used 
in `sshd_config`: 

```
X11Forwarding no
PermitTTY no
```
## Configuration

The behavior of the script is configured largely via a `.env` file (formatted as a set of Bash
variable assignments). The filename is assumed to be `.env` unless `-c` option is used. The
following parameters can be specified:

| Parameter name        | (M)andatory or (O)ptional | Default value               | Notes                                                                                                                                                         |
|-----------------------|---------------------------|-----------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------|
| UIS_HOST_URL          | O                         | https://127.0.0.1:8443/     | UIS/CoreAPI URL                                                                                                                                               |
| UIS_HOST_SSL_VALIDATE | O                         | True                        | UIS/CoreAPI SSL validation, case-insensitive: `true`/`1`/`yes` or `false`/`0`/`no`. Anything else leaves it on. A warning is logged when it is off            |
| UIS_API_TOKEN_FILE    | O (preferred)             |                             | Path to a file holding the CoreAPI service token (`fabt_...`). Wins over `UIS_API_TOKEN`. Can also be set in the process environment                          |
| UIS_API_TOKEN         | O                         |                             | The CoreAPI service token itself. Can also be set in the process environment                                                                                  |
| UIS_API_SECRET        | O                         |                             | Legacy UIS/CoreAPI secret string, used only if no token is configured. One of the three credentials must be present                                           |
| UIS_API_TIMEOUT       | O                         | 30                          | Request timeout in seconds. Can also be set in the process environment                                                                                        |
| TIMESTAMP_FILE        | O                         | /var/lib/bastion-key-client/bastion-timestamp|                                                                                                                                                               |
| LOCK_FILE             | O                         | /run/bastion-key-client/bastion-timestamp.lock |                                                                                                                                                               |
| LOG_FILE              | O                         | stdout                      | Can be 'stdout' or a file name                                                                                                                                | 
| EXTRA_VARS_FILE       | O                         | /var/lib/bastion-key-client/bastion-users.json     | File to which --extra-vars (account and key information) of the Ansible role are saved prior to execution. Normally deleted after completion.                 |
| BACKOFF_PERIOD        | O                         | 1440                        | In minutes                                                                                                                                                    | 
| EXCLUDE_LIST_FILE     | M                         |                             | Exclude home directories of these users (white space separated). To serve as a reminder, no default is provided, script exits with an error if not specified. |
| HOME_PREFIX           | O                         | /home                       |
| WITH_PREJUDICE        | O                         | False                       | If `True` remove keys that don't have a timestamp                                                                                                             |

### Exit codes

| Code | Meaning                                                                                            |
|------|----------------------------------------------------------------------------------------------------|
| 0    | Success: the changes were applied, or there were none (with `-t`: the extra-vars file was written if needed) |
| 1    | Unexpected error (Python traceback on stderr)                                                      |
| 2    | Invalid command line                                                                               |
| 252  | The Ansible playbook failed. The extra-vars file is kept for inspection, the next run repeats the query |
| 253  | The API call failed. Nothing was changed, the next run repeats the query                           |
| 254  | Another instance holds the lock file                                                               |
| 255  | Configuration error, including a missing, unreadable or malformed credential                       |

After code 252 or 253 the timestamp is not advanced. If the failure persists, every run repeats the same, growing time
window until the cause is fixed: the changes stay queued, but one account that makes the playbook fail can hold up the updates
for everybody else. Monitor for these codes, especially when cron output is discarded. For 252, look at
`EXTRA_VARS_FILE` (overwritten by the next run) and at the Ansible log.

The role ignores errors on individual keys (`ignore_errors` on the `authorized_key` task), so a key that could not be added
or removed does not produce code 252. It only shows up in the Ansible log.

## Upgrading to 1.10.0

1. Put the token in a file readable by root only, for example:
   ```bash
   $ sudo install -m 600 -o root -g root /dev/null /etc/bastion-key-client.token
   $ sudoedit /etc/bastion-key-client.token
   ```
   Keep this file mode 600 and owned by root (or by the account that runs the script, if that isn't root).
2. Add `UIS_API_TOKEN_FILE=/etc/bastion-key-client.token` to the `.env` file. `UIS_API_SECRET` can stay for now:
   it is not sent while a token is configured, and it is **not** used if the token is unreadable, malformed or
   rejected by the server.
3. Confirm that it works: the log should show `Using time ... to query UIS/CoreAPI with token id ...` followed by
   `Retrieved ... keys`, and the exit code should be 0. Checking with `-t` is safe with the live `.env` file:
   it applies nothing and does not advance the timestamp, so the next normal run still fetches the same changes. It does take
   the lock, so a cron run that starts meanwhile may exit with code 254, and it writes `EXTRA_VARS_FILE`.
4. Remove `UIS_API_SECRET` from the `.env` file.

**Check `UIS_HOST_SSL_VALIDATE` before upgrading.** Earlier versions verified the server certificate only if the value
was exactly `True`; `true`, `1` or `yes` silently turned verification off. These now turn it on, so a host with a
self-signed or otherwise untrusted certificate will start failing with exit code 253. Install the CA certificate, or set the
value to `false` explicitly.

Redirects are no longer followed and count as a failed call: `UIS_HOST_URL` must be the final `https://` address.

State files no longer default to the world-writable `/tmp` directory. Deployments relying on the defaults should provision `/var/lib/bastion-key-client` and `/run/bastion-key-client` for the service account (the script creates them with mode `0700` when it can, and writes state files with mode `0600` without following symlinks). Explicitly configured paths are unchanged. On the first run after upgrading, no timestamp exists at the new location, so the configured backoff period applies. To keep an existing timestamp, copy `/tmp/bastion-timestamp` to `/var/lib/bastion-key-client/bastion-timestamp` before the first run after upgrading.


## Logging

Logging from the script can be set to go to `stdout` (default configuration) or set LOG_FILE configuration
variable to an absolute path of the log file (see Configuration section). 

If using `-d` debug option, `stdout` is always used for logging and LOG_FILE setting is ignored.

In addition the built-in ansible role has an ansible.cfg file that sets log path to `/var/log/bastion-ansible.log`.
You can change this configuration on an already deployed system by editing this file typically located
some place like `/usr/local/lib/python3.10/site-packages/bastion_key_client/ansible/fabric-bastion/ansible.cfg`.

The token, the legacy secret and URLs containing it are never logged. For a token, only its 16-hex id is.

## Testing

### Unit tests

All HTTP is mocked, no CoreAPI instance is needed:
```bash
$ uv venv && uv pip install -r requirements-dev.txt
$ uv run --no-project pytest
```

### Smoke test with Docker

A quick way to verify the package installs and imports correctly:
```bash
$ docker run --rm -v $(pwd):/app -w /app python:3.10-slim \
    sh -c "pip install . && python -c 'import bastion_key_client; print(bastion_key_client.__VERSION__)'"
```

### Test mode

The script supports a `-t` flag that queries the CoreAPI endpoint and generates the Ansible
extra-vars JSON file without executing the playbook or advancing the timestamp. Combined with `-d` for debug output:
```bash
$ update_bastion_keys.py -c /path/to/.env -t -d
```
This validates API connectivity, authentication, and key parsing without modifying the host.

### Local testing for development

Spin up a VM (e.g., AlmaLinux 9 or similar) with Python 3.10+ installed.
The [Vagrantfile](vagrant/centos8/Vagrantfile) provides a starting point but
references CentOS 8 (EOL) and may need updating for current OS images.

Create a `.env` configuration file and execute manually or via cron/systemd timer.

### client-hammer.py (legacy)

`utilities/client-hammer.py` is a legacy load-testing tool. It still authenticates with `UIS_API_SECRET` as a query
parameter, does not support service tokens and depends on the retired `swagger_client` package.
