"""Looking inside archives and disk images, and deleting entries from them.

Listing uses 7-Zip (`7z`), which reads zip, 7z, rar, tar, iso, wim, cab and
virtual disks (vhdx, vhd, vmdk, qcow2, vdi, raw .img), descending through a
partition table into the filesystem (ext2/3/4, NTFS, FAT, ...) when the disk
holds a single one. Compressed tarballs are read with Python's tarfile, since
7-Zip only shows the .tar inside them.

Deleting:
  zip, 7z, tar, wim    7z d
  tar.gz/.bz2/.xz      rewritten with tarfile
  disk images          guestfish (libguestfs) run through pkexec: it needs
                       root to boot its helper VM on most distributions
  anything else        read-only (rar needs the non-free `rar` tool)
"""

import os
import shutil
import subprocess
import tarfile
import tempfile
import zipfile

from .scanner import Node

ARCHIVE_EXTS = (
    ".zip", ".7z", ".rar", ".tar", ".tgz", ".tar.gz", ".tbz", ".tbz2", ".tar.bz2",
    ".txz", ".tar.xz", ".tar.zst", ".tzst", ".jar", ".war", ".apk", ".cab", ".wim",
    ".iso", ".vhd", ".vhdx", ".avhdx", ".vmdk", ".qcow2", ".qcow", ".vdi", ".img",
)
TARBALL_EXTS = (".tgz", ".tar.gz", ".tbz", ".tbz2", ".tar.bz2", ".txz", ".tar.xz")

# 7-Zip archive types it can delete from in place.
SEVENZIP_WRITABLE = {"zip", "7z", "tar", "wim"}
# Container types that hold a disk, and the qemu format name for guestfish.
DISK_FORMATS = {"vhdx": "vhdx", "vhd": "vpc", "vmdk": "vmdk", "qcow": "qcow2",
                "vdi": "vdi", "gpt": "raw", "mbr": "raw", "ext": "raw", "ntfs": "raw",
                "fat": "raw"}
WRITABLE_FS = {"ext", "ntfs", "fat"}


class ArchiveError(Exception):
    pass


def is_archive_name(name):
    return name.lower().endswith(ARCHIVE_EXTS)


def _is_tarball(path):
    return path.lower().endswith(TARBALL_EXTS)


def sevenzip():
    for name in ("7zz", "7z"):
        p = shutil.which(name)
        if p:
            return p
    return None


class ArchiveInfo:
    """What was learned while listing: how the archive can be changed."""

    def __init__(self, path, types, backend, note=""):
        self.path = path
        self.types = types        # e.g. ["VHDX", "GPT", "Ext"]
        self.backend = backend    # "7z", "tar", "guestfish" or None (read-only)
        self.note = note          # why it is read-only / caveats

    @property
    def kind(self):
        return " → ".join(self.types) if self.types else "archive"

    @property
    def is_disk(self):
        return self.backend == "guestfish"


# ---- listing ---------------------------------------------------------------

def list_archive(path, cancelled=lambda: False):
    """Return (entries, ArchiveInfo); entries are (relpath, is_dir, size)
    with size being the space the entry takes inside the archive where that
    is known for every file (compressed size), else its uncompressed size."""
    if _is_tarball(path):
        return _list_tar(path, cancelled), ArchiveInfo(path, ["tar"], "tar")
    exe = sevenzip()
    if exe is None:
        if zipfile.is_zipfile(path):
            return _list_zip(path), ArchiveInfo(
                path, ["zip"], None, "Install 7-Zip (p7zip-full / 7zip) to delete entries.")
        if tarfile.is_tarfile(path):
            return _list_tar(path, cancelled), ArchiveInfo(path, ["tar"], "tar")
        raise ArchiveError("7-Zip is needed to look inside this file.\n"
                           "Install it with: sudo apt install 7zip")
    return _list_7z(exe, path, cancelled)


