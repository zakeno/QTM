"""Grid lines: read them from the plans, and give every element a grid address.

A grid is a label (A, B, C ... or 1, 2, 3 ...) in a circle at the end of a long chain line.
QTM finds the bubbles (a circle round a one- or two-character label) and joins the bubbles with
the same label on the two sides of the plan: the grid line runs through both centres. A label
seen on one side only is joined to the long line leaving its bubble.

Grids label elements; they never cut them.
"""
from __future__ import annotations

import math
import re

from shapely.geometry import LineString, Point, box

LABEL = re.compile(r"^(?:[A-Z]{1,2}|\d{1,2}[A-Z]?)$")


def _circles(ix):
    """Closed round paths 8-30 pt across (the bubbles)."""
    out = []
    for i, p in enumerate(ix.paths):
        if p.kind not in ("s", "fs"):
            continue
        x0, y0, x1, y1 = p.bbox
        w, h = x1 - x0, y1 - y0
        if not (7 <= w <= 32 and abs(w - h) < 0.15 * w):
            continue
        if not any(it.op == "c" for it in p.items):
            continue
        out.append(((x0 + x1) / 2, (y0 + y1) / 2, w / 2))
    return out


def read_grid(ix, mm_per_pt: float | None) -> dict:
    """{'grids': [{label, family, a:[x,y], b:[x,y]}], 'notes': [...]} for one plan."""
    # I and O are never used as grid letters (they read as 1 and 0); the stroke reader also reads a 1 as I
    words = [w for w in (ix.words + getattr(ix, "single", []))
             if LABEL.match((w["text"] or "").strip().upper()) and (w["text"] or "").strip().upper() not in ("I", "O")]
    circles = _circles(ix)
    bubbles = []
    for w in words:
        cx, cy = (w["bbox"][0] + w["bbox"][2]) / 2, (w["bbox"][1] + w["bbox"][3]) / 2
        hit = [c for c in circles if math.hypot(c[0] - cx, c[1] - cy) < c[2] * 0.6]
        if hit:
            c = min(hit, key=lambda c: c[2])
            bubbles.append({"label": w["text"].strip().upper(), "x": c[0], "y": c[1], "r": c[2]})
    # one bubble per circle
    uniq = {}
    for b in bubbles:
        uniq.setdefault((round(b["x"], 1), round(b["y"], 1)), b)
    bubbles = list(uniq.values())
    grids, notes = [], []
    by = {}
    for b in bubbles:
        by.setdefault(b["label"], []).append(b)
    for label, bs in by.items():
        if len(bs) < 2:
            continue
        # the two bubbles farthest apart, on one straight square line, are the two ends of the line
        pairs = [(p, q) for i, p in enumerate(bs) for q in bs[i + 1:]]
        square = [pq for pq in pairs if abs(pq[0]["x"] - pq[1]["x"]) < 2 or abs(pq[0]["y"] - pq[1]["y"]) < 2]
        best = max(square or pairs,
                   key=lambda pq: math.hypot(pq[0]["x"] - pq[1]["x"], pq[0]["y"] - pq[1]["y"]))
        p, q = best
        if math.hypot(p["x"] - q["x"], p["y"] - q["y"]) < 150:
            continue
        family = "letters" if label[0].isalpha() else "numbers"
        grids.append({"label": label, "family": family, "a": [p["x"], p["y"]], "b": [q["x"], q["y"]]})
    done = {g["label"] for g in grids}
    singles = []
    for label, bs in by.items():
        if label in done:
            continue
        for b in bs:
            g = _line_from(ix, b)
            if g:
                grids.append({"label": label, "family": "letters" if label[0].isalpha() else "numbers",
                              "a": [b["x"], b["y"]], "b": g, "one_end": True})
                break
        else:
            singles.append(label)
    if singles and len(grids) >= 6:
        notes.append(f"grid bubbles found at one end only: {', '.join(sorted(singles))} (not used)")
    shown = sorted({b["label"] for b in bubbles}, key=lambda l: (not l[0].isalpha(), l.zfill(3)))
    return {"grids": sorted(grids, key=_order), "notes": notes, "shown": shown}


