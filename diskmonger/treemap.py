"""Squarified treemap layout with SpaceMonger-style nested folder frames."""

from .scanner import Node


def _worst(total, amax, amin, side2):
    t2 = total * total
    return max(side2 * amax / t2, t2 / (side2 * amin))


def squarify(areas, x, y, w, h):
    """Lay out `areas` (positive, sorted descending, summing to w*h) inside the
    rectangle. Returns a list of (x, y, w, h) in the same order."""
    rects = []
    n = len(areas)
    i = 0
    while i < n:
        if w <= 0 or h <= 0:
            rects.extend((x, y, 0.0, 0.0) for _ in range(n - i))
            break
        side = min(w, h)
        side2 = side * side
        row_sum = areas[i]
        worst = _worst(row_sum, areas[i], areas[i], side2)
        j = i + 1
        while j < n:
            new_sum = row_sum + areas[j]
            new_worst = _worst(new_sum, areas[i], areas[j], side2)
            if new_worst > worst:
                break
            row_sum = new_sum
            worst = new_worst
            j += 1
        if w >= h:
            thick = row_sum / h
            cy = y
            for a in areas[i:j]:
                hh = a / thick
                rects.append((x, cy, thick, hh))
                cy += hh
            x += thick
            w -= thick
        else:
            thick = row_sum / w
            cx = x
            for a in areas[i:j]:
                ww = a / thick
                rects.append((cx, y, ww, thick))
                cx += ww
            y += thick
            h -= thick
        i = j
    return rects


class Box:
    """A laid-out rectangle. node is None for the 'many small items' filler."""
    __slots__ = ("node", "x", "y", "w", "h", "depth", "children", "header", "hidden")

    def __init__(self, node, x, y, w, h, depth):
        self.node = node
        self.x, self.y, self.w, self.h = x, y, w, h
        self.depth = depth
        self.children = None
        self.header = 0
        self.hidden = 0   # number of items too small to draw (filler boxes)

    def contains(self, px, py):
        return self.x <= px < self.x + self.w and self.y <= py < self.y + self.h

    def hit(self, px, py):
        """Deepest box containing the point."""
        if not self.contains(px, py):
            return None
        box = self
        while box.children:
            for c in box.children:
                if c.contains(px, py):
                    box = c
                    break
            else:
                break
        return box


class LayoutParams:
    def __init__(self, header_h=16, min_box=6, pad=2):
        self.header_h = header_h   # height of a folder title strip
        self.min_box = min_box     # smallest box (px) drawn at all
        self.pad = pad             # frame thickness around folder contents


def layout(root, width, height, params, free_bytes=0, free_label="Free space"):
    """Compute the box tree for `root` filling (0, 0, width, height)."""
    top = Box(root, 0, 0, width, height, 0)
    extra = None
    if free_bytes > 0:
        free = Node(free_label, None, False, free_bytes)
        free.flags |= Node.FREE
        extra = free
    _layout_dir(top, params, extra)
    return top


def _layout_dir(box, p, extra=None):
    node = box.node
    if not node.is_dir:
        return
    w, h = box.w, box.h
    if w < p.min_box * 2 or h < p.min_box * 2:
        return
    header = p.header_h if (w >= 40 and h >= p.header_h * 2 + p.pad) else 0
    box.header = header
    ix = box.x + p.pad
    iy = box.y + (header if header else p.pad)
    iw = w - 2 * p.pad
    ih = h - (header if header else p.pad) - p.pad
    if iw < p.min_box or ih < p.min_box:
        return

    items = [c for c in node.children if c.size > 0]
    if extra is not None:
        items.append(extra)
        items.sort(key=lambda n: n.size, reverse=True)
    total = sum(c.size for c in items)
    if total <= 0:
        return

    scale = (iw * ih) / total
    min_area = p.min_box * p.min_box
    shown = []
    for c in items:
        if c.size * scale < min_area:
            break
        shown.append(c)
    rest = items[len(shown):]
    areas = [c.size * scale for c in shown]
    rest_area = sum(c.size for c in rest) * scale
    if rest_area > 0:
        # Keep the filler in descending order so squarify stays well-behaved.
        pos = 0
        while pos < len(areas) and areas[pos] >= rest_area:
            pos += 1
        areas.insert(pos, rest_area)
        shown.insert(pos, None)

    rects = squarify(areas, ix, iy, iw, ih)
    children = []
    depth = box.depth + 1
    for c, (rx, ry, rw, rh) in zip(shown, rects):
        # Snap to whole pixels so neighbouring boxes share crisp edges.
        x0, y0 = round(rx), round(ry)
        x1, y1 = round(rx + rw), round(ry + rh)
        if x1 - x0 < 1 or y1 - y0 < 1:
            continue
        b = Box(c, x0, y0, x1 - x0, y1 - y0, depth)
        if c is None:
            b.hidden = len(rest)
        else:
            _layout_dir(b, p)
        children.append(b)
    box.children = children
