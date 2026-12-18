"""Main window and application."""

import os
import subprocess
import sys
import threading
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

from . import archive, trash  # noqa: E402
from .index import IndexStore, subtree  # noqa: E402
from .scanner import (REMOTE_WORKERS, Node, Scanner, filesystem_usage,  # noqa: E402
                      human_size, list_drives,  # noqa: E402
                      mount_point, search, search_root)  # noqa: E402
from .view import TreemapView  # noqa: E402

APP_ID = "io.github.diskmonger"
APP_NAME = "DiskMonger"

CSS = b"""
.statusbar { padding: 3px 8px; border-top: 1px solid alpha(currentColor, 0.15); }
.drive-row { padding: 6px; }
.big-title { font-size: 20pt; font-weight: bold; }
"""


class MainWindow(Gtk.ApplicationWindow):
    def __init__(self, app, start_path=None):
        super().__init__(application=app, title=APP_NAME)
        self.set_default_size(1100, 750)
        self.scanner = None
        self.root = None
        self.one_fs = True
        self.apparent = False
        # Free space dwarfs a single folder, so hide it when opened on one
        # (e.g. from the file manager); keep it for the stand-alone drive picker.
        self.show_free = start_path is None
        self.index_store = IndexStore()
        self._scan_in_place = False
        self._search_gen = 0
        self._search_query = ""
        # Opened archives by path: (entries, ArchiveInfo, (size, mtime)), so
        # they stay open when a rescan replaces the tree.
        self._open_archives = {}
        self._archive_busy = False

        self._build_header()
        self._build_body()
        self._build_actions()
        self._update_sensitivity()

        if start_path:
            self.start_scan(start_path)

    # ---- UI construction --------------------------------------------------

    def _build_header(self):
        hb = Gtk.HeaderBar()
        self.set_titlebar(hb)
        self.title_label = Gtk.Label(label=APP_NAME, css_classes=["title"],
                                     ellipsize=Pango.EllipsizeMode.START)
        hb.set_title_widget(self.title_label)

        def btn(icon, action, tip):
            b = Gtk.Button(icon_name=icon, action_name=action, tooltip_text=tip)
            return b

        hb.pack_start(btn("document-open-symbolic", "win.open", "Scan a folder (Ctrl+O)"))
        hb.pack_start(btn("view-refresh-symbolic", "win.rescan", "Rescan (F5)"))
        hb.pack_start(btn("go-up-symbolic", "win.zoom-out", "Zoom out (Backspace)"))
        hb.pack_start(btn("go-home-symbolic", "win.zoom-root", "Zoom to top (Home)"))

        menu = Gio.Menu()
        view_sec = Gio.Menu()
        view_sec.append("Show free space", "win.show-free")
        view_sec.append("More detail", "win.detail-more")
        view_sec.append("Less detail", "win.detail-less")
        menu.append_section(None, view_sec)
        scan_sec = Gio.Menu()
        scan_sec.append("Empty Trash…", "win.empty-trash")
        scan_sec.append("Full Rescan (ignore saved index)", "win.full-rescan")
        scan_sec.append("Forget Saved Indexes", "win.forget-indexes")
        scan_sec.append("Stay on one filesystem", "win.one-fs")
        scan_sec.append("Use apparent size (not disk usage)", "win.apparent")
        menu.append_section(None, scan_sec)
        other = Gio.Menu()
        other.append("Choose drive…", "win.home-screen")
        other.append("About", "win.about")
        other.append("Close Window", "win.close")
        other.append("Quit", "win.quit")
        menu.append_section(None, other)
        mb = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu,
                            tooltip_text="Menu")
        hb.pack_end(mb)
        self.header_spinner = Gtk.Spinner(visible=False,
                                          tooltip_text="Checking for changes…")
        hb.pack_end(self.header_spinner)
        self.search_entry = Gtk.SearchEntry(
            placeholder_text="Filter by name (Ctrl+F)", width_chars=24, search_delay=300,
            tooltip_text="Show every matching file or folder side by side, sized "
                         "against their combined total.\nCase, spaces and punctuation "
                         "are ignored; use * and ? for a wildcard pattern.")
        self.search_entry.connect("search-changed", self._on_search_changed)
        self.search_entry.connect("stop-search", lambda e: e.set_text(""))
        self.search_entry.connect("activate", lambda e: self.view.grab_focus())
        hb.pack_end(self.search_entry)

    def _build_body(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_child(box)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE,
                               vexpand=True)
        box.append(self.stack)

        # Welcome / drive picker
        welcome = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                          halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        welcome.append(Gtk.Label(label=APP_NAME, css_classes=["big-title"]))
        welcome.append(Gtk.Label(label="See what's taking up your disk space.",
                                 css_classes=["dim-label"]))
        self.drive_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE,
                                      css_classes=["boxed-list"])
        self.drive_list.connect("row-activated", self._on_drive_activated)
        welcome.append(self.drive_list)
        row = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER)
        home_btn = Gtk.Button(label="Scan Home Folder")
        home_btn.connect("clicked", lambda *_: self.start_scan(os.path.expanduser("~")))
        row.append(home_btn)
        row.append(Gtk.Button(label="Choose Folder…", action_name="win.open",
                              css_classes=["suggested-action"]))
        welcome.append(row)
        self.stack.add_named(welcome, "welcome")

        # Scanning
        scanning = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                           halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        self.spinner = Gtk.Spinner(width_request=48, height_request=48)
        scanning.append(self.spinner)
        self.scan_title = Gtk.Label(css_classes=["big-title"])
        scanning.append(self.scan_title)
        self.scan_stats = Gtk.Label()
        scanning.append(self.scan_stats)
        self.scan_current = Gtk.Label(ellipsize=Pango.EllipsizeMode.MIDDLE, max_width_chars=70,
                                      css_classes=["dim-label"])
        scanning.append(self.scan_current)
        cancel = Gtk.Button(label="Cancel", halign=Gtk.Align.CENTER)
        cancel.connect("clicked", lambda *_: self.cancel_scan())
        scanning.append(cancel)
        self.stack.add_named(scanning, "scanning")

        # Map
        self.view = TreemapView()
        self.view.connect("hover-changed", lambda v, n: self._update_status(n))
        self.view.connect("selection-changed", self._on_selection_changed)
        self.view.connect("zoom-changed", self._on_zoom_changed)
        self.view.connect("context-menu", self._on_context_menu)
        self.view.connect("activate-file", self._on_activate_file)
        self.stack.add_named(self.view, "map")

        self.status = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE, css_classes=["statusbar"])
        box.append(self.status)

        self._populate_drives()
        self.stack.set_visible_child_name("welcome")

        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def _populate_drives(self):
        while (row := self.drive_list.get_first_child()) is not None:
            self.drive_list.remove(row)
        for mnt, dev, fstype, total, free in list_drives():
            used = total - free
            r = Gtk.Box(spacing=12, css_classes=["drive-row"])
            r.append(Gtk.Image(icon_name="drive-harddisk-symbolic", pixel_size=24))
            info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
            info.append(Gtk.Label(label=mnt, xalign=0, css_classes=["heading"]))
            info.append(Gtk.Label(
                label=f"{dev} · {fstype} · {human_size(used)} used of {human_size(total)}"
                      f" · {human_size(free)} free",
                xalign=0, css_classes=["dim-label", "caption"]))
            bar = Gtk.LevelBar(min_value=0, max_value=1, value=used / total,
                               width_request=360)
            info.append(bar)
            r.append(info)
            lbr = Gtk.ListBoxRow(child=r)
            lbr.mount = mnt
            self.drive_list.append(lbr)

    def _build_actions(self):
        def add(name, cb, accels=()):
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", lambda *_: cb())
            self.add_action(a)
            if accels:
                self.get_application().set_accels_for_action(f"win.{name}", list(accels))
            return a

        def toggle(name, attr, cb):
            a = Gio.SimpleAction.new_stateful(name, None,
                                              GLib.Variant.new_boolean(getattr(self, attr)))

            def changed(action, value):
                action.set_state(value)
                setattr(self, attr, value.get_boolean())
                cb()
            a.connect("change-state", changed)
            self.add_action(a)

        add("open", self.choose_folder, ["<Ctrl>o"])
        add("rescan", self.rescan, ["F5", "<Ctrl>r"])
        add("full-rescan", self.full_rescan, ["<Shift>F5", "<Ctrl><Shift>r"])
        add("forget-indexes", self.forget_indexes)
        add("zoom-out", self.view.zoom_out, ["BackSpace", "<Alt>Up"])
        add("zoom-root", self.view.zoom_home, ["Home"])
        add("find", self._focus_search, ["<Ctrl>f"])
        add("empty-trash", self.empty_trash)
        add("item-delete", lambda: self._trash_selected(permanent=True), ["<Shift>Delete"])
        add("item-look-inside", lambda: self.look_inside(self.view.selected))
        add("item-close-archive", lambda: self.close_archive(self.view.selected))
        add("zoom-in", self._zoom_selected, ["Return"])
        add("detail-more", lambda: self.view.set_detail(self.view.params.min_box - 2),
            ["<Ctrl>plus", "<Ctrl>equal"])
        add("detail-less", lambda: self.view.set_detail(self.view.params.min_box + 2),
            ["<Ctrl>minus"])
        add("home-screen", self.show_welcome)
        add("about", self.show_about)
        add("close", self.close, ["<Ctrl>w"])
        add("quit", lambda: self.get_application().quit(), ["<Ctrl>q"])
        add("item-open", lambda: self._open_node(self.view.selected))
        add("item-reveal", lambda: self._reveal_node(self.view.selected))
        add("item-copy-path", self._copy_path, ["<Ctrl>c"])
        add("item-trash", self._trash_selected, ["Delete"])
        add("item-zoom", self._zoom_selected)
        add("item-terminal", lambda: self._terminal_here(self.view.selected))
        toggle("show-free", "show_free", self._apply_free_space)
        toggle("one-fs", "one_fs", lambda: None)
        toggle("apparent", "apparent", lambda: None)

    # ---- scanning ---------------------------------------------------------

    def choose_folder(self):
        dialog = Gtk.FileDialog(title="Choose a folder to scan")
        if self.root is not None:
            dialog.set_initial_folder(Gio.File.new_for_path(self.root.path()))

        def done(dlg, result):
            try:
                f = dlg.select_folder_finish(result)
            except GLib.Error:
                return
            if f is not None and f.get_path():
                self.start_scan(f.get_path())
        dialog.select_folder(self, None, done)

    def start_scan(self, path, use_index=True):
        """Scan path. With a saved index covering it, the saved tree is shown
        straight away and a delta scan then picks up what changed."""
        if self.scanner is not None:
            self.scanner.cancel()
        path = os.path.abspath(os.path.expanduser(path))
        scanner = Scanner(path, one_filesystem=self.one_fs, apparent_size=self.apparent)
        self.scanner = scanner
        # Keep the current map on screen when rescanning the same folder.
        self._scan_in_place = (self.root is not None and self.root.name == path
                               and self.stack.get_visible_child_name() == "map")
        if not self._scan_in_place:
            self.scan_title.set_label(f"Scanning {path}")
            self.scan_stats.set_label("")
            self.scan_current.set_label("")
            self.spinner.start()
            self.stack.set_visible_child_name("scanning")
        self.header_spinner.set_visible(True)
        self.header_spinner.start()
        self._update_sensitivity()
        store = self.index_store
        one_fs, apparent = self.one_fs, self.apparent

        def worker():
            root, err, info, graft_parent, absorbed = None, None, None, None, []
            try:
                cached, seeds, tree = None, {}, None
                if use_index:
                    info = store.find(path, one_fs, apparent)
                    if info is not None:
                        scanner.phase = "Loading index"
                        try:
                            tree = store.load(info)
                        except (OSError, ValueError, EOFError):
                            store.delete(info)
                            info, tree = None, None
                    if tree is not None:
                        cached = subtree(tree, path)
                        if cached is not None and cached.flags & (Node.MOUNT | Node.ERROR):
                            cached = None   # never listed: nothing to show or reuse
                        if cached is not None and cached is not tree:
                            # Show only the requested folder: detach the
                            # subtree, remembering where to merge it back.
                            graft_parent = cached.parent
                            graft_parent.children.remove(cached)
                            cached.parent = None
                            cached.name = path
                        if cached is not None and cached.is_dir:
                            GLib.idle_add(self._show_cached, scanner, cached, info)
                        else:
                            cached = None
                    if cached is None:
                        # Smaller indexes for subfolders still speed things up.
                        for sub in store.inside(path, one_fs, apparent):
                            try:
                                seeds[sub.root] = store.load(sub)
                                absorbed.append(sub)
                            except (OSError, ValueError, EOFError):
                                store.delete(sub)
                scanner.phase = "Checking for changes" if (cached or seeds) else "Scanning"
                root = scanner.scan(cached=cached, seeds=seeds)
            except OSError as e:
                root, err = None, e
            GLib.idle_add(self._scan_finished, scanner, root, err)
            if root is None:
                return
            # Save after the UI has the result; save() doesn't modify the trees.
            scanner.phase = "Saving index"
            try:
                if graft_parent is not None:
                    store.save(tree, one_fs, apparent, graft=(graft_parent, root))
                else:
                    store.save(root, one_fs, apparent)
                for sub in absorbed:
                    store.delete(sub)
            except OSError as e:
                print(f"diskmonger: could not save index: {e}")
            GLib.idle_add(self._index_saved, scanner)

        threading.Thread(target=worker, daemon=True).start()
        GLib.timeout_add(150, self._scan_progress, scanner)

    def _scan_progress(self, scanner):
        if scanner is not self.scanner:
            return False
        elapsed = time.monotonic() - scanner.started
        if scanner.phase == "Loading index":
            stats = f"Loading saved index · {elapsed:.0f}s"
        else:
            stats = (f"{scanner.files:,} files · {scanner.dirs:,} folders · "
                     f"{human_size(scanner.bytes)} · {elapsed:.0f}s")
            if scanner.reused_dirs:
                stats += f" · {scanner.reused_dirs:,} folders unchanged"
        current = _progress_line(scanner)
        if self.stack.get_visible_child_name() == "map":
            self.status.set_label(f"{scanner.phase}…  {stats}  ·  {current}")
        else:
            self.scan_stats.set_label(stats)
            self.scan_current.set_label(current)
        return True

    def _show_cached(self, scanner, cached, info):
        """Display the saved index while the delta scan runs."""
        if scanner is not self.scanner or self._scan_in_place:
            return False
        self.spinner.stop()
        self.root = cached
        self.view.set_root(cached)
        self._reopen_archives()
        self._apply_free_space()
        self._rerun_search()
        self.stack.set_visible_child_name("map")
        self.view.grab_focus()
        self._scan_summary = f"Saved index from {_ago(info.saved)}"
        self._update_sensitivity()
        return False

    def _scan_finished(self, scanner, root, err):
        if scanner is not self.scanner:
            return False  # superseded or cancelled
        self.scanner = None
        self.spinner.stop()
        self.header_spinner.stop()
        self.header_spinner.set_visible(False)
        if err is not None or root is None:
            if self.root is None:
                self.show_welcome()
            else:
                self.stack.set_visible_child_name("map")
            if err is not None:
                self._alert("Could not scan folder", str(err))
            self._update_sensitivity()
            return False
        # Carry zoom and selection over to the fresh tree by path.
        on_map = self.stack.get_visible_child_name() == "map" and self.root is not None
        zoom_path = self.view.zoom.path() if on_map and self.view.zoom else None
        sel = self.view.selected
        sel_path = sel.path() if on_map and sel is not None and not sel.flags & Node.FREE else None

        in_search = self.view.search is not None and self.view.zoom is self.view.search
        self.root = root
        self.view.set_root(root)
        self._reopen_archives()
        self._apply_free_space()
        if in_search:
            zoom_path = None
        self._rerun_search()
        if zoom_path:
            self.view.zoom_to(self._node_for_path(zoom_path, dirs_only=True))
        if sel_path:
            node = self._node_for_path(sel_path)
            if node is not None and node.path() == sel_path:
                self.view.select(node)
        self.stack.set_visible_child_name("map")
        self.view.grab_focus()
        took = time.monotonic() - scanner.started
        verb = "Updated" if scanner.reused_dirs else "Scanned"
        msg = f"{verb} {root.count:,} files ({human_size(root.size)}) in {took:.1f}s"
        if scanner.reused_dirs:
            msg += (f" · {scanner.rescanned_dirs:,} changed folders re-read, "
                    f"{scanner.reused_dirs:,} unchanged")
        if scanner.errors:
            msg += f" · {scanner.errors:,} items could not be read"
        self._scan_summary = msg
        self._refresh_base_status()
        self._update_sensitivity()
        return False

    def _index_saved(self, scanner):
        return False

    def _node_for_path(self, path, dirs_only=False):
        """Deepest node of the current tree along path."""
        root = self.root
        if root is None or not path.startswith(root.name):
            return root
        node = root
        rel = os.path.relpath(path, root.name)
        for part in ([] if rel == "." else rel.split(os.sep)):
            nxt = next((c for c in node.children or ()
                        if c.name == part and (c.is_dir or not dirs_only)), None)
            if nxt is None:
                break
            node = nxt
        return node

    def cancel_scan(self):
        if self.scanner is not None:
            self.scanner.cancel()
            self.scanner = None
        self.spinner.stop()
        self.header_spinner.stop()
        self.header_spinner.set_visible(False)
        if self.root is not None:
            self.stack.set_visible_child_name("map")
            self._refresh_base_status()
        else:
            self.show_welcome()
        self._update_sensitivity()

    def rescan(self):
        if self.root is not None:
            self.start_scan(self.root.name)

    def full_rescan(self):
        if self.root is not None:
            self.start_scan(self.root.name, use_index=False)

    def forget_indexes(self):
        self.index_store.clear()
        self.status.set_label("Saved indexes deleted; the next scan will be a full one.")

    def show_welcome(self):
        self._populate_drives()
        self.stack.set_visible_child_name("welcome")
        self.title_label.set_label(APP_NAME)
        self._update_sensitivity()

    def _apply_free_space(self):
        """Show the free space of the drive holding the scanned folder as a box
        at the top level of the map (when enabled) and in the status bar."""
        self._drive_free = None
        if self.root is not None:
            try:
                mnt = mount_point(self.root.path())
                _, free = filesystem_usage(mnt)
                self._drive_free = (mnt, free)
            except OSError:
                pass
        if self.show_free and self._drive_free:
            mnt, free = self._drive_free
            self.view.free_bytes = free
            self.view.free_label = f"Free space on {mnt}"
        else:
            self.view.free_bytes = 0
        self.view.invalidate()
        self._refresh_base_status()

    def _refresh_base_status(self):
        msg = getattr(self, "_scan_summary", "")
        sr = self.view.search
        if sr is not None:
            msg = (f"{len(sr.children):,} matches for “{self._search_query}” · "
                   f"{human_size(sr.size)} in {sr.count:,} files")
        if getattr(self, "_drive_free", None):
            mnt, free = self._drive_free
            msg += f"  ·  {human_size(free)} free on {mnt}"
        self._base_status = msg
        if self.view.selected is None and self.view.hovered is None:
            self.status.set_label(msg)

    def _on_drive_activated(self, lb, row):
        self.start_scan(row.mount)

    # ---- view callbacks ---------------------------------------------------

    def _on_zoom_changed(self, view, node):
        self.title_label.set_label(node.path() if node else APP_NAME)
        self._update_sensitivity()

    def _on_selection_changed(self, view, node):
        self._update_status(node)
        self._update_sensitivity()

    def _update_status(self, node):
        if node is None:
            node = self.view.selected
        if node is None:
            self.status.set_label(getattr(self, "_base_status", ""))
            return
        if node.flags & Node.FREE:
            self.status.set_label(f"{node.name} · {human_size(node.size)}")
            return
        text = f"{node.path()}  ·  {human_size(node.size)}"
        if node.is_dir:
            text += f"  ·  {node.count:,} files"
        if self.root is not None and self.root.size:
            text += f"  ·  {node.size / self.root.size:.1%} of total"
        self.status.set_label(text)

    def _update_sensitivity(self):
        has_map = self.root is not None and self.stack.get_visible_child_name() == "map"
        sel = self.view.selected
        real_sel = has_map and sel is not None and not (sel.flags & (Node.FREE | Node.SEARCH))
        zoomed = has_map and self.view.can_zoom_out()
        idle = self.scanner is None
        inner = real_sel and bool(sel.flags & Node.INNER)
        on_disk = real_sel and not inner
        is_arch = on_disk and bool(sel.flags & Node.ARCHIVE)
        can_delete = (sel is not None and not self._archive_busy
                      and self._archive_info(sel) is not None
                      and self._archive_info(sel).backend is not None) if inner else False
        for name, on in (("rescan", self.root is not None and idle),
                         ("full-rescan", self.root is not None and idle),
                         ("zoom-out", zoomed), ("zoom-root", zoomed),
                         ("item-open", on_disk), ("item-reveal", on_disk),
                         ("item-copy-path", real_sel),
                         ("item-trash", (on_disk and sel.parent is not None and idle)
                          or can_delete),
                         ("item-zoom", real_sel and sel.is_dir),
                         ("zoom-in", real_sel and sel.is_dir),
                         ("item-look-inside", on_disk and not sel.is_dir
                          and archive.is_archive_name(sel.name) and not self._archive_busy),
                         ("item-close-archive", is_arch),
                         ("item-delete", on_disk and sel.parent is not None and idle),
                         ("item-terminal", on_disk)):
            a = self.lookup_action(name)
            if a is not None:
                a.set_enabled(bool(on))

    def _on_context_menu(self, view, node, x, y):
        if node.flags & (Node.FREE | Node.SEARCH):
            return
        inner = bool(node.flags & Node.INNER)
        menu = Gio.Menu()
        s1 = Gio.Menu()
        if node.is_dir:
            s1.append("Zoom In", "win.item-zoom")
        if not node.is_dir and archive.is_archive_name(node.name) and not inner:
            s1.append("Look Inside", "win.item-look-inside")
        if node.flags & Node.ARCHIVE:
            s1.append("Close Archive", "win.item-close-archive")
        if not inner:
            s1.append("Open", "win.item-open")
            s1.append("Show in File Manager", "win.item-reveal")
            s1.append("Open Terminal Here", "win.item-terminal")
        menu.append_section(None, s1)
        s2 = Gio.Menu()
        s2.append("Copy Path", "win.item-copy-path")
        menu.append_section(None, s2)
        s3 = Gio.Menu()
        if inner:
            s3.append("Delete from Archive…", "win.item-trash")
        else:
            s3.append("Move to Trash…", "win.item-trash")
            s3.append("Delete Permanently…", "win.item-delete")
        menu.append_section(None, s3)
        pop = Gtk.PopoverMenu.new_from_model(menu)
        pop.set_parent(self.view)
        pop.set_has_arrow(False)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        pop.set_pointing_to(rect)
        pop.connect("closed", lambda p: GLib.idle_add(p.unparent))
        pop.popup()

    # ---- item actions -----------------------------------------------------

    def _zoom_selected(self):
        sel = self.view.selected
        if sel is not None and sel.is_dir:
            self.view.zoom_to(sel)
            self.view.select(None)

    def _open_node(self, node):
        if node is None or node.flags & Node.FREE:
            return
        launcher = Gtk.FileLauncher(file=Gio.File.new_for_path(node.path()))
        launcher.launch(self, None, self._finish_launch, launcher.launch_finish)

    def _reveal_node(self, node):
        if node is None:
            return
        launcher = Gtk.FileLauncher(file=Gio.File.new_for_path(node.path()))
        launcher.open_containing_folder(self, None, self._finish_launch,
                                        launcher.open_containing_folder_finish)

    def _finish_launch(self, launcher, result, finish):
        try:
            finish(result)
        except GLib.Error as e:
            if not e.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                self._alert("Could not open", e.message)

    def _terminal_here(self, node):
        if node is None:
            return
        path = node.path() if node.is_dir else os.path.dirname(node.path())
        for term in ("x-terminal-emulator", "cosmic-term", "gnome-terminal", "konsole",
                     "xfce4-terminal", "kitty", "alacritty", "xterm"):
            if GLib.find_program_in_path(term):
                subprocess.Popen([term], cwd=path, start_new_session=True)
                return
        self._alert("No terminal found", "Install a terminal emulator.")

    def _copy_path(self):
        sel = self.view.selected
        if sel is not None and not (sel.flags & Node.FREE):
            self.get_clipboard().set(sel.path())
            self.status.set_label(f"Copied: {sel.path()}")

    def _trash_selected(self, permanent=False):
        node = self.view.selected
        if node is None or node.parent is None or node.flags & (Node.FREE | Node.SEARCH):
            return
        if node.flags & Node.INNER:
            self._delete_from_archive(node)
            return
        if self._archive_busy and node.flags & Node.ARCHIVE:
            return
        path = node.path()
        kind = "folder" if node.is_dir else "file"
        extra = f" ({node.count:,} files)" if node.is_dir else ""
        detail = f"{path}\n{human_size(node.size)}{extra}"
        if permanent:
            message = f"Permanently delete this {kind}?"
            detail += "\n\nThis cannot be undone."
            buttons = ["Cancel", "Delete Permanently"]
            actions = [None, "delete"]
        else:
            message = f"Move this {kind} to the trash?"
            detail += ("\n\nThe trash keeps the files on the same drive, so no space "
                       "is freed until you empty it (Menu → Empty Trash). "
                       "Delete Permanently frees the space now and cannot be undone.")
            buttons = ["Cancel", "Move to Trash", "Delete Permanently"]
            actions = [None, "trash", "delete"]
        dlg = Gtk.AlertDialog(message=message, detail=detail, buttons=buttons,
                              cancel_button=0, default_button=0, modal=True)

        def chosen(d, result):
            try:
                action = actions[d.choose_finish(result)]
            except (GLib.Error, IndexError):
                return
            if action == "trash":
                try:
                    Gio.File.new_for_path(path).trash(None)
                except GLib.Error as e:
                    self._alert("Could not move to trash", e.message)
                    return
                self._removed(node, f"Moved to trash: {node.name} ({human_size(node.size)})"
                              " · still using space until the trash is emptied")
            elif action == "delete":
                self._delete_permanently(node, path)
        dlg.choose(self, None, chosen)

    def _delete_permanently(self, node, path):
        self._set_busy(True, f"Deleting {path}…")
        root = self.root

        def worker():
            try:
                trash.remove(path)
                err = None
            except Exception as e:  # noqa: BLE001 — report anything, never stay busy
                err = e
            GLib.idle_add(done, err)

        def done(err):
            self._set_busy(False)
            if err is not None:
                # Part of a folder may be gone: a rescan shows what is left.
                self._alert("Could not delete everything", str(err))
                self.rescan()
                return False
            if root is self.root:
                self._removed(node, f"Deleted: {node.name} ({human_size(node.size)} freed)")
            return False

        threading.Thread(target=worker, daemon=True).start()

    def _removed(self, node, msg):
        """Take a deleted/trashed node out of the map."""
        if node.parent is None:
            return
        zoom = self.view.zoom
        if zoom is not None and (zoom is node or node in set(zoom.ancestors())):
            self.view.zoom_to(self.view.parent_of(node))
        self._open_archives.pop(node.path(), None)
        node.detach()
        self._update_search_totals(node)
        self.view.select(None)
        self.view.invalidate()
        self._apply_free_space()
        self.status.set_label(msg)

    def empty_trash(self):
        """Show what each trash folder holds, then empty them all."""
        if self._archive_busy:
            return
        self._set_busy(True, "Measuring the trash…")

        def measure():
            sizes = [(d, mnt, trash.usage(d)) for d, mnt in trash.trash_dirs()]
            GLib.idle_add(ask, sizes)

        def ask(sizes):
            self._set_busy(False)
            self._refresh_base_status()
            sizes = [x for x in sizes if x[2] > 0]
            if not sizes:
                self._alert("The trash is empty")
                return False
            total = sum(x[2] for x in sizes)
            lines = [f"{human_size(n)}  in the trash of {mnt or 'your home drive'}"
                     for _, mnt, n in sizes]
            dlg = Gtk.AlertDialog(
                message=f"Permanently delete {human_size(total)} in the trash?",
                detail="\n".join(lines) + "\n\nThis cannot be undone.",
                buttons=["Cancel", "Empty Trash"], cancel_button=0, default_button=0,
                modal=True)
            dlg.choose(self, None, chosen, total)
            return False

        def chosen(d, result, total):
            try:
                if d.choose_finish(result) != 1:
                    return
            except GLib.Error:
                return
            self._set_busy(True, "Emptying the trash…")
            threading.Thread(target=empty, args=(total,), daemon=True).start()

        def empty(total):
            try:
                trash.empty_all()
                err = None
            except Exception as e:  # noqa: BLE001 — report anything, never stay busy
                err = e
            GLib.idle_add(emptied, err, total)

        def emptied(err, total):
            self._set_busy(False)
            if err is not None:
                self._alert("Could not empty the trash completely", str(err))
            self._apply_free_space()
            self.status.set_label(f"Trash emptied · {human_size(total)} freed")
            if self.root is not None and self.scanner is None:
                self.rescan()   # trash folders in the map are now empty
            return False

        threading.Thread(target=measure, daemon=True).start()

    # ---- search filter ----------------------------------------------------

    def _focus_search(self):
        self.search_entry.grab_focus()
        self.search_entry.select_region(0, -1)

    def _on_search_changed(self, entry):
        self._search_query = entry.get_text().strip()
        self._rerun_search()

    def _rerun_search(self):
        """Search the whole scanned tree in a worker thread; results replace
        the view with a virtual folder holding every topmost match."""
        self._search_gen += 1
        gen = self._search_gen
        query = self._search_query
        root = self.root
        if not query or root is None:
            if self.view.search is not None:
                self.view.set_search(None)
                self._refresh_base_status()
            return
        self.status.set_label(f"Searching for “{query}”…")

        def worker():
            matches = search(root, query, lambda: gen != self._search_gen)
            GLib.idle_add(done, matches)

        def done(matches):
            if gen != self._search_gen or matches is None or root is not self.root:
                return False
            self.view.set_search(search_root(query, matches))
            self._refresh_base_status()
            self._update_sensitivity()
            return False

        threading.Thread(target=worker, daemon=True).start()

    def _update_search_totals(self, removed=None):
        sr = self.view.search
        if sr is None:
            return
        if removed is not None:
            sr.children = [c for c in sr.children if c is not removed]
        sr.children.sort(key=lambda n: n.size, reverse=True)
        sr.size = sum(c.size for c in sr.children)
        sr.count = sum(c.count for c in sr.children)
        self.view.invalidate()
        self._refresh_base_status()

    # ---- archives ---------------------------------------------------------

    def _on_activate_file(self, view, node):
        if node.flags & Node.INNER:
            return
        if archive.is_archive_name(node.name):
            self.look_inside(node)
        else:
            self._open_node(node)

    def _archive_info(self, node):
        arch, _ = archive.archive_of(node)
        if arch is None:
            return None
        entry = self._open_archives.get(arch.path())
        return entry[1] if entry else None

    def _file_sig(self, path):
        st = os.stat(path)
        return st, (st.st_size, st.st_mtime_ns)

    def _set_busy(self, busy, msg=""):
        self._archive_busy = busy
        if busy:
            self.header_spinner.set_visible(True)
            self.header_spinner.start()
        elif self.scanner is None:
            self.header_spinner.stop()
            self.header_spinner.set_visible(False)
        if msg:
            self.status.set_label(msg)
        self._update_sensitivity()

    def look_inside(self, node):
        """List an archive or disk image and show its contents inside its box."""
        if node is None or node.is_dir or self._archive_busy:
            return
        path = node.path()
        self._set_busy(True, f"Reading {path}…")
        root = self.root

        def worker():
            try:
                _, sig = self._file_sig(path)
                entries, info = archive.list_archive(path)
                GLib.idle_add(done, entries, info, sig, None)
            except Exception as e:  # noqa: BLE001 — report anything, never stay busy
                GLib.idle_add(done, None, None, None, e)

        def done(entries, info, sig, err):
            self._set_busy(False)
            if err is not None:
                self._refresh_base_status()
                self._alert(f"Could not open {node.name}", str(err))
                return False
            if root is not self.root or node.is_dir:
                return False
            self._open_archives[path] = (entries, info, sig)
            archive.graft(node, entries)
            self.view.invalidate()
            self.view.zoom_to(node)
            self._announce_archive(node, info, entries)
            return False

        threading.Thread(target=worker, daemon=True).start()

    def _announce_archive(self, node, info, entries):
        files = sum(1 for e in entries if not e[1])
        msg = f"{node.name}: {info.kind} · {files:,} files"
        if info.backend is None:
            msg += f" · read-only: {info.note}"
        elif info.is_disk:
            msg += " · deleting asks for your password (libguestfs)"
        self.status.set_label(msg)

    def close_archive(self, node):
        if node is None or not node.flags & Node.ARCHIVE:
            return
        self._open_archives.pop(node.path(), None)
        z = self.view.zoom
        if z is node or (z is not None and node in set(z.ancestors())):
            self.view.zoom_to(self.view.parent_of(node))
        archive.ungraft(node)
        self.view.select(node)
        self.view.invalidate()

    def _reopen_archives(self):
        """After a rescan, open again the archives that were open, unless the
        file changed (then it is simply shown closed)."""
        for path, (entries, info, sig) in list(self._open_archives.items()):
            node = self._node_for_path(path)
            ok = node is not None and node.path() == path and not node.is_dir
            if ok:
                try:
                    ok = self._file_sig(path)[1] == sig
                except OSError:
                    ok = False
            if ok:
                archive.graft(node, entries)
            else:
                del self._open_archives[path]

    def _delete_from_archive(self, node):
        arch, rel = archive.archive_of(node)
        info = self._archive_info(node)
        if arch is None or info is None or self._archive_busy:
            return
        if info.backend is None:
            self._alert("This archive cannot be changed", info.note)
            return
        kind = "folder" if node.is_dir else "file"
        extra = f" ({node.count:,} files)" if node.is_dir else ""
        detail = (f"{rel}\nin {arch.path()}\n{human_size(node.size)}{extra}\n\n"
                  "This cannot be undone: there is no trash inside an archive.")
        if info.is_disk:
            detail += ("\n\nMake sure no virtual machine (or WSL) is using this disk. "
                       "You will be asked for your password. The image file does not "
                       "shrink by itself: the space is freed inside the disk.")
        dlg = Gtk.AlertDialog(
            message=f"Permanently delete this {kind} from the archive?", detail=detail,
            buttons=["Cancel", "Delete"], cancel_button=0, default_button=0, modal=True)

        def chosen(d, result):
            try:
                if d.choose_finish(result) != 1:
                    return
            except GLib.Error:
                return
            self._run_archive_delete(arch, info, rel, node)
        dlg.choose(self, None, chosen)

    def _run_archive_delete(self, arch, info, rel, node):
        path = arch.path()
        root = self.root
        zoom = self.view.zoom
        zoom_path = zoom.path() if zoom is not None and not zoom.flags & Node.SEARCH else None
        self._set_busy(True, f"Deleting {rel} from {arch.name}…")
        apparent = self.apparent

        def worker():
            try:
                archive.delete_entries(info, [rel])
                entries, new_info = archive.list_archive(path)
                st, sig = self._file_sig(path)
                size = st.st_size if apparent else st.st_blocks * 512
                GLib.idle_add(done, entries, new_info, sig, size, None)
            except Exception as e:  # noqa: BLE001 — report anything, never stay busy
                GLib.idle_add(done, None, None, None, None, e)

        def done(entries, new_info, sig, size, err):
            self._set_busy(False)
            if err is not None:
                self._refresh_base_status()
                self._alert("Could not delete from the archive", str(err))
                return False
            if root is not self.root or not arch.flags & Node.ARCHIVE:
                return False
            self._open_archives[path] = (entries, new_info, sig)
            archive.ungraft(arch)
            archive.graft(arch, entries)
            delta = size - arch.size
            arch.size = size
            for a in arch.ancestors():
                a.size += delta
                a.children.sort(key=lambda n: n.size, reverse=True)
            self._update_search_totals()
            self.view.select(None)
            if zoom_path is not None:
                self.view.zoom_to(self._node_for_path(zoom_path, dirs_only=True))
            self.view.invalidate()
            self._apply_free_space()
            msg = f"Deleted {rel} from {arch.name}"
            if delta < 0:
                msg += f" · archive is {human_size(-delta)} smaller"
            elif info.is_disk:
                msg += " · space freed inside the disk image (the file keeps its size)"
            self.status.set_label(msg)
            return False

        threading.Thread(target=worker, daemon=True).start()

    def _alert(self, msg, detail=""):
        Gtk.AlertDialog(message=msg, detail=detail, modal=True).show(self)

    def show_about(self):
        Gtk.AboutDialog(
            transient_for=self, modal=True, program_name=APP_NAME, version="0.1.0",
            comments="Treemap disk space visualizer for Linux.\n"
                     "Inspired by the classic SpaceMonger.",
            license_type=Gtk.License.MIT_X11, logo_icon_name="drive-harddisk",
        ).present()