def _line_from(ix, b):
    """The far end of the long straight line leaving a bubble (sections and elevations show a grid
    bubble at one end only)."""
    if ix.line_tree is None:
        return None
    c = Point(b["x"], b["y"])
    zone = c.buffer(b["r"] + 4)
    best = None
    for j in ix.line_tree.query(zone):
        geom = ix.strokes[j][1]
        for ln in getattr(geom, "geoms", [geom]):
            cs = list(ln.coords)
            for s0, s1 in zip(cs, cs[1:]):
                for near, far in ((s0, s1), (s1, s0)):
                    if math.hypot(near[0] - b["x"], near[1] - b["y"]) > b["r"] + 4:
                        continue
                    L = math.hypot(far[0] - near[0], far[1] - near[1])
                    # radial: the line points away from the bubble centre
                    if L < 80 or math.hypot(far[0] - b["x"], far[1] - b["y"]) < L:
                        continue
                    if not (abs(far[0] - near[0]) < 1 or abs(far[1] - near[1]) < 1):
                        continue
                    if best is None or L > best[0]:
                        best = (L, [far[0], far[1]])
    return best[1] if best else None


def _order(g):
    l = g["label"]
    m = re.match(r"(\d+)", l)
    return (g["family"], int(m.group(1)) if m else 0, l)


def _line(g):
    return (g["a"][0], g["a"][1]), (g["b"][0], g["b"][1])


def _signed(g, x, y) -> float:
    """Signed distance (pt) of a point from a grid line, positive on one consistent side."""
    (ax, ay), (bx, by) = _line(g)
    L = math.hypot(bx - ax, by - ay) or 1
    return ((bx - ax) * (y - ay) - (by - ay) * (x - ax)) / L


def _family_axis(gs):
    """[(position pt, grid)] across one family, increasing in label order (A, B, C / 1, 2, 3)."""
    if not gs:
        return []
    gs = sorted(gs, key=_order)
    ref = gs[0]
    pos = [(_signed(ref, (g["a"][0] + g["b"][0]) / 2, (g["a"][1] + g["b"][1]) / 2), g) for g in gs]
    sign = -1 if len(pos) > 1 and pos[-1][0] < 0 else 1
    pos = [(p * sign, g) for p, g in pos]
    pos.sort(key=lambda t: t[0])
    return pos, ref, sign


def _span(axis, ref, sign, geom):
    ds = [_signed(ref, x, y) * sign for x, y in _coords(geom)]
    return min(ds), max(ds)


def address(grids: list[dict], geom, mm_per_pt: float | None, on_mm: float = 300.0) -> dict:
    """Grid address of a shape, e.g. 'Grid D/3', 'Grid C–D/3–4', 'Grid B/2+1.2m'.

    Per family: grids the shape crosses or sits on are named (D, or 3–4); a shape between two grids
    is named by the pair; a shape outside the grid gets an offset from the last grid."""
    if not grids or geom is None or geom.is_empty:
        return {"text": "", "parts": {}, "detail": {}}
    k = mm_per_pt or 1.0
    tol = on_mm / k
    parts, detail = {}, {}
    for fam in ("letters", "numbers"):
        fa = _family_axis([g for g in grids if g["family"] == fam])
        if not fa:
            continue
        axis, ref, sign = fa
        lo, hi = _span(axis, ref, sign, geom)
        inside = [g["label"] for p, g in axis if lo - tol <= p <= hi + tol]
        if inside:
            parts[fam] = inside[0] if len(inside) == 1 else f"{inside[0]}–{inside[-1]}"
            if len(inside) == 1:
                p = next(p for p, g in axis if g["label"] == inside[0])
                off = ((lo + hi) / 2 - p) * k
                detail[fam] = f"on grid {inside[0]}" + (f", centre {abs(off):,.0f} mm off it" if abs(off) >= 100 else "")
            else:
                detail[fam] = f"across grids {', '.join(inside)}"
            continue
        before = [(p, g) for p, g in axis if p < lo]
        after = [(p, g) for p, g in axis if p > hi]
        if before and after:
            a, b = before[-1], after[0]
            parts[fam] = f"{a[1]['label']}–{b[1]['label']}"
            detail[fam] = (f"between grids {a[1]['label']} and {b[1]['label']}, "
                           f"{(lo - a[0]) * k:,.0f} mm from {a[1]['label']}")
        else:
            p, g = before[-1] if before else after[0]
            off = ((lo - p) if before else (hi - p)) * k
            parts[fam] = f"{g['label']}{'+' if off > 0 else '−'}{abs(off) / 1000:.1f}m"
            detail[fam] = f"{abs(off):,.0f} mm {'past' if before else 'before'} grid {g['label']} (outside the grid)"
    text = "/".join(parts[f] for f in ("letters", "numbers") if f in parts)
    return {"text": f"Grid {text}" if text else "", "parts": parts, "detail": detail}


