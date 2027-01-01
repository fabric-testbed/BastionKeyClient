#!/usr/bin/env python3
# MIT License
#
# Copyright (c) 2020 FABRIC Testbed
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
#
#
# Author: Ilya Baldin (ibaldin@renci.org)

import argparse
import sys
import atexit

import dotenv
import logging
import os
from datetime import datetime, timedelta, timezone

from filelock import FileLock, Timeout
import ansible_runner

from bastion_key_client.bastion_key import BastionKey

from bastion_key_client.bastion_ansible import BastionAnsibleUserList
from bastion_key_client.bastion_homedir import HomedirScanner
from bastion_key_client.core_api import (ConfigError, FetchError, fetch_bastion_keys, get_setting,
                                         load_credential, parse_ssl_validate, parse_timeout)


TSFORMAT = "%Y-%m-%d %H:%M:%S%z"

# the shell sees these modulo 256, i.e. 255, 254, 253 and 252
EXIT_CONFIG = -1
EXIT_LOCKED = -2
EXIT_FETCH = -3
EXIT_PLAYBOOK = -4

lock = None
logger = None


@atexit.register
def exit_handler():
    if lock:
        lock.release()
    else:
        if logger:
            logger.warning("No lock was acquired. Exiting.")
        else:
            print("No lock was acquired, exiting")


def read_since_date(timestamp_file: str, backoff_minutes: int, now: datetime) -> str:
    """
    Time of the last successful query, or the backoff period if there isn't a
    usable one. A damaged file must not be sent as is: the server would reject
    it on every run and the file would never be replaced.
    """
    if os.path.isfile(timestamp_file):
        with open(timestamp_file, "r", encoding="utf8", errors="replace") as f:
            ts = f.read().strip()
        try:
            datetime.strptime(ts, TSFORMAT)
            return ts
        except ValueError:
            logger.warning(f'No valid timestamp in {timestamp_file}, using the backoff period')
    return (now - timedelta(minutes=backoff_minutes)).strftime(TSFORMAT)


def to_bastion_keys(results: list) -> list[BastionKey]:
    """
    Convert API results, skipping unusable entries: one of them must not stop
    the updates for everybody else.
    """
    keys = []
    for entry in results:
        if isinstance(entry, dict) and entry.get('login') is None:
            # user without a bastion login
            continue
        try:
            key = BastionKey(gecos=entry['gecos'], login=entry['login'],
                             public_openssh=entry['public_openssh'], status=entry['status'])
            usable = bool(key.gecos) and len(key.public_openssh.split()) >= 2
        except (KeyError, TypeError, AttributeError):
            usable = False
        if usable:
            keys.append(key)
        else:
            login = entry.get('login') if isinstance(entry, dict) else None
            logger.error(f'Skipping a malformed key entry from UIS/CoreAPI for login {login}')
    return keys


