"""Operator measurements on a sheet: lines, polylines with arcs, and areas with cut-outs.

The live app sends the points the operator clicked. Everything is measured here, in
Python, from those points and the sheet's scale. The page only shows a preview.

A shape is a list of points ``{"x": .., "y": ..}`` in sheet points (rotation applied).
A point may carry ``"via": {"x": .., "y": ..}``: the segment that arrives at that point
is then a circular arc from the previous point through ``via``. A three-point arc is
how a curved edge is measured, as in most takeoff tools.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

ARC_STEP_RAD = math.radians(0.25)   # how finely an arc is split when its area is taken


def _xy(p) -> tuple[float, float]:
    return (float(p["x"]), float(p["y"])) if isinstance(p, dict) else (float(p[0]), float(p[1]))


def arc_through(a, m, b):
    """The circle through a, m, b: (cx, cy, r, start angle, sweep) going a -> m -> b.
    None when the three points are (nearly) in a line, so the segment is straight."""
    (ax, ay), (mx, my), (bx, by) = a, m, b
    d = 2 * (ax * (my - by) + mx * (by - ay) + bx * (ay - my))
    chord = math.hypot(bx - ax, by - ay)
    if abs(d) < 1e-9 * max(chord, 1.0) ** 2:
        return None
    a2, m2, b2 = ax * ax + ay * ay, mx * mx + my * my, bx * bx + by * by
    cx = (a2 * (my - by) + m2 * (by - ay) + b2 * (ay - my)) / d
    cy = (a2 * (bx - mx) + m2 * (ax - bx) + b2 * (mx - ax)) / d
    r = math.hypot(ax - cx, ay - cy)
    t0, tm, t1 = (math.atan2(p[1] - cy, p[0] - cx) for p in (a, m, b))

    def ccw(t):           # angle from t0 going anticlockwise (in sheet coords), 0..2pi
        return (t - t0) % (2 * math.pi)
    sweep = ccw(t1)
    if ccw(tm) > sweep:   # m is not on the anticlockwise way from a to b: go the other way
        sweep -= 2 * math.pi
    if r * abs(sweep) < chord * 0.999:   # numerical trouble: treat as straight
        return None
    return cx, cy, r, t0, sweep


def _segments(points: list, closed: bool):
    pts = [_xy(p) for p in points]
    vias = [(_xy(p["via"]) if isinstance(p, dict) and p.get("via") else None) for p in points]
    n = len(pts)
    pairs = [(i - 1, i) for i in range(1, n)]
    if closed and n > 2:
        pairs.append((n - 1, 0))
    for i, j in pairs:
        via = vias[j]
        arc = arc_through(pts[i], via, pts[j]) if via else None
        yield pts[i], pts[j], arc


def length(points: list, closed: bool = False) -> float:
    """Length along the shape, in the same units as the points (arcs exactly: r x sweep)."""
    total = 0.0
    for a, b, arc in _segments(points, closed):
        total += arc[2] * abs(arc[4]) if arc else math.hypot(b[0] - a[0], b[1] - a[1])
    return total


def densify(points: list, closed: bool) -> list[tuple[float, float]]:
    """The outline as straight pieces, with each arc split every 0.25 degrees."""
    out: list[tuple[float, float]] = []
    segs = list(_segments(points, closed))
    if not segs:
        return [_xy(p) for p in points]
    for a, b, arc in segs:
        if not out:
            out.append(a)
        if arc:
            cx, cy, r, t0, sw = arc
            n = max(2, math.ceil(abs(sw) / ARC_STEP_RAD))
            out += [(cx + r * math.cos(t0 + sw * k / n), cy + r * math.sin(t0 + sw * k / n)) for k in range(1, n)]
        out.append(b)
    if closed and len(out) > 1 and out[0] == out[-1]:
        out.pop()
    return out


def _shoelace(pts) -> float:
    return 0.5 * sum(x0 * y1 - x1 * y0 for (x0, y0), (x1, y1) in zip(pts, pts[1:] + pts[:1]))


def area(outer: list, holes: list[list] = ()) -> float:
    """Area inside the outline less the cut-outs, in the points' units squared."""
    return abs(_shoelace(densify(outer, True))) - sum(abs(_shoelace(densify(h, True))) for h in holes)


