"""The treemap drawing widget."""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GObject, Graphene, Gsk, Gtk, Pango  # noqa: E402

from .scanner import Node, human_size  # noqa: E402
from .treemap import LayoutParams, layout  # noqa: E402

# Classic depth-cycling palette: folders get the saturated tone, files a
# lighter tint of their parent folder's colour.
PALETTE = [
    (0.47, 0.62, 0.93),  # blue
    (0.42, 0.82, 0.84),  # cyan
    (0.52, 0.84, 0.50),  # green
    (0.93, 0.89, 0.45),  # yellow
    (0.96, 0.70, 0.42),  # orange
    (0.93, 0.52, 0.52),  # red
    (0.82, 0.56, 0.92),  # violet
    (0.72, 0.72, 0.72),  # grey
]
FREE_COLOR = (0.86, 0.86, 0.86)
SELECT_COLOR = (0.10, 0.10, 0.80)


def _tint(c, amount):
    return tuple(v + (1 - v) * amount for v in c)


def _shade(c, amount):
    return tuple(v * (1 - amount) for v in c)


def _rect(x, y, w, h):
    return Graphene.Rect().init(x, y, w, h)


def _point(x, y):
    return Graphene.Point().init(x, y)


class TreemapView(Gtk.Widget):
    __gsignals__ = {
        # Emitted with the node under the pointer (or None).
        "hover-changed": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
        "selection-changed": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
        "zoom-changed": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
        # Right click: node, x, y
        "context-menu": (GObject.SignalFlags.RUN_FIRST, None, (object, float, float)),
        "activate-file": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
    }

    def __init__(self):
        super().__init__()
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_focusable(True)
        self._colors = {}
        self._line_h = 12

        self.root = None          # scan root
        self.zoom = None          # node currently filling the view
        self.selected = None
        self.hovered = None
        self.free_bytes = 0       # shown at the scan root when > 0
        self.free_label = "Free space"
        self.search = None        # virtual Node.SEARCH root while filtering
        self.params = LayoutParams()
        self._layout = None
        self._layout_key = None
        self._font = Pango.FontDescription.from_string("Sans 8")
        self._font_bold = Pango.FontDescription.from_string("Sans Bold 8")

        click = Gtk.GestureClick(button=0)
        click.connect("pressed", self._on_pressed)
        self.add_controller(click)

        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        motion.connect("leave", self._on_leave)
        self.add_controller(motion)

        self.set_has_tooltip(True)
        self.connect("query-tooltip", self._on_query_tooltip)

    # ---- public API -------------------------------------------------------

    def set_root(self, root):
        self.root = root
        self.search = None
        self.zoom = root
        self.selected = None
        self.hovered = None
        self.invalidate()
        self.emit("zoom-changed", self.zoom)
        self.emit("selection-changed", None)

    def zoom_to(self, node):
        if node is None or not node.is_dir:
            return
        self.zoom = node
        self.invalidate()
        self.emit("zoom-changed", node)

    def parent_of(self, node):
        """Parent as seen in the view: search results sit in the search root."""
        s = self.search
        if s is not None and node is not s and any(c is node for c in s.children):
            return s
        return node.parent

    def can_zoom_out(self):
        return self.zoom is not None and self.zoom is not self.top()

    def top(self):
        return self.search if self.search is not None else self.root

    def zoom_out(self):
        if self.can_zoom_out():
            prev = self.zoom
            parent = self.parent_of(prev)
            if parent is None:
                return
            self.zoom_to(parent)
            self.select(prev)

    def zoom_home(self):
        self.zoom_to(self.top())

    def set_search(self, search_root):
        """Show search_root (or, with None, go back to the scanned tree)."""
        prev = self.search
        self.search = search_root
        if search_root is not None:
            self.zoom_to(search_root)
        elif prev is not None:
            # Stay in a folder opened from the results; leave the results view.
            self.zoom_to(self.root if self.zoom is prev else self.zoom)

    def select(self, node):
        if node is not self.selected:
            self.selected = node
            self.queue_draw()
            self.emit("selection-changed", node)

    def invalidate(self):
        self._layout = None
        self.queue_draw()

    def do_size_allocate(self, width, height, baseline):
        self.queue_draw()

    def set_detail(self, min_box):
        self.params.min_box = max(2, min(40, min_box))
        self.invalidate()

    # ---- layout -----------------------------------------------------------

    def _get_layout(self, width, height):
        if self.zoom is None:
            return None
        free = self.free_bytes if self.zoom is self.root else 0
        key = (id(self.zoom), width, height, free, self.free_label, self.params.min_box)
        if self._layout is None or key != self._layout_key:
            self._layout = layout(self.zoom, width, height, self.params, free,
                                  self.free_label)
            self._layout_key = key
        return self._layout

    def node_at(self, x, y):
        top = self._layout
        if top is None:
            return None
        box = top.hit(x, y)
        return box.node if box is not None else None

    def _find_box(self, node):
        """Locate the box drawn for node (if visible)."""
        top = self._layout
        if top is None or node is None:
            return None
        chain = [node]
        n = node
        while n is not top.node and n is not None:
            n = self.parent_of(n) if top.node is self.search else n.parent
            chain.append(n)
        if n is None:
            return None
        chain.reverse()
        box = top
        for want in chain[1:]:
            if not box.children:
                return None
            for c in box.children:
                if c.node is want:
                    box = c
                    break
            else:
                return None
        return box

    # ---- drawing ----------------------------------------------------------

    def do_snapshot(self, snap):
        width, height = self.get_width(), self.get_height()
        snap.append_color(self._rgba((0.5, 0.5, 0.5)), _rect(0, 0, width, height))
        top = self._get_layout(width, height)
        if top is None:
            return
        pl = self.create_pango_layout(None)
        pl.set_ellipsize(Pango.EllipsizeMode.END)
        pl.set_font_description(self._font)
        pl.set_text("Ag", -1)
        lh = pl.get_pixel_size()[1]
        self._line_h = lh
        if self.params.header_h != lh + 3:
            # Font metrics decide the title strip height; relayout once.
            self.params.header_h = lh + 3
            self._layout = None
            top = self._get_layout(width, height)
        self._draw_box(snap, pl, top)

        for node, color, lw in ((self.hovered, (1, 1, 1), 1.0),
                                (self.selected, SELECT_COLOR, 3.0)):
            box = self._find_box(node)
            if box is not None and box is not top:
                outline = Gsk.RoundedRect()
                outline.init_from_rect(_rect(box.x, box.y, box.w, box.h), 0)
                c = self._rgba(color)
                snap.append_border(outline, [lw] * 4, [c] * 4)

    def _rgba(self, c):
        rgba = self._colors.get(c)
        if rgba is None:
            rgba = Gdk.RGBA()
            rgba.red, rgba.green, rgba.blue = c
            rgba.alpha = 1.0
            self._colors[c] = rgba
        return rgba

    def _draw_box(self, snap, pl, box):
        node = box.node
        x, y, w, h = box.x, box.y, box.w, box.h
        if node is None:
            # Filler for items too small to show individually.
            base = _shade(PALETTE[(box.depth - 1) % len(PALETTE)], 0.25)
            snap.append_color(self._rgba(base), _rect(x, y, w, h))
            if w > 40 and h > self._line_h + 2:
                self._text(snap, pl, f"{box.hidden} small items", x, y, w, h, center=True,
                           color=(1, 1, 1))
            return

        if node.flags & Node.FREE:
            base = FREE_COLOR
        elif node.is_dir:
            base = PALETTE[box.depth % len(PALETTE)]
        else:
            base = _tint(PALETTE[(box.depth - 1) % len(PALETTE)], 0.45)

        snap.append_color(self._rgba(base), _rect(x, y, w, h))

        # Bevel: light top/left, dark bottom/right.
        if w >= 3 and h >= 3:
            light = self._rgba(_tint(base, 0.6))
            dark = self._rgba(_shade(base, 0.45))
            snap.append_color(light, _rect(x, y, w, 1))
            snap.append_color(light, _rect(x, y, 1, h))
            snap.append_color(dark, _rect(x, y + h - 1, w, 1))
            snap.append_color(dark, _rect(x + w - 1, y, 1, h))

        lh = self._line_h
        if node.is_dir:
            if box.header:
                label = f"{node.name}  {human_size(node.size)}"
                if node.flags & Node.ARCHIVE:
                    label = f"[{node.name}]  {human_size(node.size)}"
                elif node.flags & Node.SEARCH:
                    label = f"{node.name}  —  {len(node.children)} matches, {human_size(node.size)}"
                self._text(snap, pl, label, x + 3, y + 1,
                           w - 6, box.header, bold=True)
            elif w > 30 and h > lh + 2 and not box.children:
                self._text(snap, pl, node.name, x, y, w, h, center=True, bold=True)
            if box.children:
                for c in box.children:
                    self._draw_box(snap, pl, c)
        else:
            if w > 24 and h > lh + 2:
                if h > lh * 2 + 4:
                    self._text(snap, pl, node.name, x, y + h / 2 - lh, w, lh, center=True)
                    self._text(snap, pl, human_size(node.size), x, y + h / 2, w, lh,
                               center=True)
                else:
                    self._text(snap, pl, node.name, x, y, w, h, center=True)

    def _text(self, snap, pl, text, x, y, w, h, center=False, bold=False, color=(0, 0, 0)):
        if w < 8:
            return
        pl.set_font_description(self._font_bold if bold else self._font)
        pl.set_width(int(max(1, w - 4) * Pango.SCALE))
        pl.set_alignment(Pango.Alignment.CENTER if center else Pango.Alignment.LEFT)
        pl.set_text(text, -1)
        th = pl.get_pixel_size()[1]
        ty = y + (h - th) / 2
        snap.push_clip(_rect(x, y, w, h))
        snap.save()
        snap.translate(_point(x + 2, ty))
        snap.append_layout(pl, self._rgba(color))
        snap.restore()
        snap.pop()

    # ---- input ------------------------------------------------------------

    def _on_pressed(self, gesture, n_press, x, y):
        self.grab_focus()
        node = self.node_at(x, y)
        button = gesture.get_current_button()
        if button == Gdk.BUTTON_SECONDARY:
            if node is not None:
                self.select(node)
                self.emit("context-menu", node, x, y)
            return
        if button == 8:  # mouse "back" button
            self.zoom_out()
            return
        if button != Gdk.BUTTON_PRIMARY:
            return
        if n_press == 2 and node is not None:
            if node.is_dir and node is not self.zoom:
                self.zoom_to(node)
                self.select(None)
            elif not node.is_dir and not (node.flags & Node.FREE):
                self.emit("activate-file", node)
        else:
            self.select(node)

    def _on_motion(self, ctl, x, y):
        node = self.node_at(x, y)
        if node is not self.hovered:
            self.hovered = node
            self.queue_draw()
            self.emit("hover-changed", node)

    def _on_leave(self, ctl):
        if self.hovered is not None:
            self.hovered = None
            self.queue_draw()
            self.emit("hover-changed", None)

    def _on_query_tooltip(self, widget, x, y, keyboard, tooltip):
        top = self._layout
        if top is None:
            return False
        box = top.hit(x, y)
        if box is None:
            return False
        node = box.node
        if node is None:
            tooltip.set_text(f"{box.hidden} items too small to display")
        elif node.flags & Node.FREE:
            tooltip.set_text(f"{node.name}: {human_size(node.size)}")
        else:
            lines = [node.path(), human_size(node.size)]
            if node.is_dir:
                lines.append(f"{node.count:,} files")
                if self.zoom is not None and self.zoom.size:
                    lines[-1] += f"  ·  {node.size / self.zoom.size:.1%} of view"
            if node.flags & Node.ERROR:
                lines.append("(could not be read)")
            if node.flags & Node.MOUNT:
                lines.append("(other filesystem — not scanned)")
            if node.flags & Node.ARCHIVE:
                lines.append("(archive opened — contents shown in proportion to "
                             "their size inside it)")
            elif node.flags & Node.INNER:
                lines.append("(inside an archive)")
            tooltip.set_text("\n".join(lines))
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = box.x, box.y, box.w, box.h
        tooltip.set_tip_area(rect)
        return True
