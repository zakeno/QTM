"""F1/F2: the sheets of a job, their tiles, and what is drawn on them (for select and snap).

Everything is in sheet coordinates: PDF points, top-left origin, page rotation applied (as the rest
of QTM measures). Tiles are rendered from the PDF's vectors at the zoom asked for, so zooming in
never blurs. Picking works on the vectors themselves: a click inside a fill returns that fill's
exact outline (joined with touching pieces of the same fill), a click on a line returns the line.
"""
from __future__ import annotations

import json
import math
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf
from shapely import STRtree
from shapely.geometry import LineString, MultiLineString, Point, Polygon, box as sbox
from shapely.ops import unary_union
from shapely.validation import make_valid

from .. import store
from ..pdf_source import extract_paths, open_verified, sha256_file

TILE = 512                 # tile size in pixels
LEVELS = range(-3, 6)      # pixels per point = 2**level: 1/8 .. 32 (32 px/pt = 0.9 mm of drawing per px at 1:100)
MARK = re.compile(r"^[A-Z]{1,4}\d{1,3}[A-Z]?$")             # CW1, C12, PC4, SF1, P2, B3A
THK = re.compile(r"^(\d{2,4})\s*(THK|THICK)$")


def style_of(p) -> dict:
    r = lambda c: [round(v, 3) for v in c] if c else None
    return {"kind": "fill" if p.kind in ("f", "fs") else "line", "fill": r(p.fill_color),
            "stroke": r(p.stroke_color), "width": round(p.width or 0, 3), "dashes": p.dashes or ""}


def _rings(p) -> list[list[tuple[float, float]]]:
    """The closed rings of a filled path (subpaths start where an item does not continue the last one)."""
    rings, cur = [], []
    for it in p.items:
        pts = list(it.points)
        if it.op in ("re", "qu"):
            if cur:
                rings.append(cur)
                cur = []
            rings.append(pts)
            continue
        if it.op == "c" and len(pts) == 4:            # bezier: 8 straight pieces
            (x0, y0), (x1, y1), (x2, y2), (x3, y3) = pts
            pts = [((1 - t) ** 3 * x0 + 3 * (1 - t) ** 2 * t * x1 + 3 * (1 - t) * t * t * x2 + t ** 3 * x3,
                    (1 - t) ** 3 * y0 + 3 * (1 - t) ** 2 * t * y1 + 3 * (1 - t) * t * t * y2 + t ** 3 * y3)
                   for t in (k / 8 for k in range(9))]
        if not pts:
            continue
        if cur and math.dist(cur[-1], pts[0]) > 1e-3:
            rings.append(cur)
            cur = []
        cur += pts if not cur else pts[1:]
    if cur:
        rings.append(cur)
    return [r for r in rings if len(r) >= 3]


def _poly(p):
    g = None
    for ring in _rings(p):
        try:
            q = make_valid(Polygon(ring))
        except Exception:
            continue
        g = q if g is None else g.symmetric_difference(q)      # even-odd, as CAD exports fill
    if g is None or g.is_empty:
        return None
    polys = [x for x in getattr(g, "geoms", [g]) if x.geom_type == "Polygon" and x.area > 1e-4]
    return unary_union(polys) if polys else None


def _lines(p):
    parts = []
    for it in p.items:
        pts = list(it.points)
        if it.op in ("re", "qu"):
            pts = pts + pts[:1]
        elif it.op == "c":
            pts = [pts[0], pts[-1]]
        if len(pts) >= 2:
            parts.append(pts)
    return parts


def _chains(parts: list[list]) -> list[list]:
    """Join pieces that continue each other into polylines."""
    out: list[list] = []
    for pts in parts:
        if out and math.dist(out[-1][-1], pts[0]) < 1e-3:
            out[-1] += pts[1:]
        else:
            out.append(list(pts))
    return out


def rings_of(geom) -> list[dict]:
    """Outline rings of a (multi)polygon, for drawing and for area measurement."""
    out = []
    for g in getattr(geom, "geoms", [geom]):
        if g.geom_type != "Polygon":
            continue
        out.append({"outer": [list(c) for c in g.exterior.coords[:-1]],
                    "holes": [[list(c) for c in r.coords[:-1]] for r in g.interiors]})
    return out