def main(argv=None):
    global lock, logger

    parser = argparse.ArgumentParser()

    parser.add_argument("-c", "--config", action="store",
                        help="Alternative name of config .env file. See README.md"
                        )
    parser.add_argument("-d", "--debug", action="count",
                        help="Turn on debugging")
    parser.add_argument("-t", "--test", action="count",
                        help="Do not execute the playbook or save the timestamp, "
                             "simply collect the playbook extra variables in a file.")

    args = parser.parse_args(argv)

    # massage the config with defaults
    dotconfig = dotenv.dotenv_values(args.config)
    if not dotconfig.get("LOG_FILE"):
        dotconfig["LOG_FILE"] = 'stdout'
    if not dotconfig.get("TIMESTAMP_FILE"):
        dotconfig["TIMESTAMP_FILE"] = "/tmp/bastion-timestamp"
    if not dotconfig.get("UIS_HOST_URL"):
        dotconfig["UIS_HOST_URL"] = "https://127.0.0.1:8443/"
    if not dotconfig.get("BACKOFF_PERIOD"):
        dotconfig["BACKOFF_PERIOD"] = "1440"  # one day
    if not dotconfig.get("HOME_PREFIX"):
        dotconfig["HOME_PREFIX"] = "/home"
    if not dotconfig.get("LOCK_FILE"):
        dotconfig["LOCK_FILE"] = "/tmp/bastion-timestamp.lock"
    if not dotconfig.get("EXTRA_VARS_FILE"):
        dotconfig["EXTRA_VARS_FILE"] = "/tmp/bastion-users.json"

    logging.basicConfig()
    logger = logging.getLogger('bastion-key-client')
    if args.debug is None:
        # quiet all loggers
        loggers = [logging.getLogger(name) for name in logging.root.manager.loggerDict]
        for other_logger in loggers:
            other_logger.setLevel(logging.ERROR)
        logger.setLevel(logging.INFO)
        # configure our logger
        if dotconfig["LOG_FILE"] == 'stdout':
            handler = logging.StreamHandler(sys.stdout)
        else:
            handler = logging.FileHandler(filename=dotconfig["LOG_FILE"], encoding='utf-8')
        handler.setFormatter(logging.Formatter('%(asctime)s - %(name)s - {%(filename)s:%(lineno)d} - '
                                               '[%(threadName)s] - %(levelname)s - %(message)s'))
        logger.addHandler(handler)
        # the root handler from basicConfig() would print every record a second time
        logger.propagate = False
    elif args.debug >= 1:
        # dump everything to stdout
        logger.setLevel(logging.DEBUG)

    try:
        credential = load_credential(dotconfig)
        timeout = parse_timeout(get_setting(dotconfig, "UIS_API_TIMEOUT"))
    except ConfigError as e:
        logger.error(f"{e}. Update configuration and try again. Exiting")
        sys.exit(EXIT_CONFIG)
    # The credential is held in memory from here on. ansible-runner passes the environment on to the
    # playbook and also saves it in an artifact file that outlives the run, so the token must not stay in it.
    os.environ.pop("UIS_API_TOKEN", None)
    verify_ssl = parse_ssl_validate(dotconfig.get("UIS_HOST_SSL_VALIDATE"))

    if not dotconfig.get("EXCLUDE_LIST_FILE"):
        logger.error(f".env configuration file must specify EXCLUDE_LIST_FILE. "
                     f"Update configuration and try again. Exiting")
        sys.exit(EXIT_CONFIG)

    # lock
    lock = FileLock(dotconfig["LOCK_FILE"], 0)
    logger.info("Acquiring lock file (trying at most for 5 seconds)")
    try:
        lock.acquire(timeout=5)
    except Timeout:
        logger.error(f"Unable to acquire file lock, another instance is likely executing. If you are sure,"
                     f" remove file {dotconfig['LOCK_FILE']} and try again. Exiting.")
        sys.exit(EXIT_LOCKED)

    # the next run asks for changes since this instant, so take it before the request
    query_time = datetime.now(timezone.utc)
    ts = read_since_date(dotconfig["TIMESTAMP_FILE"], int(dotconfig["BACKOFF_PERIOD"]), query_time)
    logger.info(f'Using time {ts} to query UIS/CoreAPI with {credential} (now is {query_time.strftime(TSFORMAT)})')

    try:
        core_api_result = fetch_bastion_keys(dotconfig["UIS_HOST_URL"], credential, ts,
                                             verify_ssl=verify_ssl, timeout=timeout)
    except FetchError as e:
        logger.error(f'{e}. No changes made, the next run will query from the same time. Exiting.')
        sys.exit(EXIT_FETCH)

    logger.info(f'Retrieved {core_api_result.get("size")} keys with status {core_api_result.get("status")}')
    logger.debug(f'Full result {core_api_result=}')
    userlist = BastionAnsibleUserList(to_bastion_keys(core_api_result['results']))

    logger.debug(f'Account and key list after talking to UIS/CoreAPI: {userlist}')

    # scan home directories
    logger.debug(f'Reading exclude list from {dotconfig["EXCLUDE_LIST_FILE"]}')
    with open(dotconfig['EXCLUDE_LIST_FILE'], 'r', encoding='utf-8') as f:
        list_from_file = f.read()
    exclude_list = list_from_file.split()

    # prejudice governs whether keys that don't have expiration date comments on them
    # get blown away (prejudice==True) or are left alone (prejudice==False)
    prejudice = True if dotconfig.get("WITH_PREJUDICE", "False") == "True" else False
    logger.debug(f'Preparing to scan {dotconfig["HOME_PREFIX"]} for users keys. Using prejudice setting {prejudice}')
    home_scanner = HomedirScanner(exclude_list,
                                  dotconfig["HOME_PREFIX"], logger, prejudice)
    for key in home_scanner.scan():
        userlist.add_key(key)

    logger.debug(f'Account and key list after scanning home directories {userlist}')

    if userlist.usercount > 0:
        # save to JSON extra vars file
        logger.info(f'Saving account and key information to extra vars file {dotconfig["EXTRA_VARS_FILE"]}')
        with open(dotconfig['EXTRA_VARS_FILE'], 'w', encoding='utf-8') as f:
            f.write(userlist.to_json())
        if args.test is None:
            logger.info(f'Executing Ansible role for the following users: {userlist.usernames} (keys added or removed)')
            # make sure our ansible cfg is respected
            os.environ["ANSIBLE_CONFIG"] = os.path.join(BastionAnsibleUserList.get_package_path(),
                                                        'ansible', 'fabric-bastion', 'ansible.cfg')
            out, err, rc = ansible_runner.run_command(
                executable_cmd='ansible-playbook',
                # somewhat NOT platform-independent
                cmdline_args=[os.path.join(BastionAnsibleUserList.get_package_path(), 'ansible',
                                           'fabric-bastion', 'site.yml'),
                              '--tags', 'user-experimenter-dynamic',
                              '--extra-vars', '@' + dotconfig['EXTRA_VARS_FILE']],
                input_fd=sys.stdin,
                output_fd=sys.stdout,
                error_fd=sys.stderr,
            )
            if rc != 0:
                logger.error(f'Ansible playbook failed with status {rc}, keeping extra vars file '
                             f'{dotconfig["EXTRA_VARS_FILE"]}. The next run will query from the same time. Exiting.')
                sys.exit(EXIT_PLAYBOOK)
            logger.info(f'Ansible playbook exited with status {rc}, deleting extra vars file.')
            os.remove(dotconfig["EXTRA_VARS_FILE"])
        else:
            logger.info(f'Running in test mode, ansible role will not be executed, extra vars file is preserved.')
    else:
        logger.info(f'No user keys added or removed, exiting')

    # Last, so that a run that dies before this point is repeated from the same time.
    # Not in test mode, which applies nothing: a real run still has to fetch these changes.
    if args.test is None:
        with open(dotconfig["TIMESTAMP_FILE"], "w", encoding='utf8') as f:
            f.write(query_time.strftime(TSFORMAT))


if __name__ == "__main__":
    main()