@dataclass
class Measurement:
    kind: str                      # line, polyline, area
    sheet: str
    revision: str | None
    points: list                   # sheet points
    holes: list = field(default_factory=list)
    mm_per_pt: float | None = None
    scale_status: str = "Unresolved"
    scale_note: str = ""
    length_m: float | None = None
    perimeter_m: float | None = None
    area_m2: float | None = None
    arcs: int = 0

    def describe(self) -> str:
        n = len(self.points)
        arcs = f", {self.arcs} arc{'s' if self.arcs != 1 else ''}" if self.arcs else ""
        if self.kind == "area":
            cut = f" less {len(self.holes)} cut-out{'s' if len(self.holes) != 1 else ''}" if self.holes else ""
            return (f"area {self.area_m2:.3f} m2 ({n} points{arcs}{cut}; perimeter {self.perimeter_m:.3f} m) on "
                    f"{self.sheet} rev {self.revision or '?'}, scale {self.scale_status}")
        return (f"{self.kind} {self.length_m:.3f} m ({n} points{arcs}) on {self.sheet} rev {self.revision or '?'}, "
                f"scale {self.scale_status}")


def measure(kind: str, sheet: str, revision, points: list, holes: list, mm_per_pt: float | None,
            scale_status: str, scale_note: str = "") -> Measurement:
    if kind not in ("line", "polyline", "area"):
        raise ValueError(f"unknown measurement kind {kind!r}")
    need = 3 if kind == "area" else 2
    if len(points) < need:
        raise ValueError(f"a {kind} needs at least {need} points")
    if kind == "line":
        points = [{"x": _xy(p)[0], "y": _xy(p)[1]} for p in points[:2]]
    m = Measurement(kind, sheet, revision, points, holes if kind == "area" else [], mm_per_pt, scale_status, scale_note,
                    arcs=sum(1 for s in [points, *holes] for p in s if isinstance(p, dict) and p.get("via")))
    if mm_per_pt is None:
        return m
    k = mm_per_pt / 1000
    if kind == "area":
        m.area_m2 = area(points, holes) * k * k
        m.perimeter_m = (length(points, True) + sum(length(h, True) for h in holes)) * k
    else:
        m.length_m = length(points) * k
    return m


def _bezier(pts, n: int):
    (x0, y0), (x1, y1), (x2, y2), (x3, y3) = pts
    return [((1 - t) ** 3 * x0 + 3 * (1 - t) ** 2 * t * x1 + 3 * (1 - t) * t * t * x2 + t ** 3 * x3,
             (1 - t) ** 3 * y0 + 3 * (1 - t) ** 2 * t * y1 + 3 * (1 - t) * t * t * y2 + t ** 3 * y3)
            for t in (k / n for k in range(n + 1))]


