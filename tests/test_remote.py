import os
import tempfile
import unittest

from diskmonger.scanner import Scanner


def snapshot(node, rel=""):
    out = {rel: (node.size, node.count, node.is_dir)}
    for c in node.children or ():
        out.update(snapshot(c, f"{rel}/{c.name}"))
    return out


class RemoteScanTests(unittest.TestCase):
    """Network-drive mode: parallel listing, no trust in folder mtimes."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.d = self.tmp.name
        for i in range(30):
            sub = os.path.join(d, f"dir{i % 5}", f"sub{i}")
            os.makedirs(sub, exist_ok=True)
            with open(os.path.join(sub, "f"), "wb") as f:
                f.write(b"x" * (100 * i + 1))
        os.makedirs(os.path.join(d, "empty"))
        os.makedirs(os.path.join(d, "locked"))
        os.chmod(os.path.join(d, "locked"), 0)

    def tearDown(self):
        os.chmod(os.path.join(self.d, "locked"), 0o755)
        self.tmp.cleanup()

    def test_parallel_matches_serial(self):
        serial = Scanner(self.d, apparent_size=True, remote=False).scan()
        par = Scanner(self.d, apparent_size=True, remote=True).scan()
        self.assertEqual(snapshot(serial), snapshot(par))
        self.assertEqual(par.count, 30)

    def test_delta_relists_everything(self):
        old = Scanner(self.d, apparent_size=True, remote=True).scan()
        # A file added without the folder's mtime changing (as Google Drive
        # folders behave) is still found, because nothing is reused.
        sub = os.path.join(self.d, "dir0", "sub0")
        st = os.stat(sub)
        with open(os.path.join(sub, "new"), "wb") as f:
            f.write(b"y" * 5000)
        os.utime(sub, ns=(st.st_atime_ns, st.st_mtime_ns))
        s = Scanner(self.d, apparent_size=True, remote=True)
        new = s.scan(cached=old)
        self.assertEqual(new.size, old.size + 5000)
        self.assertEqual(s.reused_dirs, 0)
        # Local mode trusts the unchanged mtime and misses it (by design).
        local = Scanner(self.d, apparent_size=True, remote=False).scan(cached=old)
        self.assertEqual(local.size, old.size)

    def test_cancel(self):
        s = Scanner(self.d, remote=True)
        s.cancel()
        self.assertIsNone(s.scan())


if __name__ == "__main__":
    unittest.main()
