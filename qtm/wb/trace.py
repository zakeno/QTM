"""F5: measure it for me.

trace_inside: click inside a closed shape and get its exact outline from the drawing's own lines
(holes included). Lines are chosen by style (all solid lines, or one style such as the blue slab
edge). A gap under 1 mm on paper is closed and reported; a bigger gap is shown and asked about,
never guessed.

walls_of_core: a wall fill round a shaft (a lift core) split into its walls, with one wall owning
each corner as Zahoor chooses, plus the tails and extensions that run on past the core.
"""
from __future__ import annotations

import math
from collections import Counter

from shapely import STRtree
from shapely.geometry import LineString, MultiLineString, Point, Polygon, box
from shapely.ops import polygonize, unary_union

from .sheets import rings_of, style_of

GAP_OK_PT = 72 / 25.4          # 1 mm on paper


def style_key(st: dict) -> str:
    return f"{','.join(str(v) for v in st['stroke'] or [])}|{st['width']}|{st['dashes']}"


def line_styles(ix) -> list[dict]:
    """The solid line styles of a sheet, most used first, for the trace's 'lines like' choice."""
    c = Counter()
    for i, _ in ix.strokes:
        st = style_of(ix.paths[i])
        if st["dashes"] in ("", "[] 0"):
            c[style_key(st)] += 1
    out = []
    for k, n in c.most_common():
        col, w, _ = k.split("|")
        rgb = [float(v) for v in col.split(",")] if col else [0, 0, 0]
        name = "blue" if rgb == [0.0, 0.0, 1.0] else "red" if rgb == [1.0, 0.0, 0.0] else \
            "black" if max(rgb) == 0 else "white" if min(rgb) == 1 else f"grey {rgb[0]:g}"
        if name == "white":
            continue
        out.append({"key": k, "label": f"{name} lines, {float(w):g} wide ({n})", "count": n})
    return out


def _clean(face: Polygon) -> Polygon:
    """Drop slivers left where two lines nearly meet (holes under 0.5 pt2, a few mm2 on paper)."""
    return Polygon(face.exterior.coords, [h.coords for h in face.interiors if Polygon(h).area >= 0.5])