@dataclass
class SheetIndex:
    paths: list
    fills: list = field(default_factory=list)        # (path index, polygon)
    strokes: list = field(default_factory=list)      # (path index, multilinestring)
    words: list = field(default_factory=list)        # {"text", "bbox", "kind": "text"|"stroke text"}
    fill_tree: STRtree | None = None
    line_tree: STRtree | None = None
    regions: dict = field(default_factory=dict)      # fill colour -> list of joined polygons
    snapper: object = None
    letters: set = field(default_factory=set)
    tracer: object = None
    single: list = field(default_factory=list)


class Sheets:
    def __init__(self, db_path: Path, alphabet_path: Path | None, cache_dir: Path):
        self.db_path = Path(db_path)
        self.alphabet_path = alphabet_path
        self.cache_dir = Path(cache_dir)
        self._lock = threading.RLock()
        self._building: dict[int, threading.Lock] = {}
        self._docs: dict[int, pymupdf.Document] = {}
        self._dl: dict[int, pymupdf.DisplayList] = {}
        self._tiles: OrderedDict = OrderedDict()
        self._index: dict[int, SheetIndex] = {}
        self._alphabet = None

    def con(self):
        return store.connect(self.db_path)

    # ---------- loading the drawing sets ----------
    def load(self, pdfs: list[dict], progress=None) -> list[str]:
        """Register every PDF (once per fingerprint). Returns notes for the operator."""
        from ..ingest import ingest
        con, notes = self.con(), []
        for p in pdfs:
            sha = sha256_file(p["path"])
            p["sha256"] = sha
            row = con.execute("SELECT id, path FROM documents WHERE sha256 = ?", (sha,)).fetchone()
            if row:
                if row["path"] != str(p["path"]):
                    con.execute("UPDATE documents SET path = ? WHERE id = ?", (str(p["path"]), row["id"]))
                    con.commit()
                continue
            if progress:
                progress(f"Reading the register of {Path(p['path']).name} (once per drawing set)")
            res = ingest(con, p["path"], p["role"])
            notes.append(f"{Path(p['path']).name}: {len(res.sheets)} sheets registered")
        return notes

    def list(self, shas: list[str] | None = None) -> list[dict]:
        con = self.con()
        q = """SELECT s.*, d.path, d.sha256, d.role FROM sheets s JOIN documents d ON d.id = s.document_id"""
        rows = con.execute(q).fetchall()
        out = []
        for r in rows:
            if shas is not None and r["sha256"] not in shas:
                continue
            k, status, note, checks = self.scale(r["id"], con)
            out.append({"id": r["id"], "number": r["drawing_number"] or f"page {r['page_index'] + 1}",
                        "title": r["title"] or "", "revision": r["revision"], "scale_text": r["scale_text"],
                        "scale_status": status, "scale_note": note, "scale_checks": checks, "mm_per_pt": k,
                        "set": Path(r["path"]).name, "role": r["role"], "page": r["page_index"],
                        "w": r["width_pt"], "h": r["height_pt"], "register_status": r["register_status"]})
        order = {"structural": 0, "architectural": 1}
        out.sort(key=lambda s: (order.get(s["role"], 2), s["set"], s["page"]))
        return out

    def sheet(self, sid: int, con=None) -> dict:
        con = con or self.con()
        r = con.execute("""SELECT s.*, d.path, d.sha256 FROM sheets s JOIN documents d ON d.id = s.document_id
                           WHERE s.id = ?""", (sid,)).fetchone()
        if r is None:
            raise LookupError(f"sheet {sid} is not in the register")
        return dict(r)

    def scale(self, sid: int, con=None):
        """(mm per point, status, plain note, checks) for measuring on this sheet."""
        con = con or self.con()
        cal = store.current_calibration(con, sid)
        checks = json.loads(cal["checks_json"] or "[]") if cal is not None else []
        if cal is None or cal["mm_per_pt"] is None:
            bad = [c["detail"] for c in checks if not c["passed"]]
            return None, "Unresolved", ("checks disagree: " + "; ".join(bad)) if bad else "the stated scale could not be read", \
                [{"ok": c["passed"], "what": c["detail"], "written_index": i, "ref": (c.get("evidence") or {}).get("reference", "")}
                 for i, c in enumerate(c for c in checks if c["name"] == "written_dimension")] if bad else []
        mine = [c for c in checks if c["name"] == "written_dimension"]
        note = f"stated {cal['stated_text']}"
        if mine:
            note += f"; {sum(c['passed'] for c in mine)} of {len(mine)} written dimensions agree"
        elif cal["status"] != "Verified":
            note += "; check it with two written dimensions to make it Verified"
        out, wi = [], 0
        for c in checks:
            out.append({"ok": c["passed"], "what": c["detail"], "written_index": wi if c["name"] == "written_dimension" else None,
                        "ref": (c.get("evidence") or {}).get("reference", "")})
            wi += c["name"] == "written_dimension"
        return cal["mm_per_pt"], cal["status"], note, out

    def check_scale(self, sid: int, written_mm: float, p1, p2, note: str = "") -> dict:
        from ..ingest import check_written_dimension
        from ..scale import WrittenDimension
        con = self.con()
        s = self.sheet(sid, con)
        d = math.dist(p1, p2)
        bbox = (min(p1[0], p2[0]), min(p1[1], p2[1]), max(p1[0], p2[0]), max(p1[1], p2[1]))
        cal, excs = check_written_dimension(con, s["drawing_number"], WrittenDimension(
            float(written_mm), d, "operator", note or "checked in the workbench", bbox))
        k, status, note, checks = self.scale(sid, con)
        return {"status": status, "note": note, "checks": checks, "problems": [e.message for e in excs]}

    def remove_check(self, sid: int, index: int) -> dict:
        """Take a wrong written-dimension check out (it stays in the calibration history) and re-calibrate."""
        from ..ingest import written_checks
        from ..scale import CheckResult, calibrate
        con = self.con()
        s = self.sheet(sid, con)
        prev = store.current_calibration(con, sid)
        written = written_checks(prev)
        if not 0 <= index < len(written):
            raise ValueError("no such check")
        removed = written.pop(index)
        ruler = next((CheckResult(**c) for c in json.loads(prev["checks_json"]) if c["name"] == "print_ruler"), None)
        cal, excs = calibrate(s["scale_text"], (s["width_pt"], s["height_pt"]), sheet=s["drawing_number"],
                              page_index=s["page_index"], ruler=ruler, written=written)
        with con:
            store.insert_calibration(con, sid, cal)
            con.execute("""UPDATE exceptions SET state = 'superseded' WHERE document_id = ? AND page_index = ?
                           AND code LIKE 'CAL_%' AND state = 'open'""", (s["document_id"], s["page_index"]))
            store.insert_exceptions(con, s["document_id"], excs)
        k, status, note, checks = self.scale(sid, con)
        return {"status": status, "note": note, "removed": f"{removed.written_mm:g} mm ({removed.reference})"}

    # ---------- the PDF ----------
    def page(self, sid: int):
        with self._lock:
            s = self.sheet(sid)
            if s["document_id"] not in self._docs:
                self._docs[s["document_id"]] = open_verified(s["path"], s["sha256"])
            return s, self._docs[s["document_id"]][s["page_index"]]

    def tile(self, sid: int, level: int, tx: int, ty: int) -> bytes:
        if level not in LEVELS:
            raise ValueError("no such zoom level")
        key = (sid, level, tx, ty)
        with self._lock:
            if key in self._tiles:
                self._tiles.move_to_end(key)
                return self._tiles[key]
            s, page = self.page(sid)
            if sid not in self._dl:
                self._dl[sid] = page.get_displaylist()
            z = 2.0 ** level
            span = TILE / z
            clip = pymupdf.Rect(tx * span, ty * span, (tx + 1) * span, (ty + 1) * span) & pymupdf.Rect(0, 0, s["width_pt"], s["height_pt"])
            if clip.is_empty:
                pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 1, 1), False)
                pix.set_rect(pix.irect, (255, 255, 255))
            else:
                pix = self._dl[sid].get_pixmap(matrix=pymupdf.Matrix(z, z), clip=clip, alpha=False)
            data = pix.tobytes("png")
            self._tiles[key] = data
            while len(self._tiles) > 1500:
                self._tiles.popitem(last=False)
            return data

    def crop(self, sid: int, rect, width_px: int = 360) -> bytes:
        """A small picture of part of a sheet (evidence for a question)."""
        s, page = self.page(sid)
        r = pymupdf.Rect(rect) & pymupdf.Rect(0, 0, s["width_pt"], s["height_pt"])
        z = max(0.5, min(12.0, width_px / max(r.width, 1)))
        with self._lock:
            return page.get_pixmap(matrix=pymupdf.Matrix(z, z), clip=r, alpha=False).tobytes("png")

    # ---------- what is drawn ----------
    def index(self, sid: int) -> SheetIndex:
        """Vectors of a sheet, built once. Other requests for the same sheet wait for the one build."""
        with self._lock:
            if sid in self._index:
                return self._index[sid]
            build = self._building.setdefault(sid, threading.Lock())
        with build:
            with self._lock:
                if sid in self._index:
                    return self._index[sid]
            ix = self._build_index(sid)
            ix.tracer = None
            from .trace import Tracer
            ix.tracer = Tracer(ix)
            ix.tracer.net("solid")                     # warm: the first hover of the trace tool is instant
            with self._lock:
                self._index[sid] = ix
            return ix

    def _build_index(self, sid: int) -> SheetIndex:
        with self._lock:
            s, page = self.page(sid)
            paths = extract_paths(page)
        ix = SheetIndex(paths=paths)
        for i, p in enumerate(paths):
            if p.kind in ("f", "fs") and p.fill_color is not None:
                g = _poly(p)
                if g is not None:
                    ix.fills.append((i, g))
            if p.kind in ("s", "fs"):
                parts = _lines(p)
                if parts:
                    ix.strokes.append((i, MultiLineString(parts)))
        ix.fill_tree = STRtree([g for _, g in ix.fills]) if ix.fills else None
        ix.line_tree = STRtree([g for _, g in ix.strokes]) if ix.strokes else None
        con = self.con()
        ix.words = [{"text": r["text"], "bbox": [r["x0"], r["y0"], r["x1"], r["y1"]], "kind": "text"}
                    for r in con.execute("SELECT * FROM text_spans WHERE sheet_id = ?", (sid,))]
        try:
            from ..shx import glyphs_from_paths, group_words, read_words
            words = group_words(glyphs_from_paths(paths))
            if self.alphabet_path and Path(self.alphabet_path).exists():
                from ..shx import Alphabet
                if self._alphabet is None:
                    self._alphabet = Alphabet.load(Path(self.alphabet_path))
                words = read_words(words, self._alphabet)
            ix.words += [{"text": w.text, "bbox": list(w.bbox), "kind": "stroke text"} for w in words if len(w.glyphs) >= 2]
            ix.single = [{"text": w.text, "bbox": list(w.bbox), "kind": "stroke glyph"} for w in words if len(w.glyphs) == 1]
            text_boxes = [w.bbox for w in words if len(w.glyphs) >= 2]
        except Exception:                                     # no stroke text on this sheet
            text_boxes = []
        # the letters of stroke text are left out of snapping, so a click beside a tag snaps to the wall
        from ..takeoff_measure import Snapper
        letters = set()
        if text_boxes:
            tree = STRtree([sbox(*b).buffer(0.3) for b in text_boxes])
            for i, p in enumerate(paths):
                if p.kind == "s" and all(it.op == "l" for it in p.items):
                    if len(tree.query(sbox(*p.bbox), predicate="within")):
                        letters.add(i)
        ix.letters = letters
        ix.snapper = Snapper([p for i, p in enumerate(paths) if i not in letters])
        return ix

    def _region(self, ix: SheetIndex, i_fill: int):
        """The clicked fill joined with every touching fill of the same colour: the whole wall, not one piece."""
        pi, g = ix.fills[i_fill]
        key = tuple(ix.paths[pi].fill_color)
        if key not in ix.regions:
            same = [f for j, f in ix.fills if tuple(ix.paths[j].fill_color) == key]
            u = unary_union([f.buffer(0.05, join_style=2) for f in same]).buffer(-0.05, join_style=2)
            ix.regions[key] = [x for x in getattr(u, "geoms", [u]) if x.geom_type == "Polygon"]
        c = g.representative_point()
        return next((r for r in ix.regions[key] if r.buffer(0.01).contains(c)), g)

    def pick(self, sid: int, x: float, y: float, tol: float, single: bool = False) -> dict | None:
        """What is under a click: a fill (whole region), else a line, else a text."""
        ix = self.index(sid)
        pt = Point(x, y)
        if ix.fill_tree is not None:
            hits = [int(i) for i in ix.fill_tree.query(pt, predicate="intersects")]
            # the smallest fill under the click that is not a page-sized background
            hits = [i for i in hits if ix.fills[i][1].area < 0.25 * (self.sheet(sid)["width_pt"] * self.sheet(sid)["height_pt"])]
            if hits:
                i = min(hits, key=lambda j: ix.fills[j][1].area)
                reg = ix.fills[i][1] if single else self._region(ix, i)
                p = ix.paths[ix.fills[i][0]]
                return {"what": "fill", "style": style_of(p), "rings": rings_of(reg), "bbox": list(reg.bounds),
                        "pieces": sum(1 for j, f in ix.fills if tuple(ix.paths[j].fill_color) == tuple(p.fill_color)
                                      and reg.buffer(0.1).contains(f.representative_point()))}
        if ix.line_tree is not None:
            near = [int(i) for i in ix.line_tree.query(pt.buffer(tol))]
            if near:
                i = min(near, key=lambda j: ix.strokes[j][1].distance(pt))
                if ix.strokes[i][1].distance(pt) <= tol:
                    p = ix.paths[ix.strokes[i][0]]
                    return {"what": "line", "style": style_of(p), "lines": _chains(_lines(p)),
                            "bbox": list(ix.strokes[i][1].bounds)}
        for w in ix.words:
            b = w["bbox"]
            if b[0] - tol <= x <= b[2] + tol and b[1] - tol <= y <= b[3] + tol:
                return {"what": "text", "text": w["text"], "kind": w["kind"], "bbox": b}
        return None

    def box(self, sid: int, rect) -> dict:
        """Everything fully inside a box."""
        ix = self.index(sid)
        b = sbox(*rect)
        fills = [ix.fills[int(i)] for i in (ix.fill_tree.query(b, predicate="contains") if ix.fill_tree is not None else [])]
        lines = [ix.strokes[int(i)] for i in (ix.line_tree.query(b, predicate="contains") if ix.line_tree is not None else [])]
        words = [w for w in ix.words if rect[0] <= w["bbox"][0] and w["bbox"][2] <= rect[2] and rect[1] <= w["bbox"][1] and w["bbox"][3] <= rect[3]]
        return {"fills": len(fills), "lines": len(lines), "texts": len(words),
                "rings": [r for _, g in fills[:400] for r in rings_of(g)],
                "lines_drawn": [c for _, g in lines[:1500] for c in [list(map(list, l.coords)) for l in g.geoms]],
                "words": [w["text"] for w in words if w["text"].strip("?")][:60]}

    def similar(self, sid: int, style: dict) -> dict:
        """Everything on the sheet drawn in the same style (fill colour, or line colour, width and dashes)."""
        ix = self.index(sid)
        if style["kind"] == "fill":
            regs = []
            for i, (pi, g) in enumerate(ix.fills):
                if style_of(ix.paths[pi])["fill"] == style["fill"]:
                    regs.append(self._region(ix, i))
            uniq = []
            for r in regs:
                if not any(r.equals(u) for u in uniq):
                    uniq.append(r)
            keep, left_out = [], {"title block": 0, "legend": 0}
            for r in uniq:
                why = self._not_drawing(sid, r.bounds)
                if why:
                    left_out[why] += 1
                else:
                    keep.append(r)
            return {"what": "fill", "count": len(keep), "left_out": {k: v for k, v in left_out.items() if v},
                    "regions": [{"rings": rings_of(r), "bbox": list(r.bounds)} for r in keep]}
        lines = [ix.strokes[k] for k in range(len(ix.strokes))
                 if {**style_of(ix.paths[ix.strokes[k][0]]), "kind": "line"} == {**style, "kind": "line"}]
        return {"what": "line", "count": len(lines),
                "lines": [c for _, g in lines[:3000] for c in [list(map(list, l.coords)) for l in g.geoms]]}

    def _not_drawing(self, sid: int, b) -> str | None:
        """A shape in the title block, or a legend sample (a 'DENOTES ...' line beside it), is not part of the drawing."""
        s = self.sheet(sid)
        if b[0] > 0.85 * s["width_pt"]:
            return "title block"
        ix = self.index(sid)
        for w in ix.words:
            t = (w["text"] or "").upper()
            if t.startswith("DENOTE") or t == "LEGEND":
                wb = w["bbox"]
                if 0 <= wb[0] - b[2] <= 40 and abs((wb[1] + wb[3]) / 2 - (b[1] + b[3]) / 2) <= 12:
                    return "legend"
        return None

    def tracer(self, sid: int):
        from .trace import Tracer
        ix = self.index(sid)
        if ix.tracer is None:
            ix.tracer = Tracer(ix)
        return ix.tracer

    def trace(self, sid: int, x: float, y: float, key: str = "solid") -> dict:
        s = self.sheet(sid)
        return self.tracer(sid).trace_inside(x, y, key, s["width_pt"] * s["height_pt"])

    def line_styles(self, sid: int) -> list[dict]:
        from .trace import line_styles
        return [{"key": "solid", "label": "all solid lines", "count": None}] + line_styles(self.index(sid))[:10]

    def similar_shapes(self, sid: int, rings: list[dict], key: str = "solid", tol: float = 0.02) -> dict:
        """Closed shapes on the sheet with the same size as a traced one (same area and sides within 2%)."""
        from shapely.geometry import Polygon
        g = Polygon(rings[0]["outer"], rings[0]["holes"])
        w, h = g.bounds[2] - g.bounds[0], g.bounds[3] - g.bounds[1]
        net = self.tracer(sid).net(key)
        out, left_out = [], {}
        for f in net["faces"]:
            fw, fh = f.bounds[2] - f.bounds[0], f.bounds[3] - f.bounds[1]
            if abs(f.area - g.area) <= tol * g.area and sorted([fw, fh]) == sorted([fw, fh]) and \
                    abs(min(fw, fh) - min(w, h)) <= tol * min(w, h) + 0.2 and abs(max(fw, fh) - max(w, h)) <= tol * max(w, h) + 0.2:
                why = self._not_drawing(sid, f.bounds) or self._tag_bubble(sid, f)
                if why:
                    left_out[why] = left_out.get(why, 0) + 1
                    continue
                out.append({"rings": rings_of(f), "bbox": list(f.bounds), "same": f.equals_exact(g, 0.05)})
        return {"shapes": out, "left_out": left_out}

    def _tag_bubble(self, sid: int, f) -> str | None:
        """A small closed shape round a word (a column tag circle, a slab-thickness hexagon) is a label, not concrete."""
        from shapely.geometry import box as sbox
        for w in self.index(sid).words:
            b = w["bbox"]
            wb = sbox(*b)
            if f.contains(wb.centroid) and wb.area > 0.08 * f.area:
                return "labels (tag circles and hexagons)"
        return None

    def nearby_tags(self, sid: int, bbox, reach: float = 25.0) -> list[dict]:
        """Readable words near a selection, nearest first (to pre-fill a name or a thickness)."""
        ix = self.index(sid)
        x0, y0, x1, y1 = bbox
        out = []
        for w in ix.words:
            t = (w["text"] or "").strip()
            if not t or "?" in t:
                continue
            b = w["bbox"]
            dx = max(x0 - b[2], b[0] - x1, 0)
            dy = max(y0 - b[3], b[1] - y1, 0)
            d = math.hypot(dx, dy)
            if d <= reach:
                out.append({**w, "dist": round(d, 2)})
        return sorted(out, key=lambda w: w["dist"])

    def snap(self, sid: int, x: float, y: float, r: float):
        hit = self.index(sid).snapper.snap(x, y, r)
        return {"x": hit[0], "y": hit[1], "kind": hit[2]} if hit else {"kind": None}
