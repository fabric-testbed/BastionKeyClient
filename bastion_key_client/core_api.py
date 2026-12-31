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
"""
Credential loading and the GET /bastionkeys call against UIS/CoreAPI.

Nothing in this module logs, or puts in an exception message, the token, the
legacy secret or a URL with a query string.
"""

import logging
import math
import os
import re
from dataclasses import dataclass, field
from typing import Mapping, Optional

import requests

logger = logging.getLogger('bastion-key-client')

DEFAULT_TIMEOUT = 30.0

# visible ASCII only: anything else cannot be sent in an HTTP header
TOKEN_REGEX = re.compile(r"fabt_([0-9a-fA-F]{16})_[\x21-\x7e]+")

TRUE_VALUES = ("true", "1", "yes")
FALSE_VALUES = ("false", "0", "no")


class ConfigError(Exception):
    """The configuration is missing something or holds an unusable value"""


class FetchError(Exception):
    """The call to CoreAPI did not produce a usable list of keys"""


class _RedactSecretFilter(logging.Filter):
    """urllib3 logs the request path, query string included (at DEBUG, and at WARNING for bad headers)"""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if 'secret=' in message:
            record.msg = re.sub(r"secret=[^&\s\"']*", "secret=REDACTED", message)
            record.args = ()
        return True


logging.getLogger('urllib3.connectionpool').addFilter(_RedactSecretFilter())


@dataclass(frozen=True)
class Credential:
    """Exactly one of token and secret is set. Neither appears in the repr."""
    token: Optional[str] = field(default=None, repr=False)
    secret: Optional[str] = field(default=None, repr=False)

    @property
    def token_id(self) -> Optional[str]:
        """The public 16-hex part of the token, safe to log"""
        return self.token.split('_')[1] if self.token else None

    def __str__(self):
        return f'token id {self.token_id}' if self.token else 'legacy secret'


class _BearerAuth(requests.auth.AuthBase):
    """
    Passed as auth= rather than set as a plain header, because requests
    replaces a plain Authorization header with a matching ~/.netrc entry.
    """
    def __init__(self, token: str):
        self._token = token

    def __call__(self, r):
        r.headers['Authorization'] = f'Bearer {self._token}'
        return r


def get_setting(config: Mapping[str, Optional[str]], name: str) -> Optional[str]:
    """Value from the dotenv config, else from the process environment. Empty counts as not set."""
    return config.get(name) or os.environ.get(name) or None


def load_credential(config: Mapping[str, Optional[str]]) -> Credential:
    """
    UIS_API_TOKEN_FILE, then UIS_API_TOKEN, then the legacy UIS_API_SECRET.
    A token setting that is present but unusable is an error, never a reason
    to fall back to the next one.
    """
    token_file = get_setting(config, "UIS_API_TOKEN_FILE")
    if token_file:
        source = f'token file {token_file}'
        try:
            with open(token_file, 'r', encoding='utf-8') as f:
                mode = os.fstat(f.fileno()).st_mode
                token = f.read().strip()
        except (OSError, UnicodeDecodeError) as e:
            raise ConfigError(f'Unable to read {source} ({type(e).__name__})') from None
        if mode & 0o077:
            logger.warning(f'The {source} is accessible by group or others, it should have mode 600')
        if not token:
            raise ConfigError(f'The {source} is empty')
    else:
        source = 'UIS_API_TOKEN'
        token = get_setting(config, "UIS_API_TOKEN")
        if token:
            token = token.strip()

    if token is not None:
        if not TOKEN_REGEX.fullmatch(token):
            raise ConfigError(f'The value in {source} is not of the form fabt_<16 hex>_<secret>')
        return Credential(token=token)

    if config.get("UIS_API_SECRET"):
        logger.warning('No token is configured, using the legacy UIS_API_SECRET. It is deprecated: it is sent '
                       'in the URL of every request and CoreAPI will stop accepting it. Set UIS_API_TOKEN_FILE')
        return Credential(secret=config["UIS_API_SECRET"])

    raise ConfigError('Configuration must specify UIS_API_TOKEN_FILE or UIS_API_TOKEN '
                      '(or the legacy UIS_API_SECRET)')


def parse_ssl_validate(value: Optional[str]) -> bool:
    """TLS verification is on unless explicitly turned off"""
    normalized = (value or 'true').strip().lower()
    if normalized in FALSE_VALUES:
        logger.warning('UIS_HOST_SSL_VALIDATE is off, the identity of UIS/CoreAPI is NOT verified')
        return False
    if normalized not in TRUE_VALUES:
        logger.warning('UIS_HOST_SSL_VALIDATE is not one of true/1/yes/false/0/no, leaving verification on')
    return True


def parse_timeout(value: Optional[str]) -> float:
    """Request timeout in seconds"""
    if not value:
        return DEFAULT_TIMEOUT
    try:
        timeout = float(value)
    except ValueError:
        timeout = 0
    if not math.isfinite(timeout) or timeout <= 0:
        raise ConfigError('UIS_API_TIMEOUT must be a positive number of seconds')
    return timeout


def fetch_bastion_keys(host_url: str, credential: Credential, since_date: str,
                       verify_ssl: bool = True, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """
    Return the decoded response, guaranteed to have a list under 'results'.
    Raise FetchError for anything else, so that a failure can't be mistaken
    for "no keys". Never retries.
    """
    # a double slash could be answered with a redirect, which counts as a failure
    url = host_url.rstrip('/') + '/bastionkeys'
    params = {'since_date': since_date}
    auth = None
    if credential.token:
        if not url.lower().startswith('https://'):
            logger.warning('UIS_HOST_URL is not an https:// address, the token is sent unencrypted')
        # the server logs any secret it is sent, so never send both
        auth = _BearerAuth(credential.token)
    else:
        params['secret'] = credential.secret

    # Exceptions from requests carry the full URL: report only their type, and
    # use "from None" to keep them out of tracebacks.
    try:
        with requests.Session() as session:
            response = session.get(url, params=params, auth=auth, headers={'Accept': 'application/json'},
                                   verify=verify_ssl, timeout=timeout, allow_redirects=False)
    except requests.exceptions.RequestException as e:
        raise FetchError(f'Unable to contact UIS/CoreAPI ({type(e).__name__}) using {credential}') from None

    status = response.status_code
    if not 200 <= status < 300:
        raise FetchError(f'UIS/CoreAPI returned HTTP status {status} using {credential}')

    try:
        body = response.json()
    except ValueError:
        raise FetchError(f'UIS/CoreAPI returned HTTP status {status} with a body that is not JSON '
                         f'using {credential}') from None

    if not isinstance(body, dict) or not isinstance(body.get('results'), list):
        raise FetchError(f'UIS/CoreAPI returned HTTP status {status} with JSON that has no results list '
                         f'using {credential}')
    return body
