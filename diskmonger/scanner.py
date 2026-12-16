"""Filesystem scanner: builds an in-memory tree of sizes."""

import contextlib
import gc
import os
import stat
import time


class Node:
    __slots__ = ("name", "parent", "children", "size", "count", "is_dir", "flags",
                 "mtime")

    # flags
    ERROR = 1        # directory could not be read (permission etc.)
    MOUNT = 2        # another filesystem mounted here, not descended
    FREE = 4         # virtual "free space" node

    def __init__(self, name, parent, is_dir, size=0):
        self.name = name
        self.parent = parent
        self.children = [] if is_dir else None
        self.size = size
        self.count = 0 if is_dir else 1
        self.is_dir = is_dir
        self.flags = 0
        self.mtime = 0   # directories only: st_mtime_ns, used for delta scans

    def path(self):
        parts = []
        n = self
        while n is not None:
            parts.append(n.name)
            n = n.parent
        parts.reverse()
        return os.path.join(*parts)

    def ancestors(self):
        n = self.parent
        while n is not None:
            yield n
            n = n.parent

    def find(self, rel_parts):
        """Descend by path components; None if not present."""
        node = self
        for part in rel_parts:
            if not node.is_dir:
                return None
            for c in node.children:
                if c.name == part:
                    node = c
                    break
            else:
                return None
        return node

    def detach(self):
        """Remove this node from the tree, updating ancestor totals."""
        p = self.parent
        if p is None:
            return
        p.children.remove(self)
        for a in self.ancestors():
            a.size -= self.size
            a.count -= self.count
            if a.children:
                a.children.sort(key=_size_key, reverse=True)
        self.parent = None

    def __repr__(self):
        return f"Node({self.name!r}, size={self.size})"


def _size_key(n):
    return n.size


_gc_lock = __import__("threading").Lock()
_gc_users = 0


@contextlib.contextmanager
def gc_paused():
    """Pause the cyclic garbage collector while building millions of nodes:
    otherwise it repeatedly rescans the growing heap, making loads ~3x slower.
    (Parent links form cycles, so trees are still collected once re-enabled.)"""
    global _gc_users
    with _gc_lock:
        _gc_users += 1
        gc.disable()
    try:
        yield
    finally:
        with _gc_lock:
            _gc_users -= 1
            if _gc_users == 0:
                gc.enable()


def finalize(dirs_in_discovery_order):
    """Total sizes/counts bottom-up and sort children by size. Children must
    appear after their parents in the given order."""
    for n in reversed(dirs_in_discovery_order):
        total = 0
        count = 0
        for c in n.children:
            total += c.size
            count += c.count
        n.size = total
        n.count = count
        n.children.sort(key=_size_key, reverse=True)


# In unchanged folders, files at least this big (per the index) are still
# re-checked: large files growing in place (VM images, databases, logs) don't
# touch their folder's mtime, and they are what matters for disk space.
RECHECK_MIN = 1 << 20


