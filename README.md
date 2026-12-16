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
