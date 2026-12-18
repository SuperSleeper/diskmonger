"""Where trashed files actually live, and freeing that space.

Moving a file to the trash frees nothing: the desktop trash keeps it on the
same drive (~/.local/share/Trash for the home drive, <drive>/.Trash-<uid> for
others) until the trash is emptied.
"""

import os
import shutil
import stat
import subprocess
import sys

from .scanner import local_disk_mounts


def trash_dirs():
    """Existing trash folders of this user: [(path, mount point or "")]."""
    uid = os.getuid()
    home = os.path.join(os.environ.get("XDG_DATA_HOME")
                        or os.path.expanduser("~/.local/share"), "Trash")
    out = [(home, "")] if os.path.isdir(home) else []
    for mnt in sorted(local_disk_mounts()):
        for d in (os.path.join(mnt, f".Trash-{uid}"), os.path.join(mnt, ".Trash", str(uid))):
            if os.path.isdir(d) and not os.path.samefile(d, home):
                out.append((d, mnt))
    return out


def usage(path):
    """Disk space used under path (bytes), not following symlinks."""
    total = 0
    stack = [path]
    while stack:
        p = stack.pop()
        try:
            it = os.scandir(p)
        except OSError:
            continue
        with it:
            for e in it:
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                total += st.st_blocks * 512
                if stat.S_ISDIR(st.st_mode):
                    stack.append(e.path)
    return total


def empty_all():
    """Empty every trash folder (home and other drives), like the file
    manager's Empty Trash. Raises OSError with the reason on failure."""
    if shutil.which("gio"):
        r = subprocess.run(["gio", "trash", "--empty"], capture_output=True, text=True)
        if r.returncode == 0:
            return
    # Fallback: clear files/ and info/ of each trash folder ourselves.
    errors = []
    for d, _ in trash_dirs():
        for sub in ("files", "info", "expunged"):
            base = os.path.join(d, sub)
            try:
                names = os.listdir(base)
            except OSError:
                continue
            for n in names:
                try:
                    remove(os.path.join(base, n))
                except OSError as e:
                    errors.append(str(e))
    if errors:
        raise OSError("\n".join(errors[:5]))


def remove(path):
    """Delete permanently: a file, link, or whole folder."""
    if os.path.isdir(path) and not os.path.islink(path):
        errors = []
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=lambda f, p, e: errors.append(f"{p}: {e}"))
        else:
            shutil.rmtree(path, onerror=lambda f, p, e: errors.append(f"{p}: {e[1]}"))
        if errors:
            raise OSError("\n".join(errors[:5]))
    else:
        os.unlink(path)