class Scanner:
    """Walks a directory tree. Run `scan()` in a worker thread; the counters
    may be read from the UI thread for progress display.

    Delta mode: pass `cached`, a tree from a saved index for the same path.
    A directory whose modification time matches the cached one has had no
    entries added, removed or renamed, so its files are reused from the index
    without being stat'ed; only its subdirectories are checked. `seeds` maps
    absolute paths to cached trees for subfolders (from smaller indexes).
    """

    def __init__(self, root_path, one_filesystem=True, apparent_size=False):
        self.root_path = os.path.abspath(root_path)
        self.one_filesystem = one_filesystem
        self.apparent_size = apparent_size
        self.files = 0
        self.dirs = 0
        self.bytes = 0
        self.errors = 0
        self.reused_dirs = 0     # directories taken from the index unchanged
        self.rescanned_dirs = 0  # directories listed from disk
        self.rechecked_files = 0  # large files re-stat'ed in unchanged dirs
        self.phase = "Scanning"
        self.current = self.root_path
        self.cancelled = False
        self.started = time.monotonic()

    def cancel(self):
        self.cancelled = True

    def scan(self, cached=None, seeds=None):
        with gc_paused():
            return self._scan(cached, seeds)

    def _scan(self, cached, seeds):
        apparent = self.apparent_size
        one_fs = self.one_filesystem
        seeds = seeds or {}
        root_st = os.stat(self.root_path)
        root_dev = root_st.st_dev
        root = Node(self.root_path, None, True)
        root.mtime = root_st.st_mtime_ns
        order = [root]
        if cached is None:
            cached = seeds.get(self.root_path)
        stack = [(root, self.root_path, cached)]
        seen_inodes = set()
        S_ISDIR = stat.S_ISDIR
        join = os.path.join

        while stack:
            if self.cancelled:
                return None
            node, path, old = stack.pop()
            self.current = path

            if (old is not None and old.is_dir and old.mtime == node.mtime
                    and not old.flags & Node.ERROR):
                # Unchanged directory: reuse files, verify subdirectories.
                self.reused_dirs += 1
                children = node.children
                for c in old.children:
                    if not c.is_dir:
                        if c.size >= RECHECK_MIN:
                            self.rechecked_files += 1
                            try:
                                st = os.stat(join(path, c.name), follow_symlinks=False)
                                c.size = st.st_size if apparent else st.st_blocks * 512
                            except OSError:
                                self.errors += 1
                                continue
                        c.parent = node
                        children.append(c)
                        self.files += 1
                        self.bytes += c.size
                        continue
                    cpath = join(path, c.name)
                    try:
                        st = os.stat(cpath, follow_symlinks=False)
                    except OSError:
                        self.errors += 1
                        continue
                    if not S_ISDIR(st.st_mode):
                        continue
                    child = Node(c.name, node, True)
                    child.mtime = st.st_mtime_ns
                    children.append(child)
                    self.dirs += 1
                    if one_fs and st.st_dev != root_dev:
                        child.flags |= Node.MOUNT
                        continue
                    order.append(child)
                    stack.append((child, cpath, c))
                continue

            self.rescanned_dirs += 1
            old_dirs = {}
            if old is not None and old.is_dir:
                old_dirs = {c.name: c for c in old.children if c.is_dir}
            try:
                it = os.scandir(path)
            except OSError:
                node.flags |= Node.ERROR
                self.errors += 1
                continue
            children = node.children
            with it:
                for entry in it:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        self.errors += 1
                        continue
                    if S_ISDIR(st.st_mode):
                        child = Node(entry.name, node, True)
                        child.mtime = st.st_mtime_ns
                        children.append(child)
                        self.dirs += 1
                        if one_fs and st.st_dev != root_dev:
                            child.flags |= Node.MOUNT
                            continue
                        order.append(child)
                        prev = old_dirs.get(entry.name)
                        if prev is None and seeds:
                            prev = seeds.get(entry.path)
                        stack.append((child, entry.path, prev))
                    else:
                        size = st.st_size if apparent else st.st_blocks * 512
                        if st.st_nlink > 1 and not stat.S_ISLNK(st.st_mode):
                            key = (st.st_dev, st.st_ino)
                            if key in seen_inodes:
                                size = 0
                            else:
                                seen_inodes.add(key)
                        children.append(Node(entry.name, node, False, size))
                        self.files += 1
                        self.bytes += size

        # Children are always discovered after their parent, so walking the
        # discovery order backwards totals every subtree bottom-up.
        self.phase = "Finishing"
        finalize(order)
        return root


def mount_point(path):
    """The mount point of the filesystem holding path."""
    path = os.path.realpath(path)
    while not os.path.ismount(path):
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    return path


def filesystem_usage(path):
    """Return (total, free) bytes for the filesystem holding path."""
    st = os.statvfs(path)
    return st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize


REAL_FS = {
    "ext2", "ext3", "ext4", "btrfs", "xfs", "zfs", "f2fs", "vfat", "exfat",
    "ntfs", "ntfs3", "fuseblk", "jfs", "reiserfs", "hfsplus", "bcachefs",
    "nfs", "nfs4", "cifs", "smb3",
}


def list_drives():
    """Mounted real filesystems as [(mountpoint, device, fstype, total, free)]."""
    drives = []
    seen = set()
    try:
        with open("/proc/self/mounts") as f:
            lines = f.readlines()
    except OSError:
        return drives
    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        dev, mnt, fstype = parts[0], parts[1].replace("\\040", " "), parts[2]
        if fstype not in REAL_FS or dev in seen:
            continue
        if mnt.startswith(("/snap/", "/boot/efi", "/var/snap")):
            continue
        seen.add(dev)
        try:
            total, free = filesystem_usage(mnt)
        except OSError:
            continue
        if total == 0:
            continue
        drives.append((mnt, dev, fstype, total, free))
    drives.sort(key=lambda d: d[0])
    return drives


def human_size(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if abs(n) < 1024 or unit == "PB":
            if unit == "B":
                return f"{int(n)} B"
            return f"{n:.1f} {unit}" if n < 100 else f"{n:.0f} {unit}"
        n /= 1024
