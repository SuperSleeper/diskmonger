import os
import tempfile
import unittest

from diskmonger import trash
from diskmonger.scanner import _unescape_mount, entered_mounts


class EnteredMountsTests(unittest.TestCase):
    MOUNTS = {"/", "/home", "/media/u/SSD", "/media/u/Data Drive", "/media/u2/X"}

    def test_picked_folder_enters_drives_below_it(self):
        self.assertEqual(entered_mounts("/media/u", self.MOUNTS),
                         {"/media/u/SSD", "/media/u/Data Drive"})
        self.assertEqual(entered_mounts("/media/u/", self.MOUNTS),
                         {"/media/u/SSD", "/media/u/Data Drive"})

    def test_root_scan_stays_on_system_disk(self):
        self.assertEqual(entered_mounts("/", self.MOUNTS), set())

    def test_drive_itself_and_siblings_not_entered(self):
        self.assertEqual(entered_mounts("/media/u/SSD", self.MOUNTS), set())
        self.assertEqual(entered_mounts("/media/u/S", self.MOUNTS), set())

    def test_unescape(self):
        self.assertEqual(_unescape_mount(r"/media/u/Data\040Drive"), "/media/u/Data Drive")
        self.assertEqual(_unescape_mount(r"/a\134b"), "/a\\b")


class RemoveTests(unittest.TestCase):
    def test_remove_file_folder_and_link(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(f"{d}/x/y")
            open(f"{d}/x/y/f", "w").close()
            open(f"{d}/keep", "w").close()
            os.symlink(f"{d}/keep", f"{d}/link")
            trash.remove(f"{d}/link")            # removes the link, not its target
            self.assertTrue(os.path.exists(f"{d}/keep"))
            trash.remove(f"{d}/x")
            self.assertFalse(os.path.exists(f"{d}/x"))
            trash.remove(f"{d}/keep")
            self.assertEqual(os.listdir(d), [])
            self.assertGreaterEqual(trash.usage(d), 0)


if __name__ == "__main__":
    unittest.main()
