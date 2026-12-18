import io
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
import zipfile

from diskmonger import archive
from diskmonger.index import IndexStore
from diskmonger.scanner import Node, Scanner, search, search_root
from diskmonger.treemap import LayoutParams, layout


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


class SearchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        d = self.tmp
        write(f"{d}/steam/common/Metro Exodus/game.bin", b"x" * 7000)
        write(f"{d}/steam/common/Metro Exodus/Metro Exodus Saves/s1", b"x" * 100)
        write(f"{d}/steam/shadercache/metro_exodus/cache", b"x" * 2000)
        write(f"{d}/backup/MetroExodus.zip", b"x" * 500)
        write(f"{d}/other/readme", b"x" * 50)
        self.root = Scanner(d, apparent_size=True).scan()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_topmost_matches_ignoring_case_and_punctuation(self):
        found = search(self.root, "metro exodus")
        names = [n.name for n in found]
        self.assertEqual(names, ["Metro Exodus", "metro_exodus", "MetroExodus.zip"])
        # The nested "Metro Exodus Saves" is inside a match, so not repeated.
        v = search_root("metro exodus", found)
        self.assertEqual(v.size, 7100 + 2000 + 500)
        self.assertTrue(v.flags & Node.SEARCH)
        # Matches keep their real place in the tree.
        self.assertEqual(found[0].path(), f"{self.tmp}/steam/common/Metro Exodus")
        top = layout(v, 600, 400, LayoutParams())
        self.assertEqual({b.node.name for b in top.children},
                         {"Metro Exodus", "metro_exodus", "MetroExodus.zip"})

    def test_glob(self):
        self.assertEqual([n.name for n in search(self.root, "*.zip")], ["MetroExodus.zip"])
        self.assertEqual(search(self.root, "   "), [])

    def test_cancel(self):
        self.assertIsNone(search(self.root, "metro", lambda: True))


@unittest.skipUnless(archive.sevenzip(), "7-Zip not installed")
class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        src = os.path.join(self.tmp, "src")
        write(f"{src}/a/big.bin", os.urandom(300_000))
        write(f"{src}/a/b/small.txt", b"hello")
        write(f"{src}/a/b/star*name.txt", b"literal")
        self.src = src

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def _node_for(self, path):
        parent = Node(os.path.dirname(path), None, True)
        n = Node(os.path.basename(path), parent, False, os.path.getsize(path))
        parent.children.append(n)
        parent.size = n.size
        return n

    def _names(self, entries):
        return sorted(p for p, d, _ in entries if not d)

    def test_zip_list_graft_delete(self):
        z = os.path.join(self.tmp, "t.zip")
        with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as zf:
            for rel in ("a/big.bin", "a/b/small.txt", "a/b/star*name.txt"):
                zf.write(os.path.join(self.src, rel), rel)
        entries, info = archive.list_archive(z)
        self.assertEqual(info.backend, "7z")
        self.assertEqual(self._names(entries),
                         ["a/b/small.txt", "a/b/star*name.txt", "a/big.bin"])

        node = self._node_for(z)
        disk_size = node.size
        archive.graft(node, entries)
        self.assertTrue(node.is_dir and node.flags & Node.ARCHIVE)
        self.assertEqual(node.size, disk_size)           # box keeps the file's size
        a = node.children[0]
        small = a.find(["b", "small.txt"])
        self.assertTrue(small.flags & Node.INNER)
        self.assertEqual(archive.archive_of(small), (node, "a/b/small.txt"))
        self.assertEqual(small.path(), os.path.join(z, "a", "b", "small.txt"))

        # Wildcard characters are literal; deleting a folder removes its contents.
        archive.delete_entries(info, ["a/b/star*name.txt"])
        entries, _ = archive.list_archive(z)
        self.assertEqual(self._names(entries), ["a/b/small.txt", "a/big.bin"])
        archive.delete_entries(info, ["a/b"])
        entries, _ = archive.list_archive(z)
        self.assertEqual(self._names(entries), ["a/big.bin"])

        archive.ungraft(node)
        self.assertFalse(node.is_dir or node.flags & Node.ARCHIVE)

    def test_tarball_delete(self):
        t = os.path.join(self.tmp, "t.tar.gz")
        with tarfile.open(t, "w:gz") as tf:
            tf.add(os.path.join(self.src, "a"), "a")
        entries, info = archive.list_archive(t)
        self.assertEqual(info.backend, "tar")
        self.assertIn("a/b/small.txt", self._names(entries))
        archive.delete_entries(info, ["a/b"])
        entries, _ = archive.list_archive(t)
        self.assertEqual(self._names(entries), ["a/big.bin"])
        with open(t, "rb") as f:
            self.assertEqual(f.read(2), b"\x1f\x8b")    # still gzip
        with tarfile.open(t) as tf:
            self.assertEqual(len(tf.extractfile("a/big.bin").read()), 300_000)

    @unittest.skipUnless(shutil.which("mkfs.ext4") and shutil.which("qemu-img"),
                         "needs mkfs.ext4 and qemu-img")
    def test_vhdx_with_ext4(self):
        img = os.path.join(self.tmp, "d.img")
        with open(img, "wb") as f:
            f.truncate(32 << 20)
        subprocess.run(["mkfs.ext4", "-q", "-d", self.src, img], check=True)
        vhdx = os.path.join(self.tmp, "d.vhdx")
        subprocess.run(["qemu-img", "convert", "-O", "vhdx", img, vhdx], check=True)
        entries, info = archive.list_archive(vhdx)
        self.assertEqual([t.lower() for t in info.types], ["vhdx", "ext"])
        self.assertIn("a/big.bin", self._names(entries))
        self.assertTrue(info.is_disk or info.backend is None)

    def test_rar_and_unknown_read_only(self):
        info = archive._info_for("x.rar", ["Rar5"])
        self.assertIsNone(info.backend)
        with self.assertRaises(archive.ArchiveError):
            archive.delete_entries(info, ["a"])
        bad = os.path.join(self.tmp, "bad.zip")
        write(bad, b"not an archive")
        with self.assertRaises(archive.ArchiveError):
            archive.list_archive(bad)


class IndexIgnoresOpenedArchives(unittest.TestCase):
    def test_opened_archive_saved_as_file(self):
        with tempfile.TemporaryDirectory() as d:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("inner/file.txt", "x" * 1000)
            write(f"{d}/data/t.zip", buf.getvalue())
            root = Scanner(d, apparent_size=True).scan()
            z = root.find(["data", "t.zip"])
            archive.graft(z, [("inner/file.txt", False, 1000)])
            store = IndexStore(os.path.join(d, "idx"))
            store.save(root, True, True)
            loaded = store.load(store.find(d, True, True))
            lz = loaded.find(["data", "t.zip"])
            self.assertFalse(lz.is_dir)
            self.assertEqual(lz.flags, 0)
            self.assertEqual(lz.size, z.size)


if __name__ == "__main__":
    unittest.main()