class Tracer:
    def __init__(self, ix):
        self.ix = ix
        self._nets: dict[str, dict] = {}
        self._lock = __import__("threading").Lock()

    def annotation(self) -> dict[int, str]:
        """Linework that is drafting, not concrete: tag bubbles round a word (column marks, slab-thickness
        hexagons), the leaders and arrows touching them, small markers, and dashed lines drawn as rows of
        short solid dashes (S.J., D.J., grid lines). path index -> why."""
        if getattr(self, "_ann", None) is not None:
            return self._ann
        ix = self.ix
        letters = getattr(ix, "letters", set())
        out: dict[int, str] = {}
        words = [w for w in ix.words if (w.get("text") or "").strip()]
        wtree = STRtree([box(*w["bbox"]) for w in words]) if words else None
        strokes = [(i, g) for i, g in ix.strokes if i not in letters]
        bubbles = []
        for i, g in strokes:
            b = ix.paths[i].bbox
            w, h = b[2] - b[0], b[3] - b[1]
            if max(w, h) < 3.5 and min(w, h) > 0.5:
                out[i] = "marker"
                continue
            if max(w, h) <= 40 and min(w, h) >= 4 and wtree is not None:
                pb = box(*b)
                for j in wtree.query(pb):
                    wb = box(*words[int(j)]["bbox"])
                    if pb.contains(wb.centroid) and wb.area > 0.04 * pb.area:
                        out[i] = "tag bubble"
                        bubbles.append(pb)
                        break
        if bubbles:
            btree = STRtree([x.buffer(0.6) for x in bubbles])
            for i, g in strokes:
                if i in out:
                    continue
                if g.length < 30 and len(btree.query(g, predicate="intersects")):
                    out[i] = "leader"
        # dashes: short straight pieces in a row with gaps, same style
        short = [(i, g) for i, g in strokes if i not in out and g.geom_type == "LineString" and len(g.coords) == 2 and g.length < 14]
        if short:
            stree = STRtree([g for _, g in short])
            for k, (i, g) in enumerate(short):
                (x0, y0), (x1, y1) = g.coords
                L = g.length or 1
                ux, uy = (x1 - x0) / L, (y1 - y0) / L
                ahead = LineString([(x1 + ux * 0.3, y1 + uy * 0.3), (x1 + ux * 8, y1 + uy * 8)])
                behind = LineString([(x0 - ux * 0.3, y0 - uy * 0.3), (x0 - ux * 8, y0 - uy * 8)])
                for probe in (ahead, behind):
                    for j in stree.query(probe, predicate="intersects"):
                        if int(j) == k:
                            continue
                        h = short[int(j)][1]
                        (a0, b0), (a1, b1) = h.coords
                        hl = h.length or 1
                        if abs(abs(ux * (a1 - a0) / hl + uy * (b1 - b0) / hl) - 1) < 0.01 and g.distance(h) > 0.3:
                            out[i] = "dashes"
                            break
                    if i in out:
                        break
        self._ann = out
        return out

    def _lines(self, key: str):
        out = []
        letters = getattr(self.ix, "letters", set())
        ann = self.annotation()
        for i, g in self.ix.strokes:
            if i in letters or i in ann:
                continue
            st = style_of(self.ix.paths[i])
            if st["dashes"] not in ("", "[] 0"):
                continue
            if key != "solid" and style_key(st) != key:
                continue
            b = self.ix.paths[i].bbox
            if key == "solid" and max(b[2] - b[0], b[3] - b[1]) < 1.5:
                continue                                  # hatch dots
            out.append(g)
        return out

    def net(self, key: str) -> dict:
        with self._lock:
            return self._net(key)

    def _net(self, key: str) -> dict:
        if key not in self._nets:
            lines = self._lines(key)
            noded = unary_union(lines) if lines else MultiLineString()
            faces = [f for f in polygonize(noded) if f.area > 0.5]
            ends = Counter()
            for seg in getattr(noded, "geoms", [noded]):
                if seg.is_empty:
                    continue
                cs = list(seg.coords)
                ends[(round(cs[0][0], 2), round(cs[0][1], 2))] += 1
                ends[(round(cs[-1][0], 2), round(cs[-1][1], 2))] += 1
            dangles = [p for p, n in ends.items() if n == 1]
            self._nets[key] = {"noded": noded, "faces": faces, "tree": STRtree(faces) if faces else None,
                               "dangles": dangles, "dtree": STRtree([Point(p) for p in dangles]) if dangles else None}
        return self._nets[key]

    def trace_inside(self, x: float, y: float, key: str = "solid", sheet_area: float | None = None) -> dict:
        n = self.net(key)
        pt = Point(x, y)
        face = self._face(n, pt, sheet_area)
        if face is not None:
            return {"ok": True, "rings": rings_of(_clean(face)), "bbox": list(face.bounds), "closed_gaps": []}
        # no closed shape: look for small gaps (closed and reported) or bigger ones (shown, asked)
        gaps = self._gaps_near(n, pt)
        small = [g for g in gaps if g["gap_pt"] <= GAP_OK_PT]
        if small:
            extra = [LineString([g["a"], g["b"]]) for g in small]
            faces = [f for f in polygonize(unary_union([n["noded"], *extra])) if f.area > 0.5]
            face = min((f for f in faces if f.contains(pt) and (not sheet_area or f.area < 0.5 * sheet_area)),
                       key=lambda f: f.area, default=None)
            if face is not None:
                return {"ok": True, "rings": rings_of(_clean(face)), "bbox": list(face.bounds),
                        "closed_gaps": [g for g in small if face.buffer(0.5).intersects(Point(g["a"]))]}
        return {"ok": False, "gaps": gaps[:6],
                "why": "no closed outline round this point with these lines" + (
                    f"; the nearest gaps are shown in red ({', '.join(f'{g['gap_pt'] * 25.4 / 72:.1f} mm' for g in gaps[:3])} on paper)"
                    if gaps else "")}

    @staticmethod
    def _face(n, pt, sheet_area):
        if n["tree"] is None:
            return None
        hits = [n["faces"][int(i)] for i in n["tree"].query(pt, predicate="intersects")]
        hits = [f for f in hits if not sheet_area or f.area < 0.5 * sheet_area]
        return min(hits, key=lambda f: f.area) if hits else None

    def _gaps_near(self, n, pt, reach: float = 400.0) -> list[dict]:
        if n["dtree"] is None:
            return []
        near = [n["dangles"][int(i)] for i in n["dtree"].query(pt.buffer(reach))]
        pairs = []
        for i, a in enumerate(near):
            best = min(((math.dist(a, b), b) for b in near if b != a), default=None)
            if best and best[0] < 40:
                pairs.append((best[0], a, best[1]))
        seen, out = set(), []
        for d, a, b in sorted(pairs):
            k = tuple(sorted((a, b)))
            if k in seen:
                continue
            seen.add(k)
            out.append({"a": list(a), "b": list(b), "gap_pt": round(d, 3)})
        out.sort(key=lambda g: Point(g["a"]).distance(pt))
        return out


