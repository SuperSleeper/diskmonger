import os
import random
import tempfile
import unittest

from diskmonger.scanner import Node, Scanner, human_size
from diskmonger.treemap import LayoutParams, layout, squarify


class SquarifyTests(unittest.TestCase):
    def test_fills_rect_without_overlap(self):
        rnd = random.Random(1)
        for _ in range(50):
            w, h = rnd.uniform(10, 900), rnd.uniform(10, 900)
            sizes = sorted((rnd.uniform(1, 100) for _ in range(rnd.randint(1, 60))),
                           reverse=True)
            total = sum(sizes)
            areas = [s * w * h / total for s in sizes]
            rects = squarify(areas, 0, 0, w, h)
            self.assertEqual(len(rects), len(areas))
            for a, (x, y, rw, rh) in zip(areas, rects):
                self.assertAlmostEqual(rw * rh, a, delta=a * 1e-6 + 1e-6)
                self.assertGreaterEqual(x, -1e-6)
                self.assertGreaterEqual(y, -1e-6)
                self.assertLessEqual(x + rw, w + 1e-6)
                self.assertLessEqual(y + rh, h + 1e-6)
            for i in range(len(rects)):
                for j in range(i + 1, len(rects)):
                    a, b = rects[i], rects[j]
                    ox = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
                    oy = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
                    self.assertFalse(ox > 1e-6 and oy > 1e-6)


def _make_tree():
    root = Node("/r", None, True)
    a = Node("a", root, True)
    root.children.append(a)
    for i in range(500):
        f = Node(f"f{i}", a, False, 10)
        a.children.append(f)
    big = Node("big", root, False, 50000)
    root.children.append(big)
    a.size, a.count = 5000, 500
    root.size, root.count = 55000, 501
    root.children.sort(key=lambda n: n.size, reverse=True)
    return root, a, big


class LayoutTests(unittest.TestCase):
    def test_layout_and_hit(self):
        root, a, big = _make_tree()
        top = layout(root, 800, 600, LayoutParams())
        self.assertIs(top.node, root)
        nodes = [c.node for c in top.children]
        self.assertIn(big, nodes)
        bbox = next(c for c in top.children if c.node is big)
        hit = top.hit(bbox.x + bbox.w // 2, bbox.y + bbox.h // 2)
        self.assertIs(hit.node, big)
        self.assertIsNone(top.hit(-5, -5))

    def test_tiny_items_become_filler(self):
        root, a, big = _make_tree()
        top = layout(root, 300, 200, LayoutParams(min_box=8))
        abox = next(c for c in top.children if c.node is a)
        fillers = [c for c in (abox.children or []) if c.node is None]
        self.assertTrue(fillers)
        self.assertGreater(fillers[0].hidden, 0)

    def test_free_space(self):
        root, a, big = _make_tree()
        top = layout(root, 800, 600, LayoutParams(), free_bytes=55000)
        free = [c for c in top.children if c.node is not None and c.node.flags & Node.FREE]
        self.assertEqual(len(free), 1)


class ScannerTests(unittest.TestCase):
    def test_scan_and_detach(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "x", "y"))
            with open(os.path.join(d, "x", "y", "f1"), "wb") as f:
                f.write(b"a" * 5000)
            with open(os.path.join(d, "f2"), "wb") as f:
                f.write(b"b" * 100)
            os.link(os.path.join(d, "f2"), os.path.join(d, "hardlink"))
            os.symlink("/etc", os.path.join(d, "link"))
            root = Scanner(d, apparent_size=True).scan()
            self.assertEqual(root.size, 5104)  # hardlink once; symlink = 4-byte target
            self.assertEqual(root.count, 4)
            x = next(c for c in root.children if c.name == "x")
            self.assertEqual(x.size, 5000)
            self.assertIs(root.children[0], x)          # sorted by size
            f1 = x.children[0].children[0]
            self.assertEqual(f1.path(), os.path.join(d, "x", "y", "f1"))
            f1.detach()
            self.assertEqual(root.size, 104)
            self.assertEqual(x.size, 0)
            self.assertEqual(root.count, 3)

    def test_cancel(self):
        with tempfile.TemporaryDirectory() as d:
            s = Scanner(d)
            s.cancel()
            self.assertIsNone(s.scan())

    def test_human_size(self):
        self.assertEqual(human_size(512), "512 B")
        self.assertEqual(human_size(1536), "1.5 KB")
        self.assertEqual(human_size(3 * 1024 ** 3), "3.0 GB")


if __name__ == "__main__":
    unittest.main()
