import os
import shutil
import tempfile
import time
import unittest

from diskmonger.index import IndexStore, subtree
from diskmonger.scanner import Scanner


def write(path, n):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(b"x" * n)


def touch_dir_later(path):
    # Make sure a directory's mtime visibly changes even on coarse clocks.
    st = os.stat(path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))


def snapshot(node):
    """{relative path: size} for every node, to compare trees."""
    out = {}
    stack = [(node, "")]
    while stack:
        n, rel = stack.pop()
        out[rel] = (n.size, n.is_dir)
        if n.is_dir:
            for c in n.children:
                stack.append((c, f"{rel}/{c.name}"))
    return out


class IndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.data = os.path.join(self.tmp, "data")
        self.store = IndexStore(os.path.join(self.tmp, "idx"))
        write(os.path.join(self.data, "a", "one.bin"), 1000)
        write(os.path.join(self.data, "a", "deep", "two.bin"), 2000)
        write(os.path.join(self.data, "b", "three.bin"), 3000)
        write(os.path.join(self.data, "top.bin"), 500)
        weird = os.path.join(self.data, "b", "n\u00e4me with spaces")
        write(weird, 10)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def scan(self, path=None, cached=None, seeds=None):
        s = Scanner(path or self.data, apparent_size=True)
        return s, s.scan(cached=cached, seeds=seeds)

    def test_roundtrip(self):
        _, root = self.scan()
        self.store.save(root, True, True)
        info = self.store.find(self.data, True, True)
        self.assertIsNotNone(info)
        loaded = self.store.load(info)
        self.assertEqual(snapshot(loaded), snapshot(root))
        self.assertEqual(loaded.count, root.count)
        # settings must match
        self.assertIsNone(self.store.find(self.data, True, False))

    def test_delta_unchanged_reuses_everything(self):
        _, root = self.scan()
        self.store.save(root, True, True)
        before = snapshot(root)
        cached = self.store.load(self.store.find(self.data, True, True))
        s, new = self.scan(cached=cached)
        self.assertEqual(snapshot(new), before)
        self.assertEqual(s.rescanned_dirs, 0)
        self.assertEqual(s.reused_dirs, 4)

    def test_delta_picks_up_changes(self):
        _, root = self.scan()
        self.store.save(root, True, True)
        time.sleep(0.01)
        write(os.path.join(self.data, "a", "deep", "new.bin"), 7000)      # added
        os.remove(os.path.join(self.data, "b", "three.bin"))               # removed
        write(os.path.join(self.data, "c", "brand_new_dir.bin"), 100)       # new dir
        for d in ("a/deep", "b", ""):
            touch_dir_later(os.path.join(self.data, d))
        cached = self.store.load(self.store.find(self.data, True, True))
        s, new = self.scan(cached=cached)
        _, fresh = self.scan()
        self.assertEqual(snapshot(new), snapshot(fresh))
        self.assertGreater(s.reused_dirs, 0)      # folder "a" itself unchanged
        self.assertEqual(new.size, 1000 + 2000 + 7000 + 500 + 10 + 100)

    def test_large_file_growing_in_place_is_caught(self):
        big = os.path.join(self.data, "a", "vm.img")
        write(big, 2 << 20)
        _, root = self.scan()
        self.store.save(root, True, True)
        st = os.stat(os.path.join(self.data, "a"))
        with open(big, "ab") as f:          # grow in place
            f.write(b"y" * (3 << 20))
        os.utime(os.path.join(self.data, "a"), ns=(st.st_atime_ns, st.st_mtime_ns))
        cached = self.store.load(self.store.find(self.data, True, True))
        s, new = self.scan(cached=cached)
        self.assertEqual(s.rescanned_dirs, 0)   # folder looked unchanged...
        self.assertEqual(s.rechecked_files, 1)  # ...but the big file was checked
        self.assertEqual(new.find(["a", "vm.img"]).size, 5 << 20)

    def test_subfolder_uses_and_updates_parent_index(self):
        _, root = self.scan()
        self.store.save(root, True, True)
        sub_path = os.path.join(self.data, "a")
        info = self.store.find(sub_path, True, True)
        self.assertEqual(info.root, self.data)            # ancestor index found
        tree = self.store.load(info)
        cached = subtree(tree, sub_path)
        parent = cached.parent
        parent.children.remove(cached)
        cached.parent, cached.name = None, sub_path

        time.sleep(0.01)
        write(os.path.join(sub_path, "added.bin"), 4000)
        touch_dir_later(sub_path)
        s, new = self.scan(sub_path, cached=cached)
        self.assertEqual(new.size, 1000 + 2000 + 4000)
        self.store.save(tree, True, True, graft=(parent, new))

        # Still a single index, rooted at the parent, now containing the change.
        self.assertEqual(len(self.store.list()), 1)
        merged = self.store.load(self.store.find(self.data, True, True))
        _, fresh = self.scan()
        self.assertEqual(snapshot(merged), snapshot(fresh))

    def test_parent_scan_absorbs_subfolder_index(self):
        sub_path = os.path.join(self.data, "b")
        _, sub = self.scan(sub_path)
        self.store.save(sub, True, True)
        self.assertIsNone(self.store.find(self.data, True, True))
        inside = self.store.inside(self.data, True, True)
        self.assertEqual([i.root for i in inside], [sub_path])
        seeds = {i.root: self.store.load(i) for i in inside}
        s, root = self.scan(seeds=seeds)
        self.assertEqual(s.reused_dirs, 1)          # "b" came from its index
        _, fresh = self.scan()
        self.assertEqual(snapshot(root), snapshot(fresh))


if __name__ == "__main__":
    unittest.main()


class MountPointTests(unittest.TestCase):
    """Regression: a drive mounted inside an earlier one-filesystem scan
    (e.g. of /) showed as empty, since the index only holds its mount point."""

    def test_unentered_mount_point_is_not_reused(self):
        from diskmonger.scanner import Node
        with tempfile.TemporaryDirectory() as d:
            write(os.path.join(d, "games", "big"), 5000)
            st = os.stat(d)
            old = Node(d, None, True)
            old.mtime = st.st_mtime_ns          # same mtime, no children
            old.flags |= Node.MOUNT
            root = Scanner(d, apparent_size=True).scan(cached=old)
            self.assertEqual(root.size, 5000)

    def test_index_of_other_filesystem_not_used(self):
        import diskmonger.index as index
        with tempfile.TemporaryDirectory() as d:
            write(os.path.join(d, "drive", "f"), 10)
            store = IndexStore(os.path.join(d, "idx"))
            store.save(Scanner(d, apparent_size=True).scan(), True, True)
            sub = os.path.join(d, "drive")
            self.assertIsNotNone(store.find(sub, True, True))
            orig = index._covers
            index._covers = lambda a, b: False   # pretend "drive" is an unentered mount
            try:
                self.assertIsNone(store.find(sub, True, True))
                self.assertEqual(store.inside(os.path.dirname(d), True, True), [])
            finally:
                index._covers = orig
