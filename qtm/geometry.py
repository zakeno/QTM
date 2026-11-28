"""Measuring wall outlines from filled vector regions on plans.

CAD exports draw a hatched/solid wall as one or more filled paths, often
triangulated (each rectangle = two triangles in one path). Here those fills
are rebuilt into clean polygons, the region around a seed point is picked
out, and a rectilinear core (a ring of walls around a shaft) is measured:
inner shaft size, wall thickness per side, and any wall pieces that run on
past the core (tails / extensions).

All measurements here are in sheet points; callers convert with a sheet's
calibration. Nothing here decides what a wall *is* - the operator/trial
names the core faces (e.g. top = CW1).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from shapely.geometry import MultiPolygon, Point, Polygon, box
from shapely.ops import unary_union

from .pdf_source import VectorPath

MERGE_TOL_PT = 0.05     # closes hairline gaps between touching fills (0.002 mm on paper)


def _bezier(p0, p1, p2, p3, n=8):
    out = []
    for i in range(1, n + 1):
        t = i / n
        a, b, c, d = (1 - t) ** 3, 3 * (1 - t) ** 2 * t, 3 * (1 - t) * t ** 2, t ** 3
        out.append((a * p0[0] + b * p1[0] + c * p2[0] + d * p3[0], a * p0[1] + b * p1[1] + c * p2[1] + d * p3[1]))
    return out


def path_polygons(path: VectorPath) -> list[Polygon]:
    """Split a filled path into its subpaths and return them as valid polygons."""
    polys: list[Polygon] = []
    cur: list[tuple[float, float]] = []

    def flush():
        if len(cur) >= 3:
            p = Polygon(cur).buffer(0)
            if not p.is_empty:
                polys.extend(p.geoms if isinstance(p, MultiPolygon) else [p])
        cur.clear()

    for it in path.items:
        if it.op in ("re", "qu"):
            flush()
            cur.extend(it.points)
            flush()
            continue
        start = it.points[0] if it.points else None
        if cur and start is not None and (abs(start[0] - cur[-1][0]) > 1e-6 or abs(start[1] - cur[-1][1]) > 1e-6):
            flush()
        if not cur and start is not None:
            cur.append(start)
        if it.op == "l":
            cur.append(it.points[1])
        elif it.op == "c":
            cur.extend(_bezier(*it.points))
    flush()
    return polys


def fill_region(paths: list[VectorPath], fill_color: tuple[float, ...],
                window: tuple[float, float, float, float] | None = None, color_tol: float = 0.01):
    """Union of all fills of one colour (optionally inside a window), touching pieces merged."""
    win = box(*window) if window else None
    polys = []
    for p in paths:
        if "f" not in p.kind or p.fill_color is None or len(p.fill_color) != len(fill_color):
            continue
        if any(abs(a - b) > color_tol for a, b in zip(p.fill_color, fill_color)):
            continue
        if win is not None and not win.intersects(box(*p.bbox)):
            continue
        polys.extend(path_polygons(p))
    if not polys:
        return Polygon()
    return unary_union([q.buffer(MERGE_TOL_PT, join_style="mitre") for q in polys]).buffer(
        -MERGE_TOL_PT, join_style="mitre")


def region_around(region, seed: tuple[float, float]) -> Polygon | None:
    """The polygon that encloses the seed point inside one of its holes (a core around a shaft)."""
    pt = Point(seed)
    for g in getattr(region, "geoms", [region]):
        if isinstance(g, Polygon) and Polygon(g.exterior).contains(pt) and not g.contains(pt):
            return g
    return None


@dataclass
class Extra:
    face: str               # core face it continues: top / bottom / left / right
    length_pt: float        # along the wall
    thickness_pt: float
    bbox: tuple[float, float, float, float]


@dataclass
class CoreMeasure:
    inner: tuple[float, float, float, float]      # shaft bounds
    outer: tuple[float, float, float, float]      # core ring bounds
    thickness_pt: dict[str, float]                # per face (median of the probes along it)
    area_pt2: float                               # whole region incl. extras
    ring_area_pt2: float
    extras: list[Extra] = field(default_factory=list)
    samples_pt: dict[str, list[float]] = field(default_factory=dict)   # every probe along each face (0 = gap)
    capped: list[str] = field(default_factory=list)                    # faces where a probe hit max_thickness_pt

    def thickness_range(self, face: str) -> tuple[float, float] | None:
        got = [t for t in self.samples_pt.get(face, []) if t > 0]
        return (min(got), max(got)) if got else None

    def gaps(self, face: str) -> int:
        return sum(1 for t in self.samples_pt.get(face, []) if t == 0)

    @property
    def outer_w(self) -> float:
        return self.outer[2] - self.outer[0]

    @property
    def outer_h(self) -> float:
        return self.outer[3] - self.outer[1]

    @property
    def inner_w(self) -> float:
        return self.inner[2] - self.inner[0]

    @property
    def inner_h(self) -> float:
        return self.inner[3] - self.inner[1]


PROBE_FRACTIONS = tuple(i / 10 for i in range(1, 10))     # 10 % ... 90 % along each face


def measure_core(poly: Polygon, seed: tuple[float, float], max_thickness_pt: float = 60.0) -> CoreMeasure:
    """Measure a rectangular core ring around `seed`. Each face is probed at nine points
    along its length, so a nib, recess or merged fill away from the middle shows up as
    a spread in the samples. Pieces of the region beyond the ring are reported as
    extras, assigned to the face whose band they continue."""
    hole = next(Polygon(r) for r in poly.interiors if Polygon(r).contains(Point(seed)))
    ix0, iy0, ix1, iy1 = hole.bounds

    grown = poly.buffer(1e-6)

    # each face: walk outwards from the shaft while the region continues
    def depth(axis: str, sign: int, frac: float) -> float:
        def probe(d: float) -> Point:
            if axis == "x":
                return Point(ix0 - d if sign < 0 else ix1 + d, iy0 + frac * (iy1 - iy0))
            return Point(ix0 + frac * (ix1 - ix0), iy0 - d if sign < 0 else iy1 + d)
        if not grown.contains(probe(1e-3)):
            return 0.0                                   # a gap in the wall at this point
        lo, hi = 0.0, max_thickness_pt
        for _ in range(40):
            mid = (lo + hi) / 2
            if grown.contains(probe(mid)):
                lo = mid
            else:
                hi = mid
        return lo

    faces = {"left": ("x", -1), "right": ("x", 1), "top": ("y", -1), "bottom": ("y", 1)}
    samples = {f: [depth(a, sg, fr) for fr in PROBE_FRACTIONS] for f, (a, sg) in faces.items()}
    capped = [f for f, v in samples.items() if max(v) >= max_thickness_pt - 1e-3]
    t = {}
    for f, v in samples.items():
        got = sorted(x for x in v if x > 0)
        t[f] = got[len(got) // 2] if got else 0.0
    outer = (ix0 - t["left"], iy0 - t["top"], ix1 + t["right"], iy1 + t["bottom"])
    core_box = box(*outer)
    ring = poly.intersection(core_box)
    rest = poly.difference(core_box)
    extras: list[Extra] = []
    for g in getattr(rest, "geoms", [rest]):
        if g.is_empty:
            continue
        x0, y0, x1, y1 = g.bounds
        if min(x1 - x0, y1 - y0) < 0.2:      # slivers left by float noise along the core edge
            continue
        cy, cx = (y0 + y1) / 2, (x0 + x1) / 2
        if outer[1] - 1 <= cy <= outer[1] + t["top"] + 1:
            face = "top"
        elif outer[3] - t["bottom"] - 1 <= cy <= outer[3] + 1:
            face = "bottom"
        elif outer[0] - 1 <= cx <= outer[0] + t["left"] + 1:
            face = "left"
        elif outer[2] - t["right"] - 1 <= cx <= outer[2] + 1:
            face = "right"
        else:
            face = "detached"
        horizontal = (x1 - x0) >= (y1 - y0)
        length = (x1 - x0) if horizontal else (y1 - y0)
        extras.append(Extra(face, length, g.area / length, (x0, y0, x1, y1)))
    return CoreMeasure((ix0, iy0, ix1, iy1), outer, t, poly.area, ring.area, extras, samples, capped)


# ---------------------------------------------------------------- elevations

@dataclass(frozen=True)
class Box:
    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def w(self) -> float:
        return self.x1 - self.x0

    @property
    def h(self) -> float:
        return self.y1 - self.y0


def level_lines(segments, min_length_pt: float, y_max: float | None = None) -> list[float]:
    """y of long horizontal lines (level lines on an elevation), top to bottom, de-duplicated."""
    ys = sorted({round(s.y0, 2) for s in segments
                 if abs(s.y1 - s.y0) < 0.01 and abs(s.x1 - s.x0) >= min_length_pt
                 and (y_max is None or s.y0 <= y_max)})
    out: list[float] = []
    for y in ys:
        if not out or y - out[-1] > 0.5:
            out.append(y)
    return out


def crossed_boxes(segments, min_size_pt: float = 5.0) -> list[Box]:
    """Rectangles marked with an X (two diagonals over the same box): openings on elevations."""
    seen: dict[tuple, list] = {}
    for s in segments:
        if abs(s.x1 - s.x0) < min_size_pt or abs(s.y1 - s.y0) < min_size_pt:
            continue
        key = (round(min(s.x0, s.x1), 1), round(min(s.y0, s.y1), 1), round(max(s.x0, s.x1), 1), round(max(s.y0, s.y1), 1))
        rising = (s.x1 - s.x0) * (s.y1 - s.y0) < 0
        seen.setdefault(key, []).append((rising, s))
    out = []
    for entries in seen.values():
        if {r for r, _ in entries} == {True, False}:
            s = entries[0][1]   # exact coordinates, not the rounded key
            out.append(Box(min(s.x0, s.x1), min(s.y0, s.y1), max(s.x0, s.x1), max(s.y0, s.y1)))
    return out


def match_levels(line_ys: list[float], rls: list[tuple[str, float]], mm_per_pt: float,
                 tol_mm: float = 30.0) -> dict[str, float] | None:
    """Assign level names to level lines by matching their spacing to the written RLs.

    rls: (name, RL in m) from bottom to top. Returns {name: y} for the unique
    alignment where every level has a line within tol, else None."""
    fits = []
    for anchor in line_ys:                       # try each line as the lowest level
        got: dict[str, float] = {}
        for name, rl in rls:
            want = anchor - (rl - rls[0][1]) * 1000 / mm_per_pt
            near = min(line_ys, key=lambda y: abs(y - want))
            if abs(near - want) * mm_per_pt > tol_mm:
                break
            got[name] = near
        else:
            fits.append(got)
    return fits[0] if len(fits) == 1 else None
