import os
import stat
import tempfile
import unittest

from bastion_key_client.state_files import apply_defaults, write_private_text


class StateFileDefaultsTest(unittest.TestCase):
    def test_defaults_avoid_tmp(self):
        config = apply_defaults({})
        self.assertEqual(
            config["TIMESTAMP_FILE"],
            "/var/lib/bastion-key-client/bastion-timestamp",
        )
        self.assertEqual(
            config["EXTRA_VARS_FILE"],
            "/var/lib/bastion-key-client/bastion-users.json",
        )
        self.assertEqual(
            config["LOCK_FILE"],
            "/run/bastion-key-client/bastion-timestamp.lock",
        )
        for value in config.values():
            self.assertFalse(value.startswith("/tmp/"), value)

    def test_explicit_values_are_preserved(self):
        config = apply_defaults({"TIMESTAMP_FILE": "/custom/timestamp"})
        self.assertEqual(config["TIMESTAMP_FILE"], "/custom/timestamp")


class WritePrivateTextTest(unittest.TestCase):
    def test_creates_private_parent_and_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state", "bastion-users.json")
            write_private_text(path, "{}")
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "{}")
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
                parent_mode = stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode)
                self.assertEqual(parent_mode, 0o700)

    def test_tightens_existing_file_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "timestamp")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("old")
            os.chmod(path, 0o644)
            write_private_text(path, "new")
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "new")
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    @unittest.skipUnless(hasattr(os, "O_NOFOLLOW"), "requires O_NOFOLLOW")
    def test_refuses_preplanted_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "target")
            with open(target, "w", encoding="utf-8") as handle:
                handle.write("original")
            link = os.path.join(tmp, "timestamp")
            os.symlink(target, link)
            with self.assertRaises(OSError):
                write_private_text(link, "replacement")
            with open(target, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "original")


if __name__ == "__main__":
    unittest.main()
