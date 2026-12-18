"""Saved scan indexes, so a folder can be shown instantly and then only the
changes since the last scan are picked up.

One index file per scanned root, in $XDG_CACHE_HOME/diskmonger/indexes.
A scan of a folder that lies inside an indexed root reuses (and writes back
into) that root's index instead of keeping a second copy.

File layout:
    b"DMIDX1\\n"
    JSON header line: {"root", "one_fs", "apparent", "saved", "nodes"}
    four blocks, each an 8-byte little-endian length + zlib data:
        names   - NUL-separated file names, pre-order (root stored as full path)
        kinds   - one byte per node: 0x80 = directory, low bits = Node flags
        nums    - int64 per node: file size, or directory mtime (ns)
        counts  - uint32 per directory: number of children
Directory sizes are not stored; they are totalled on load.
"""

import hashlib
import json
import os
import struct
import tempfile
import time
import zlib
from array import array

from .scanner import Node, entered_mounts, finalize, gc_paused, mount_point

MAGIC = b"DMIDX1\n"
DIR = 0x80


def default_dir():
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(base, "diskmonger", "indexes")


class IndexInfo:
    def __init__(self, file, header):
        self.file = file
        self.root = header["root"]
        self.one_fs = header.get("one_fs", True)
        self.apparent = header.get("apparent", False)
        self.saved = header.get("saved", 0)
        self.nodes = header.get("nodes", 0)

    def compatible(self, one_fs, apparent):
        return self.one_fs == one_fs and self.apparent == apparent

    def __repr__(self):
        return f"IndexInfo({self.root!r}, saved={self.saved})"


def _same_fs(a, b):
    """Whether two paths are on the same filesystem (True if unknown)."""
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        return True


def _covers(root, path):
    """Whether a one-filesystem scan of root includes path (inside root):
    same filesystem, or a disk the scan enters (see entered_mounts)."""
    if _same_fs(path, root):
        return True
    try:
        return mount_point(path) in entered_mounts(root)
    except OSError:
        return False


def _is_within(path, root):
    return path == root or path.startswith(root.rstrip("/") + "/")