def _progress_line(scanner):
    """What the scan is doing right now: the folder being read, and how long
    it has been waiting on it when that is slow (network drives)."""
    if scanner.phase not in ("Scanning", "Checking for changes"):
        return scanner.current
    line = f"Reading {scanner.current}"
    waited = time.monotonic() - scanner.current_since
    if waited >= 1:
        line = f"Waiting {waited:.0f}s for {scanner.current}"
    if scanner.remote and scanner.reading:
        at_once = min(scanner.reading, REMOTE_WORKERS)
        line += f"  ·  network drive: reading {at_once} folders at a time"
        if scanner.reading > at_once:
            line += f", {scanner.reading - at_once:,} queued"
    return line


def _ago(ts):
    secs = max(0, time.time() - ts)
    if secs < 90:
        return "just now"
    for unit, n in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if secs >= n:
            v = int(secs // n)
            return f"{v} {unit}{'s' if v != 1 else ''} ago"
    return "just now"


class App(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID,
                         flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE
                         | Gio.ApplicationFlags.NON_UNIQUE)

    def do_command_line(self, cmdline):
        win = MainWindow(self, start_path_from_args(cmdline.get_arguments()[1:]))
        win.present()
        return 0


def start_path_from_args(args):
    """diskmonger [FOLDER]            scan FOLDER
    diskmonger --parent ITEM...      scan the folder containing ITEM (for file
                                     manager actions on a selected item, so
                                     "analyze the folder I'm in" works)"""
    parent = False
    paths = []
    for a in args:
        if a == "--parent":
            parent = True
        elif a.startswith("file://"):
            paths.append(Gio.File.new_for_uri(a).get_path())
        else:
            paths.append(a)
    if not paths:
        return None
    path = os.path.abspath(os.path.expanduser(paths[0]))
    if parent or not os.path.isdir(path):
        path = os.path.dirname(path.rstrip("/")) or "/"
    return path


def main():
    return App().run(sys.argv)
