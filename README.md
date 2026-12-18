# DiskMonger

A treemap disk-space viewer for Linux, in the spirit of the classic (now
abandoned) SpaceMonger. Every file and folder is a box sized by how much disk
it uses; folders are framed with a title bar and nested inside their parent,
coloured by depth.

## Run

```sh
python3 -m diskmonger            # start screen with a drive picker
python3 -m diskmonger ~/Downloads
./install.sh                     # adds `diskmonger` command + app-menu entry
```

Requires Python 3.10+, PyGObject and GTK 4.10+ (`apt install python3-gi gir1.2-gtk-4.0`
— already present on Pop!_OS / Ubuntu 24.04 desktops). No other dependencies.

## Using it

| Action | How |
|---|---|
| Select / see details | click (status bar + tooltip show path, size, file count) |
| Zoom into folder | double-click, or Enter on the selection |
| Zoom out | Backspace, Alt+Up, mouse back button, or ↑ toolbar button |
| Zoom to top | Home |
| Open a file | double-click it |
| Context menu | right-click: Open, Show in File Manager, Terminal Here, Copy Path, Move to Trash |
| Trash selection | Delete (asks first; uses the desktop trash, not permanent delete) |
| Rescan | F5 (quick delta, keeps your zoom position) |
| Full rescan | Shift+F5 (ignores the saved index) |
| More / less detail | Ctrl+= / Ctrl+- |
| Filter by name | Ctrl+F, type (Esc clears) |
| Look inside an archive / disk image | double-click it, or right-click → Look Inside |
| Delete from an archive | select an entry inside it, Delete (asks first) |

## Filtering by name

Typing in the search box replaces the map with every file or folder whose
name matches, side by side, sized against their combined total (shown in the
title strip and status bar). Only the topmost match is taken: a match's own
contents aren't listed again, so "Metro Exodus" finds the game folder, its
shader cache and its compatdata folder once each. Case, spaces and punctuation
are ignored (`metro exodus` matches `Metro_Exodus` and `MetroExodus`); use `*`
and `?` for a wildcard pattern such as `*.iso`. Zoom into any result and zoom
out again to return to the results.

## Archives and virtual disks

zip, 7z, rar, tar (also .tar.gz/.bz2/.xz), iso, wim, cab, jar/apk and virtual
disks (vhdx, vhd, vmdk, qcow2, vdi, raw .img) open in place: the file keeps
its size in the map and its contents fill its box in proportion to the space
they take inside it. Listing uses 7-Zip (`sudo apt install 7zip`), which
reads through a disk's partition table into ext2/3/4, NTFS or FAT when the
disk holds one filesystem; a disk with several partitions shows them as boxes.

Deleting inside an archive is permanent (there is no trash in there):

- zip, 7z, tar, wim: done with 7-Zip; the archive shrinks.
- .tar.gz/.bz2/.xz: the archive is rewritten without the entry.
- Disk images: done with libguestfs (`guestfish`, from libguestfs-tools),
  which asks for your password since it must read the host kernel. Shut down
  any VM or WSL using the disk first. The image file does not shrink: the
  space is freed inside the disk (compact it afterwards, e.g. `virt-sparsify`).
- rar and iso are read-only.

Menu options: show free space (when scanning a mount point), stay on one
filesystem (like `du -x`, on by default), and apparent size vs. real disk
usage (default: disk usage, hard links counted once).

## Saved index and delta scans

Every scan is saved to `~/.cache/diskmonger/indexes/`. Next time you open the
same folder, the saved map appears immediately and a delta scan runs in the
background (spinner in the title bar), then the map refreshes in place.

- A folder whose modification time hasn't changed has had nothing added,
  removed or renamed, so its files are reused from the index without being
  checked; only its subfolders are visited.
- Files of 1 MB or more are re-checked even in unchanged folders, so big
  files growing in place (VM images, databases, logs) are caught.
- Opening a folder scans only that folder. If a larger index covers it (e.g.
  you scanned `/` before), its part of that index is used and the result is
  merged back, so there's only ever one copy. Scanning a parent later absorbs
  any smaller indexes inside it.
- Not caught by a delta: small files (< 1 MB) that grow in place in folders
  where nothing else changed. Use Full Rescan (Shift+F5) if you suspect that.
- ☰ → Forget Saved Indexes deletes them all.

Measured on a 3.1M-file root filesystem: full scan 9 s warm / 44 s cold,
index load 2 s, delta 1.5 s, index size 28 MB.

## Layout

- `diskmonger/scanner.py` — threaded filesystem walk (full or delta), size tree
- `diskmonger/index.py` — compact on-disk index (save/load/merge)
- `diskmonger/treemap.py` — squarified treemap with nested folder frames
- `diskmonger/view.py` — GTK 4 widget (GSK snapshot rendering, hit testing)
- `diskmonger/app.py` — window, actions, dialogs

Tests: `python3 -m unittest discover -s tests -t .`