def _list_7z(exe, path, cancelled):
    # -p_ : a dummy password, so encrypted archives fail instead of prompting.
    cmd = [exe, "l", "-slt", "-sccUTF-8", "-p_", "--", path]
    # stderr goes to a file: a pipe could fill up with warnings and stall 7z.
    errf = tempfile.TemporaryFile()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf,
                            stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                            errors="surrogateescape", env=_c_env())
    types = []
    raw = []          # (path, is_dir, size, packed or None)
    in_entries = False
    cur = {}

    def flush():
        if "Path" in cur:
            if in_entries:
                is_dir = cur.get("Folder") == "+" or cur.get("Attributes", "").startswith("D")
                size = _int(cur.get("Size"))
                packed = cur.get("Packed Size")
                raw.append((cur["Path"], is_dir, size,
                            _int(packed) if packed not in (None, "") else None))
            elif "Type" in cur:
                types.append(cur["Type"])
        cur.clear()

    for line in proc.stdout:
        if cancelled():
            proc.kill()
            proc.wait()
            proc.stdout.close()
            errf.close()
            raise ArchiveError("cancelled")
        line = line.rstrip("\n")
        if line == "----------":
            flush()
            in_entries = True
            continue
        if line in ("--", "----") or not line:
            flush()
            continue
        k, sep, v = line.partition(" = ")
        if sep:
            cur[k] = v
        elif line.endswith(" ="):
            cur[line[:-2]] = ""
    flush()
    rc = proc.wait()
    proc.stdout.close()
    errf.seek(0)
    err = errf.read().decode("utf-8", "replace")
    errf.close()
    if not raw and rc != 0:
        msg = err.strip() or f"7-Zip exited with status {rc}"
        if "Wrong password" in msg or "encrypted" in msg.lower():
            msg = "The archive is encrypted."
        raise ArchiveError(msg)

    files_packed = [p for _, d, _, p in raw if not d]
    use_packed = bool(files_packed) and all(p is not None for p in files_packed)
    entries = [(p, d, (pk if use_packed else s)) for p, d, s, pk in raw]
    return entries, _info_for(path, types)


def _info_for(path, types):
    low = [t.lower() for t in types]
    if not low:
        return ArchiveInfo(path, types, None, "Unknown format.")
    top, last = low[0], low[-1]
    if len(low) == 1 and top in SEVENZIP_WRITABLE:
        return ArchiveInfo(path, types, "7z")
    if top in DISK_FORMATS and last in WRITABLE_FS:
        if not (shutil.which("guestfish") and shutil.which("pkexec")):
            return ArchiveInfo(path, types, None,
                               "Deleting inside disk images needs libguestfs-tools.")
        return ArchiveInfo(path, types, "guestfish")
    if top in DISK_FORMATS:
        return ArchiveInfo(path, types, None,
                           "This disk holds several partitions; they are shown as "
                           "boxes but cannot be opened or changed here.")
    if top.startswith("rar"):
        return ArchiveInfo(path, types, None, "RAR archives are read-only.")
    return ArchiveInfo(path, types, None, f"{types[0]} archives are read-only.")


def _list_tar(path, cancelled):
    entries = []
    try:
        with tarfile.open(path, "r:*") as tf:
            for m in tf:
                if cancelled():
                    raise ArchiveError("cancelled")
                name = _norm(m.name)
                if name:
                    entries.append((name, m.isdir(), m.size if m.isreg() else 0))
    except (tarfile.TarError, OSError, EOFError) as e:
        raise ArchiveError(f"Could not read the archive: {e}") from e
    return entries


def _list_zip(path):
    try:
        with zipfile.ZipFile(path) as zf:
            return [(_norm(i.filename), i.is_dir(), i.compress_size)
                    for i in zf.infolist() if _norm(i.filename)]
    except (zipfile.BadZipFile, OSError) as e:
        raise ArchiveError(f"Could not read the archive: {e}") from e


def _norm(name):
    parts = [p for p in name.replace("\\", "/").split("/") if p not in ("", ".")]
    return "/".join(parts)


def _int(s):
    try:
        return int(s)
    except (TypeError, ValueError):
        return 0


def _c_env():
    env = dict(os.environ)
    env["LC_ALL"] = "C.UTF-8"
    return env


# ---- tree ------------------------------------------------------------------

def graft(node, entries):
    """Turn file node `node` into a folder holding the archive's entries. Its
    own size stays the archive's size on disk; the entries fill its box in
    proportion to their sizes inside it."""
    node.is_dir = True
    node.flags |= Node.ARCHIVE
    node.children = []
    dirs = {"": node}
    order = []

    def ensure(rel):
        d = dirs.get(rel)
        if d is None:
            head, _, tail = rel.rpartition("/")
            parent = ensure(head)
            d = Node(tail, parent, True)
            d.flags |= Node.INNER
            parent.children.append(d)
            dirs[rel] = d
            order.append(d)
        return d

    for rel, is_dir, size in entries:
        rel = _norm(rel)
        if not rel:
            continue
        if is_dir:
            ensure(rel)
            continue
        head, _, tail = rel.rpartition("/")
        parent = ensure(head)
        f = Node(tail, parent, False, max(0, size))
        f.flags |= Node.INNER
        parent.children.append(f)

    # Totals bottom-up (children were created after their parents).
    for d in reversed(order):
        d.size = sum(c.size for c in d.children)
        d.count = sum(c.count for c in d.children)
        d.children.sort(key=lambda n: n.size, reverse=True)
    node.children.sort(key=lambda n: n.size, reverse=True)


