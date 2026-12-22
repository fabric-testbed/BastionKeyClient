"""Private, non-world-writable locations for bastion client state files."""

import os


STATE_DIR = "/var/lib/bastion-key-client"
RUN_DIR = "/run/bastion-key-client"

DEFAULT_CONFIG = {
    "LOG_FILE": "stdout",
    "TIMESTAMP_FILE": STATE_DIR + "/bastion-timestamp",
    "UIS_HOST_URL": "https://127.0.0.1:8443/",
    "BACKOFF_PERIOD": "1440",  # one day, in minutes
    "HOME_PREFIX": "/home",
    "LOCK_FILE": RUN_DIR + "/bastion-timestamp.lock",
    "EXTRA_VARS_FILE": STATE_DIR + "/bastion-users.json",
}


def apply_defaults(dotconfig):
    """Fill in missing configuration values in place and return the mapping."""
    for key, value in DEFAULT_CONFIG.items():
        if not dotconfig.get(key):
            dotconfig[key] = value
    return dotconfig


def ensure_parent_dir(path):
    """Create the parent directory of *path* with mode 0o700 if needed.

    Existing directories are left untouched, so deployments that provision
    /var/lib/bastion-key-client or /run/bastion-key-client with their own
    ownership and mode keep working.
    """
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, mode=0o700, exist_ok=True)
    return parent


def write_private_text(path, content, encoding="utf-8"):
    """Write *content* to *path* as a mode-0o600 regular file.

    O_NOFOLLOW (where available) refuses to follow a pre-planted symlink at
    the destination, and fchmod tightens the mode of a pre-existing file.
    """
    ensure_parent_dir(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding=encoding) as handle:
            fd = None
            handle.write(content)
    finally:
        if fd is not None:
            os.close(fd)
