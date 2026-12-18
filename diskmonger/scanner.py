"""Filesystem scanner: builds an in-memory tree of sizes."""

import contextlib
import gc
import os
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout


class Node:
    __slots__ = ("name", "parent", "children", "size", "count", "is_dir", "flags",
                 "mtime")

    # flags
    ERROR = 1        # directory could not be read (permission etc.)
    MOUNT = 2        # another filesystem mounted here, not descended
    FREE = 4         # virtual "free space" node
    # In-memory only (never saved to an index):
    ARCHIVE = 8      # archive/disk image file opened to show its contents
    INNER = 16       # entry inside an opened archive
    SEARCH = 32      # virtual root holding search results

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

# On network filesystems each folder listing waits on a server round trip
# (about 1.5 s per folder on an rclone Google Drive mount), so this many are
# read at once. Local disks are read one at a time: there it would not help.
REMOTE_WORKERS = 16


def _read_dir(path):
    """List a directory with each entry's lstat: ([(name, path, st)], errors),
    or (None, 1) if it cannot be read. Runs in pool threads."""
    try:
        it = os.scandir(path)
    except OSError:
        return None, 1
    out = []
    errors = 0
    with it:
        for entry in it:
            try:
                out.append((entry.name, entry.path, entry.stat(follow_symlinks=False)))
            except OSError:
                errors += 1
    return out, errors


class Scanner:
    """Walks a directory tree. Run `scan()` in a worker thread; the counters
    may be read from the UI thread for progress display.

    Delta mode: pass `cached`, a tree from a saved index for the same path.
    A directory whose modification time matches the cached one has had no
    entries added, removed or renamed, so its files are reused from the index
    without being stat'ed; only its subdirectories are checked. `seeds` maps
    absolute paths to cached trees for subfolders (from smaller indexes).

    Network filesystems (rclone, sshfs, NFS, SMB, ...) are handled
    differently: folders are listed in parallel, and every folder is listed
    again on a delta scan, since their folder timestamps can't be trusted
    (Google Drive does not update a folder's time when files are added).
    """

    def __init__(self, root_path, one_filesystem=True, apparent_size=False, remote=None):
        self.root_path = os.path.abspath(root_path)
        self.remote = is_remote(self.root_path) if remote is None else remote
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
        self.current_since = time.monotonic()   # when work on `current` began
        self.reading = 0          # folder listings in progress (remote mode)
        self.cancelled = False
        self.started = time.monotonic()

    def cancel(self):
        self.cancelled = True

    def scan(self, cached=None, seeds=None):
        if not self.remote:
            with gc_paused():
                return self._scan(cached, seeds, None)
        pool = ThreadPoolExecutor(REMOTE_WORKERS, thread_name_prefix="diskmonger-list")
        try:
            with gc_paused():
                return self._scan(cached, seeds, pool)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    def _scan(self, cached, seeds, pool):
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
        # Disks mounted below the folder picked are scanned too (see
        # entered_mounts); only other mount points stop a one-filesystem scan.
        enter = entered_mounts(self.root_path) if one_fs else set()
        devs = {root_dev}   # filesystems being scanned: the root's + entered disks
        S_ISDIR = stat.S_ISDIR
        join = os.path.join
        trust_mtime = not self.remote
        # Remote mode: a folder's listing is requested as soon as the folder
        # is found, so up to REMOTE_WORKERS listings are in flight while the
        # tree is built from the ones that came back.
        pending = {}

        def want(p):
            if pool is not None:
                pending[p] = pool.submit(_read_dir, p)

        want(self.root_path)
        while stack:
            if self.cancelled:
                return None
            node, path, old = stack.pop()
            if path != self.current:
                self.current = path
                self.current_since = time.monotonic()

            # A folder that could not be read, or a mount point that was not
            # entered, was never listed: its (empty) children prove nothing.
            if (trust_mtime and old is not None and old.is_dir
                    and old.mtime == node.mtime
                    and not old.flags & (Node.ERROR | Node.MOUNT)):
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
                    if one_fs and st.st_dev not in devs:
                        if cpath not in enter:
                            child.flags |= Node.MOUNT
                            continue
                        devs.add(st.st_dev)
                    order.append(child)
                    stack.append((child, cpath, c))
                continue

            self.rescanned_dirs += 1
            old_dirs = {}
            if old is not None and old.is_dir:
                old_dirs = {c.name: c for c in old.children if c.is_dir}
            fut = pending.pop(path, None)
            if fut is not None:
                self.reading = len(pending) + 1
                while True:
                    if self.cancelled:
                        return None
                    try:
                        listing, errs = fut.result(timeout=0.25)
                        break
                    except FutureTimeout:
                        continue
            else:
                listing, errs = _read_dir(path)
            self.errors += errs
            if listing is None:
                node.flags |= Node.ERROR
                continue
            children = node.children
            for name, epath, st in listing:
                if S_ISDIR(st.st_mode):
                    child = Node(name, node, True)
                    child.mtime = st.st_mtime_ns
                    children.append(child)
                    self.dirs += 1
                    if one_fs and st.st_dev not in devs:
                        if epath not in enter:
                            child.flags |= Node.MOUNT
                            continue
                        devs.add(st.st_dev)
                    order.append(child)
                    prev = old_dirs.get(name)
                    if prev is None and seeds:
                        prev = seeds.get(epath)
                    stack.append((child, epath, prev))
                    want(epath)
                else:
                    size = st.st_size if apparent else st.st_blocks * 512
                    if st.st_nlink > 1 and not stat.S_ISLNK(st.st_mode):
                        key = (st.st_dev, st.st_ino)
                        if key in seen_inodes:
                            size = 0
                        else:
                            seen_inodes.add(key)
                    children.append(Node(name, node, False, size))
                    self.files += 1
                    self.bytes += size

        # Children are always discovered after their parent, so walking the
        # discovery order backwards totals every subtree bottom-up.
        self.reading = 0
        self.phase = "Finishing"
        finalize(order)
        return root


