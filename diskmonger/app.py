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

from .index import IndexStore, subtree  # noqa: E402
from .scanner import (Node, Scanner, filesystem_usage, human_size, list_drives,  # noqa: E402
                      mount_point)  # noqa: E402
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
        self.view.connect("activate-file", lambda v, n: self._open_node(n))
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
        add("zoom-root", lambda: self.view.zoom_to(self.root), ["Home"])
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
        if self.stack.get_visible_child_name() == "map":
            self.status.set_label(f"{scanner.phase}…  {stats}")
        else:
            self.scan_stats.set_label(stats)
            self.scan_current.set_label(scanner.current)
        return True

    def _show_cached(self, scanner, cached, info):
        """Display the saved index while the delta scan runs."""
        if scanner is not self.scanner or self._scan_in_place:
            return False
        self.spinner.stop()
        self.root = cached
        self.view.set_root(cached)
        self._apply_free_space()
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

        self.root = root
        self.view.set_root(root)
        self._apply_free_space()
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
        real_sel = has_map and sel is not None and not (sel.flags & Node.FREE)
        zoomed = has_map and self.view.zoom is not None and self.view.zoom.parent is not None
        idle = self.scanner is None
        for name, on in (("rescan", self.root is not None and idle),
                         ("full-rescan", self.root is not None and idle),
                         ("zoom-out", zoomed), ("zoom-root", zoomed),
                         ("item-open", real_sel), ("item-reveal", real_sel),
                         ("item-copy-path", real_sel),
                         ("item-trash", real_sel and sel.parent is not None and idle),
                         ("item-zoom", real_sel and sel.is_dir),
                         ("zoom-in", real_sel and sel.is_dir),
                         ("item-terminal", real_sel)):
            a = self.lookup_action(name)
            if a is not None:
                a.set_enabled(bool(on))

    def _on_context_menu(self, view, node, x, y):
        if node.flags & Node.FREE:
            return
        menu = Gio.Menu()
        s1 = Gio.Menu()
        if node.is_dir:
            s1.append("Zoom In", "win.item-zoom")
        s1.append("Open", "win.item-open")
        s1.append("Show in File Manager", "win.item-reveal")
        s1.append("Open Terminal Here", "win.item-terminal")
        menu.append_section(None, s1)
        s2 = Gio.Menu()
        s2.append("Copy Path", "win.item-copy-path")
        menu.append_section(None, s2)
        s3 = Gio.Menu()
        s3.append("Move to Trash…", "win.item-trash")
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

    def _trash_selected(self):
        node = self.view.selected
        if node is None or node.parent is None or node.flags & Node.FREE:
            return
        kind = "folder" if node.is_dir else "file"
        extra = f" ({node.count:,} files)" if node.is_dir else ""
        dlg = Gtk.AlertDialog(
            message=f"Move this {kind} to the trash?",
            detail=f"{node.path()}\n{human_size(node.size)}{extra}",
            buttons=["Cancel", "Move to Trash"], cancel_button=0, default_button=0,
            modal=True)

        def done(d, result):
            try:
                choice = d.choose_finish(result)
            except GLib.Error:
                return
            if choice != 1:
                return
            try:
                Gio.File.new_for_path(node.path()).trash(None)
            except GLib.Error as e:
                self._alert("Could not move to trash", e.message)
                return
            zoom = self.view.zoom
            if zoom is not None and (zoom is node or node in set(zoom.ancestors())):
                self.view.zoom_to(node.parent)
            node.detach()
            self.view.select(None)
            self.view.invalidate()
            self._apply_free_space()
            self.status.set_label(f"Moved to trash: {node.name} ({human_size(node.size)})")
        dlg.choose(self, None, done)

    def _alert(self, msg, detail=""):
        Gtk.AlertDialog(message=msg, detail=detail, modal=True).show(self)

    def show_about(self):
        Gtk.AboutDialog(
            transient_for=self, modal=True, program_name=APP_NAME, version="0.1.0",
            comments="Treemap disk space visualizer for Linux.\n"
                     "Inspired by the classic SpaceMonger.",
            license_type=Gtk.License.MIT_X11, logo_icon_name="drive-harddisk",
        ).present()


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