def ungraft(node):
    node.is_dir = False
    node.children = None
    node.count = 1
    node.flags &= ~Node.ARCHIVE


def archive_of(node):
    """The archive node holding an INNER node, and the entry path within it."""
    parts = []
    n = node
    while n is not None and n.flags & Node.INNER:
        parts.append(n.name)
        n = n.parent
    if n is None or not n.flags & Node.ARCHIVE:
        return None, None
    return n, "/".join(reversed(parts))


# ---- deleting --------------------------------------------------------------

def delete_entries(info, rel_paths):
    """Remove entries (files or whole folders) from the archive in place."""
    if info.backend == "7z":
        _delete_7z(info.path, rel_paths)
    elif info.backend == "tar":
        _delete_tar(info.path, rel_paths)
    elif info.backend == "guestfish":
        _delete_guestfish(info, rel_paths)
    else:
        raise ArchiveError(info.note or "This archive cannot be changed.")


def _delete_7z(path, rel_paths):
    # -spd: no wildcard matching, so names containing * or ? are literal.
    cmd = [sevenzip(), "d", "-y", "-spd", "-sccUTF-8", "-p_", "--", path, *rel_paths]
    r = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                       env=_c_env())
    if r.returncode != 0:
        raise ArchiveError((r.stderr or r.stdout).strip()
                           or f"7-Zip exited with status {r.returncode}")


def _tar_compression(path):
    with open(path, "rb") as f:
        magic = f.read(6)
    if magic.startswith(b"\x1f\x8b"):
        return "gz"
    if magic.startswith(b"BZh"):
        return "bz2"
    if magic.startswith(b"\xfd7zXZ\x00"):
        return "xz"
    return ""


def _delete_tar(path, rel_paths):
    drop = set(rel_paths)

    def removed(name):
        name = _norm(name)
        while name:
            if name in drop:
                return True
            name = name.rpartition("/")[0]
        return False

    comp = _tar_compression(path)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".diskmonger-",
                               suffix=".tmp")
    os.close(fd)
    try:
        with tarfile.open(path, "r:*") as src, \
                tarfile.open(tmp, "w:" + comp, format=src.format) as dst:
            for m in src:
                if removed(m.name):
                    continue
                dst.addfile(m, src.extractfile(m) if m.isreg() else None)
        shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except (tarfile.TarError, OSError, EOFError) as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise ArchiveError(f"Could not rewrite the archive: {e}") from e


# The guestfish step runs as root via pkexec, since libguestfs needs to read
# the host kernel (root-only on Ubuntu/Pop!_OS) to boot its helper VM. The
# image holds one filesystem (7-Zip only descends into a disk when it does),
# so the first one libguestfs recognises is mounted.
def _delete_guestfish(info, rel_paths):
    for p in rel_paths:
        if p.startswith("[") or ":" == p:
            raise ArchiveError(f"Cannot delete {p}: it is filesystem metadata.")
    fmt = DISK_FORMATS.get(info.types[0].lower(), "raw")
    # Build "rm-rf /a : rm-rf /b" as separate argv words (no shell quoting).
    words = []
    for p in rel_paths:
        if words:
            words.append(":")
        words += ["rm-rf", "/" + p]
    script = (
        'set -eu\n'
        'img="$1"; fmt="$2"; shift 2\n'
        'dev=$(guestfish --ro --format="$fmt" -a "$img" run : list-filesystems'
        ' | awk -F": " \'$2 != "unknown" && $2 != "swap" { print $1; exit }\')\n'
        '[ -n "$dev" ] || { echo "No filesystem found in the image" >&2; exit 1; }\n'
        'exec guestfish --rw --format="$fmt" -a "$img" -m "$dev" -- "$@"\n'
    )
    cmd = ["pkexec", "/bin/sh", "-c", script, "diskmonger", info.path, fmt, *words]
    r = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if r.returncode in (126, 127) and not r.stderr.strip():
        raise ArchiveError("Administrator authentication was cancelled.")
    if r.returncode != 0:
        raise ArchiveError((r.stderr or r.stdout).strip()
                           or f"guestfish exited with status {r.returncode}")
