"""The self update, with GitHub replaced by a fake download."""
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import speedtui as u  # noqa: E402

OLD = 'VERSION = "2.0.0"\nprint("old")\n\n\nif __name__ == "__main__":\n    main()\n'


def release(version, tail='\n\nif __name__ == "__main__":\n    main()\n'):
    return ('VERSION = "%s"\nprint("new")\n' % version + tail).encode()


class Update(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "speedtui.py")
        with open(self.path, "w", encoding="utf-8", newline="") as f:
            f.write(OLD)
        self.saved = (u.fetch_update, u.VERSION, u.os.execve, u.subprocess.call, u.sys.exit,
                      u.signal.signal)
        self.env = {k: os.environ.pop(k) for k in ("SPEEDTUI_UPDATED", "SPEEDTUI_NO_UPDATE")
                    if k in os.environ}
        u.VERSION = "2.0.0"
        self.started = []
        u.os.execve = lambda exe, cmd, env: self.started.append((cmd, env))
        u.subprocess.call = lambda cmd, env: self.started.append((cmd, env)) or 0
        u.sys.exit = lambda code=0: None
        u.signal.signal = lambda *a: None

    def tearDown(self):
        (u.fetch_update, u.VERSION, u.os.execve, u.subprocess.call, u.sys.exit,
         u.signal.signal) = self.saved
        os.environ.update(self.env)
        shutil.rmtree(self.dir)

    def run_update(self, data):
        def fetch(timeout=4):
            if isinstance(data, Exception):
                raise data
            return data
        u.fetch_update = fetch
        u.self_update(["--go"], self.path)
        with open(self.path, encoding="utf-8") as f:
            return f.read()

    def test_newer_release_is_installed_and_started(self):
        text = self.run_update(release("2.0.1"))
        self.assertIn('print("new")', text)
        (cmd, env), = self.started
        self.assertEqual(cmd[1:], [os.path.realpath(self.path), "--go"])
        self.assertEqual(env["SPEEDTUI_UPDATED"], "2.0.0")
        self.assertFalse(os.path.exists(self.path + ".new"))

    def test_versions_compare_as_numbers(self):
        u.VERSION = "2.0.9"
        self.assertIn('print("new")', self.run_update(release("2.0.10")))

    def test_same_or_older_version_is_ignored(self):
        for version in ("2.0.0", "1.9.9"):
            self.assertEqual(self.run_update(release(version)), OLD)
        self.assertEqual(self.started, [])

    def test_broken_or_cut_off_download_is_ignored(self):
        self.assertEqual(self.run_update(release("2.0.1", "\ndef broken(:\n")), OLD)
        self.assertEqual(self.run_update(release("2.0.1", "\ndef half():\n    pass\n")), OLD)
        self.assertEqual(self.run_update(b"\xff\xfe not text"), OLD)
        self.assertEqual(self.run_update(b"<html>Not Found</html>"), OLD)
        self.assertEqual(self.started, [])

    def test_offline_is_ignored(self):
        self.assertEqual(self.run_update(OSError("no network")), OLD)

    def test_git_checkout_and_opt_out_are_left_alone(self):
        os.mkdir(os.path.join(self.dir, ".git"))
        self.assertEqual(self.run_update(release("9.0.0")), OLD)
        os.rmdir(os.path.join(self.dir, ".git"))
        os.environ["SPEEDTUI_NO_UPDATE"] = "1"
        try:
            self.assertEqual(self.run_update(release("9.0.0")), OLD)
        finally:
            del os.environ["SPEEDTUI_NO_UPDATE"]

    def test_restarted_copy_does_not_check_again(self):
        os.environ["SPEEDTUI_UPDATED"] = "1.0.0"
        try:
            self.assertEqual(self.run_update(release("9.0.0")), OLD)
        finally:
            del os.environ["SPEEDTUI_UPDATED"]


if __name__ == "__main__":
    unittest.main()