def _squash(s):
    """Lowercase and drop separators, so "metro exodus" matches
    "Metro_Exodus" and "MetroExodus" alike."""
    return "".join(ch for ch in s.lower() if ch.isalnum() or ch in "*?[]")


def search(root, query, cancelled=lambda: False):
    """Topmost nodes under root whose name matches query: a match's own
    contents are not searched, so results never overlap and their sizes add
    up. Plain text matches anywhere in the name, ignoring case, spaces and
    punctuation; text with * or ? is a glob over the whole name."""
    import fnmatch
    q = query.strip()
    if not q:
        return []
    if any(ch in q for ch in "*?["):
        pat = q.lower()
        match = lambda name: fnmatch.fnmatchcase(name.lower(), pat)  # noqa: E731
    else:
        sq = _squash(q)
        if not sq:
            return []
        match = lambda name: sq in _squash(name)  # noqa: E731
    out = []
    stack = [root]
    while stack:
        if cancelled():
            return None
        n = stack.pop()
        for c in list(n.children):
            if c.flags & Node.FREE:
                continue
            if match(c.name):
                out.append(c)
            elif c.is_dir and c.children:
                stack.append(c)
    out.sort(key=_size_key, reverse=True)
    return out


def search_root(query, matches):
    """A virtual folder showing matches side by side. The matches keep their
    real parents, so paths and actions on them still work."""
    v = Node(f"Search: {query.strip()}", None, True)
    v.flags |= Node.SEARCH
    v.children = list(matches)
    v.size = sum(c.size for c in matches)
    v.count = sum(c.count for c in matches)
    return v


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


NETWORK_FS = {"nfs", "nfs4", "cifs", "smb3"}


def _unescape_mount(field):
    """/proc/self/mounts writes space, tab, newline and backslash as octal."""
    for esc, ch in (("\\040", " "), ("\\011", "\t"), ("\\012", "\n"),
                    ("\\134", "\\")):
        field = field.replace(esc, ch)
    return field


def _mount_entry(path):
    """(mount point, fstype) of the mount holding path (longest match)."""
    path = os.path.realpath(path)
    best = ("/", "")
    try:
        with open("/proc/self/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mnt = _unescape_mount(parts[1])
                prefix = mnt.rstrip("/") + "/"
                if (path == mnt or path.startswith(prefix)) and len(mnt) >= len(best[0]):
                    best = (mnt, parts[2])
    except OSError:
        pass
    return best


def is_remote(path):
    """Whether path is on a network or user-space filesystem (rclone, sshfs,
    gvfs, NFS, SMB, ...), where every folder listing is slow. ntfs-3g shows
    as "fuseblk", a local disk, so it doesn't count."""
    fstype = _mount_entry(path)[1]
    return fstype in NETWORK_FS or fstype.startswith(("fuse.", "davfs", "9p"))


def local_disk_mounts():
    """Mount points of local disk filesystems (no network or system mounts)."""
    out = set()
    try:
        with open("/proc/self/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 3 and parts[2] in REAL_FS - NETWORK_FS:
                    out.add(_unescape_mount(parts[1]))
    except OSError:
        pass
    return out


def entered_mounts(root, mounts=None):
    """Disks a one-filesystem scan of root goes into: the local disks mounted
    below it. Picking a folder means "show me what's in here", drives included
    (e.g. /media/<user>, which holds nothing but drives). A scan of / is the
    exception, so it stays on the system disk instead of crawling them all."""
    root = os.path.abspath(root)
    if root == "/":
        return set()
    if mounts is None:
        mounts = local_disk_mounts()
    prefix = root.rstrip("/") + "/"
    return {m for m in mounts if m.startswith(prefix)}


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
        dev, mnt, fstype = parts[0], _unescape_mount(parts[1]), parts[2]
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