class Snapper:
    """Nearest drawing corner, or else the nearest point on a drawn edge, for snapping clicks."""

    def __init__(self, paths, cell: float = 8.0, text_boxes=(), min_size: float = 1.5):
        """text_boxes: where the drawing's stroke-text words are. Their letters are left out,
        so a click beside a wall tag snaps to the wall, not to the letters. Shapes smaller than
        min_size (points) are left out too: they are hatch patterns, not edges to measure to."""
        self.cell = cell
        self.corners: dict[tuple[int, int], list[tuple[float, float]]] = {}
        self.edges: dict[tuple[int, int], list[tuple[float, float, float, float]]] = {}
        self.middles: dict[tuple[int, int], list[tuple[float, float]]] = {}
        words: dict[tuple[int, int], list] = {}
        for b in text_boxes:
            self._add(words, ((b[0] + b[2]) / 2, (b[1] + b[3]) / 2), b)
        reach = max([max(b[2] - b[0], b[3] - b[1]) for b in text_boxes] or [0])

        def is_text(p):
            if not words or getattr(p, "kind", "s") != "s" or any(it.op != "l" for it in p.items):
                return False
            x0, y0, x1, y1 = p.bbox
            return any(b[0] - .3 <= x0 and x1 <= b[2] + .3 and b[1] - .3 <= y0 and y1 <= b[3] + .3
                       for b in self._near(words, (x0 + x1) / 2, (y0 + y1) / 2, reach))
        for p in paths:
            if is_text(p):
                continue
            b = getattr(p, "bbox", None)
            if b and max(b[2] - b[0], b[3] - b[1]) < min_size:   # hatch dots, e.g. the concrete stipple
                continue
            for it in p.items:
                pts = list(it.points)
                if it.op == "c":              # bezier: corners at its two ends, edges along the curve itself
                    ends = [pts[0], pts[-1]]
                    for q in ends:
                        self._add(self.corners, q, q)
                    curve = _bezier(pts, 24)
                    for a, b in zip(curve, curve[1:]):
                        if a != b:
                            self._add_edge(a, b)
                    continue
                ring = pts + pts[:1] if it.op in ("re", "qu") else pts
                for q in pts:
                    self._add(self.corners, q, q)
                for a, b in zip(ring, ring[1:]):
                    if a != b:
                        self._add_edge(a, b)
                        m = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
                        self._add(self.middles, m, m)

    def _key(self, x, y):
        return int(math.floor(x / self.cell)), int(math.floor(y / self.cell))

    def _add(self, grid, at, item):
        grid.setdefault(self._key(*at), []).append(item)

    def _add_edge(self, a, b):
        (x0, y0), (x1, y1) = a, b
        k0, k1 = self._key(min(x0, x1), min(y0, y1)), self._key(max(x0, x1), max(y0, y1))
        if (k1[0] - k0[0] + 1) * (k1[1] - k0[1] + 1) > 400:   # very long line: index along it only
            n = int(math.hypot(x1 - x0, y1 - y0) / self.cell) + 1
            keys = {self._key(x0 + (x1 - x0) * t / n, y0 + (y1 - y0) * t / n) for t in range(n + 1)}
        else:
            keys = {(i, j) for i in range(k0[0], k1[0] + 1) for j in range(k0[1], k1[1] + 1)}
        for key in keys:
            self.edges.setdefault(key, []).append((x0, y0, x1, y1))

    def _near(self, grid, x, y, r):
        (i0, j0), (i1, j1) = self._key(x - r, y - r), self._key(x + r, y + r)
        for i in range(i0, i1 + 1):
            for j in range(j0, j1 + 1):
                yield from grid.get((i, j), ())

    def snap(self, x: float, y: float, r: float):
        """(x, y, kind) within r of the click, or None. kind: the nearest 'corner' (end of a line)
        or 'middle' (of a line); failing those, the nearest point on a line ('edge')."""
        best = None
        for kind, grid in (("corner", self.corners), ("middle", self.middles)):
            for cx, cy in self._near(grid, x, y, r):
                d = math.hypot(cx - x, cy - y)
                if d <= r and (best is None or d < best[0]):
                    best = (d, cx, cy, kind)
        if best:
            return best[1], best[2], best[3]
        for x0, y0, x1, y1 in self._near(self.edges, x, y, r):
            dx, dy = x1 - x0, y1 - y0
            L2 = dx * dx + dy * dy
            t = max(0.0, min(1.0, ((x - x0) * dx + (y - y0) * dy) / L2)) if L2 else 0.0
            px, py = x0 + t * dx, y0 + t * dy
            d = math.hypot(px - x, py - y)
            if d <= r and (best is None or d < best[0]):
                best = (d, px, py)
        return (best[1], best[2], "edge") if best else None