# ---------------------------------------------------------------- a core split into walls

FACES = ("top", "bottom", "left", "right")
CORNERS = (("top", "left"), ("top", "right"), ("bottom", "left"), ("bottom", "right"))


def walls_of_core(region: Polygon, seed, owners: dict | None = None) -> dict:
    """Split a core ring (fill region round the shaft that contains seed) into four walls.

    owners: {"top-left": "top" | "left", ...}; by default the longer wall owns each corner.
    Each wall: its plan rectangle, length along its face, thickness. Pieces past the core
    (tails, extensions) are listed with the face they continue. The walls and pieces add up
    to the region (checked)."""
    from ..geometry import measure_core
    m = measure_core(region, seed)
    ix0, iy0, ix1, iy1 = m.inner
    ox0, oy0, ox1, oy1 = m.outer
    horiz_len, vert_len = ox1 - ox0, oy1 - oy0
    owners = dict(owners or {})
    for a, b in CORNERS:
        k = f"{a}-{b}"
        if owners.get(k) not in (a, b):
            owners[k] = a if horiz_len >= vert_len else b       # the longer wall runs through
    rect = {
        "top": [ix0, oy0, ix1, iy0], "bottom": [ix0, iy1, ix1, oy1],
        "left": [ox0, iy0, ix0, iy1], "right": [ix1, iy0, ox1, iy1],
    }
    corner_box = {"top-left": [ox0, oy0, ix0, iy0], "top-right": [ix1, oy0, ox1, iy0],
                  "bottom-left": [ox0, iy1, ix0, oy1], "bottom-right": [ix1, iy1, ox1, oy1]}
    walls = {}
    core_box = box(ox0, oy0, ox1, oy1)
    ring = region.intersection(core_box)
    for f in FACES:
        parts = [box(*rect[f])] + [box(*corner_box[k]) for k, o in owners.items() if o == f]
        g = unary_union(parts).intersection(ring)
        horizontal = f in ("top", "bottom")
        b = g.bounds
        length = (b[2] - b[0]) if horizontal else (b[3] - b[1])
        walls[f] = {"face": f, "geom": g, "length_pt": length, "thickness_pt": m.thickness_pt[f],
                    "owns": [k for k, o in owners.items() if o == f]}
    pieces = []
    for e in m.extras:
        x0, y0, x1, y1 = e.bbox
        g = region.intersection(box(x0, y0, x1, y1))
        pieces.append({"face": e.face, "geom": g, "length_pt": e.length_pt, "thickness_pt": e.thickness_pt})
    total = sum(w["geom"].area for w in walls.values()) + sum(p["geom"].area for p in pieces)
    return {"walls": walls, "pieces": pieces, "owners": owners, "inner": m.inner, "outer": m.outer,
            "region_area_pt2": region.area, "sum_area_pt2": total,
            "closes": abs(total - region.area) <= 0.001 * region.area}