def _coords(geom):
    if hasattr(geom, "geoms"):
        out = []
        for g in geom.geoms:
            out += _coords(g)
        return out
    if geom.geom_type == "Polygon":
        return list(geom.exterior.coords)
    return list(geom.coords)


def locate(grids: list[dict], text: str):
    """'B/2', '2/B', 'C/3-4' or 'B' -> (x, y) point or bbox to go to on the sheet."""
    t = text.strip().upper().replace("GRID", "").replace(" ", "").replace("–", "-")
    toks = [x for x in re.split(r"[/,]", t) if x]
    lines = []
    for tok in toks:
        names = tok.split("-")
        gs = [g for g in grids if g["label"] in names]
        if not gs:
            raise ValueError(f"no grid {tok} on this sheet")
        lines.append(gs)
    pts = []
    if len(lines) == 2:
        for g1 in lines[0]:
            for g2 in lines[1]:
                x = LineString(_line(g1)).intersection(LineString(_line(g2)))
                if not x.is_empty and x.geom_type == "Point":
                    pts.append((x.x, x.y))
        if not pts:
            raise ValueError("those grids don't cross on this sheet")
    else:
        for g in lines[0]:
            pts += [tuple(g["a"]), tuple(g["b"])]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    pad = 40
    return [min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad]


def compare(per_sheet: dict[str, list[dict]], mm_per_pt: dict[str, float]) -> list[str]:
    """Check each grid sits at the same spacing on every plan (the plans are separate drawings, so
    compare the distances between grids in mm, not positions on paper)."""
    issues = []
    spacing: dict[tuple, dict[str, float]] = {}
    for sheet, gs in per_sheet.items():
        k = mm_per_pt.get(sheet) or 0
        if not k:
            continue
        if sum(g["family"] == "letters" for g in gs) < 3 or sum(g["family"] == "numbers" for g in gs) < 3:
            continue        # a partial plan, section or elevation: labels only
        for fam in ("letters", "numbers"):
            fa = _family_axis([g for g in gs if g["family"] == fam])
            axis = fa[0] if fa else []
            for (p1, g1), (p2, g2) in zip(axis, axis[1:]):
                spacing.setdefault((g1["label"], g2["label"]), {})[sheet] = (p2 - p1) * k
    for (a, b), by in spacing.items():
        vals = list(by.values())
        if len(vals) > 1 and max(vals) - min(vals) > 50:
            lo = min(by, key=by.get)
            hi = max(by, key=by.get)
            issues.append(f"grids {a} to {b}: {by[lo]:,.0f} mm on {lo} but {by[hi]:,.0f} mm on {hi}")
    return issues


class Grids:
    """The grid of every sheet, read once per drawing file and kept in the work folder."""

    def __init__(self, sheets, cache_dir):
        import json  # noqa: F401
        from pathlib import Path
        self.sheets = sheets
        self.dir = Path(cache_dir) / "grids"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.mem: dict[int, dict] = {}

    def _path(self, s):
        return self.dir / f"{s['sha256'][:16]}_{s['page_index']}.json"

    def cached(self, sid: int) -> dict | None:
        """The grid if already read (never triggers a read)."""
        import json
        if sid in self.mem:
            return self.mem[sid]
        try:
            p = self._path(self.sheets.sheet(sid))
        except LookupError:
            return None
        if p.exists():
            self.mem[sid] = json.loads(p.read_text())
            return self.mem[sid]
        return None

    def get(self, sid: int, keep_index: bool = True) -> dict:
        import json
        g = self.cached(sid)
        if g is not None:
            return g
        had = sid in self.sheets._index
        ix = self.sheets.index(sid)
        k = self.sheets.scale(sid)[0]
        g = read_grid(ix, k)
        g["mm_per_pt"] = k
        s = self.sheets.sheet(sid)
        g["sheet"] = s["drawing_number"]
        self._path(s).write_text(json.dumps(g))
        self.mem[sid] = g
        if not had and not keep_index:
            self.sheets._index.pop(sid, None)       # reading every sheet must not keep every sheet in memory
        return g