class IndexStore:
    def __init__(self, directory=None):
        self.dir = directory or default_dir()

    def _file_for(self, root):
        h = hashlib.sha1(os.fsencode(root)).hexdigest()[:20]
        return os.path.join(self.dir, f"{h}.idx")

    def list(self):
        try:
            names = os.listdir(self.dir)
        except OSError:
            return []
        out = []
        for n in names:
            if not n.endswith(".idx"):
                continue
            f = os.path.join(self.dir, n)
            try:
                with open(f, "rb") as fh:
                    if fh.readline() != MAGIC:
                        continue
                    out.append(IndexInfo(f, json.loads(fh.readline())))
            except (OSError, ValueError, KeyError):
                continue
        return out

    def find(self, path, one_fs, apparent):
        """The index covering path: exact root first, else nearest ancestor."""
        best = None
        for info in self.list():
            if not info.compatible(one_fs, apparent) or not _is_within(path, info.root):
                continue
            # A one-filesystem index stops at mount points: it has nothing for
            # a folder on another drive mounted inside it.
            if one_fs and info.root != path and not _covers(info.root, path):
                continue
            if best is None or len(info.root) > len(best.root):
                best = info
        return best

    def inside(self, path, one_fs, apparent):
        """Indexes whose root lies strictly inside path."""
        return [i for i in self.list()
                if i.compatible(one_fs, apparent) and i.root != path
                and _is_within(i.root, path)
                and not (one_fs and not _covers(path, i.root))]

    def delete(self, info):
        try:
            os.unlink(info.file)
        except OSError:
            pass

    def clear(self):
        for info in self.list():
            self.delete(info)

    # ---- (de)serialization -----------------------------------------------

    def save(self, tree, one_fs, apparent, graft=None, saved=None):
        """Write tree (a root Node whose name is its full path).

        graft=(parent, node): write `node` as a child of `parent` (a directory
        inside tree), replacing any child of the same name. This merges a
        freshly scanned subfolder into a larger index without modifying
        either tree, so the UI can keep using `node` meanwhile."""
        g_parent, g_node = graft if graft else (None, None)
        g_name = os.path.basename(g_node.name.rstrip("/")) if g_node is not None else None
        fsencode = os.fsencode
        names = []
        kinds = bytearray()
        nums = array("q")
        counts = array("I")
        stack = [(tree, tree.name)]
        while stack:
            n, name = stack.pop()
            names.append(fsencode(name))
            if n.flags & Node.ARCHIVE:
                # An archive opened in the UI is still just a file on disk.
                kinds.append(n.flags & 0x07)
                nums.append(n.size)
            elif n.is_dir:
                kinds.append(DIR | (n.flags & 0x07))
                nums.append(n.mtime)
                kids = [(c, c.name) for c in list(n.children)]
                if n is g_parent:
                    kids = [k for k in kids if k[1] != g_name] + [(g_node, g_name)]
                counts.append(len(kids))
                stack.extend(reversed(kids))
            else:
                kinds.append(n.flags & 0x07)
                nums.append(n.size)

        header = {"root": tree.name, "one_fs": one_fs, "apparent": apparent,
                  "saved": saved if saved is not None else time.time(),
                  "nodes": len(names)}
        os.makedirs(self.dir, exist_ok=True)
        target = self._file_for(tree.name)
        fd, tmp = tempfile.mkstemp(dir=self.dir, suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(MAGIC)
                fh.write(json.dumps(header).encode() + b"\n")
                for blob in (b"\0".join(names), bytes(kinds), nums.tobytes(),
                             counts.tobytes()):
                    data = zlib.compress(blob, 1)
                    fh.write(struct.pack("<Q", len(data)))
                    fh.write(data)
            os.replace(tmp, target)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return target

    def load(self, info):
        """Read an index back into a Node tree (sizes totalled)."""
        with gc_paused():
            return self._load(info)

    def _load(self, info):
        with open(info.file, "rb") as fh:
            if fh.readline() != MAGIC:
                raise ValueError("not a DiskMonger index")
            fh.readline()
            blobs = []
            for _ in range(4):
                (length,) = struct.unpack("<Q", fh.read(8))
                blobs.append(zlib.decompress(fh.read(length)))
        # One decode for the whole blob (same result as os.fsdecode per name).
        names = blobs[0].decode("utf-8", "surrogateescape").split("\0")
        kinds = blobs[1]
        nums = array("q")
        nums.frombytes(blobs[2])
        counts = array("I")
        counts.frombytes(blobs[3])
        if not (len(names) == len(kinds) == len(nums)):
            raise ValueError("corrupt index")

        root = Node(names[0], None, True)
        root.flags = kinds[0] & 0x7F
        root.mtime = nums[0]
        dirs = [root]
        ci = 1
        stack = [[root, counts[0]]]
        # Hot loop (millions of iterations): keep it to local lookups.
        top = stack[-1]
        parent = root
        append = parent.children.append
        remaining = counts[0]
        for i in range(1, len(names)):
            while remaining == 0:
                stack.pop()
                top = stack[-1]
                parent = top[0]
                append = parent.children.append
                remaining = top[1]
            remaining -= 1
            k = kinds[i]
            if k & DIR:
                top[1] = remaining
                n = Node(names[i], parent, True)
                n.mtime = nums[i]
                if k & 0x7F:
                    n.flags = k & 0x7F
                dirs.append(n)
                top = [n, counts[ci]]
                stack.append(top)
                parent = n
                append = n.children.append
                remaining = top[1]
                ci += 1
            else:
                n = Node(names[i], parent, False, nums[i])
                if k & 0x7F:
                    n.flags = k & 0x7F
                append(n)
                continue
            # directory: attach to its parent (the previous top of stack)
            stack[-2][0].children.append(n)
        finalize(dirs)
        return root


def subtree(tree, path):
    """The node for `path` inside `tree` (whose name is its root path)."""
    if path == tree.name:
        return tree
    rel = os.path.relpath(path, tree.name)
    return tree.find(rel.split(os.sep))
