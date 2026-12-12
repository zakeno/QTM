"""Find structural elements on the drawings without being told where they are.

This is the start of the element register: the program reads the drawing
register, works out which plan shows which level, and finds the wall cores on
each plan from the drawn wall fill alone. Nothing here comes from a trial file.

Steps
1. Plans and levels: slab general arrangement plans are recognised by title
   ("LEVEL 1 SLAB GENERAL ARRANGEMENT PLAN"). A slab plan shows the walls
   that hold that slab up, i.e. the lift of walls ending at that level.
2. Wall fill: the fill colour that covers most of the drawing area, other than
   black or white, is taken as the wall hatch. The title block is left out.
3. Cores: a ring of wall fill around an empty space of shaft size is a core.
   The same core on different levels is matched by the position of its shaft
   (all plans of a set share one layout).
"""
from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field

from shapely.geometry import Polygon

from . import store
from .geometry import CoreMeasure, fill_region, measure_core
from .pdf_source import PT_TO_MM, extract_paths, open_verified
from .scale import parse_scale

_PLAN_RE = re.compile(r"^(?P<level>.+?) SLAB GENERAL ARRANGEMENT PLAN$")
_LEVEL_ORDER = [(re.compile(r"^(FOOTING|BASEMENT|PIT)"), 0), (re.compile(r"^GROUND"), 10),
                (re.compile(r"^LEVEL (\d+)"), 20), (re.compile(r"^ROOF TERRACE"), 900), (re.compile(r"^ROOF"), 950)]

SHAFT_MIN_M2, SHAFT_MAX_M2 = 1.0, 40.0      # an enclosed space this size inside wall fill is a shaft
SAME_CORE_MM = 300                          # shafts this close on different plans are the same core


def level_rank(level: str) -> float | None:
    for rx, base in _LEVEL_ORDER:
        m = rx.match(level)
        if m:
            return base + (int(m.group(1)) if m.groups() and m.group(1) and m.group(1).isdigit() else 0)
    return None


def short_level(level: str) -> str:
    """GROUND FLOOR -> GF, LEVEL 3 -> L3, ROOF TERRACE -> RT, ROOF -> ROOF."""
    if level.startswith("GROUND"):
        return "GF"
    m = re.match(r"LEVEL (\d+)", level)
    if m:
        return f"L{m.group(1)}"
    return {"ROOF TERRACE": "RT"}.get(level, level)


@dataclass
class PlanLevel:
    level: str            # as titled, e.g. "LEVEL 1"
    short: str            # e.g. "L1"
    rank: float
    sheet: str
    lift: str = ""        # the lift of walls this plan shows (the one ending at this level)


def slab_plans(con: sqlite3.Connection, role: str = "structural") -> list[PlanLevel]:
    """Slab GA plans in level order, each with the lift of walls it shows."""
    rows = con.execute("""SELECT s.drawing_number, s.title FROM sheets s JOIN documents d ON d.id = s.document_id
                          WHERE d.role = ? AND s.drawing_number IS NOT NULL""", (role,)).fetchall()
    out = []
    for r in rows:
        m = _PLAN_RE.match((r["title"] or "").strip().upper())
        if not m:
            continue
        lvl = m.group("level").strip()
        rank = level_rank(lvl)
        if rank is not None:
            out.append(PlanLevel(lvl, short_level(lvl), rank, r["drawing_number"]))
    out.sort(key=lambda p: p.rank)
    for i, p in enumerate(out):     # walls under slab N run from the level below up to N
        p.lift = "PIT" if i == 0 else out[i - 1].short
    return out


def wall_fill_colour(paths, zone) -> tuple[float, ...] | None:
    """The fill colour covering most of the drawing area, apart from black and white."""
    from shapely.geometry import box
    from .geometry import path_polygons
    z = box(*zone)
    area: dict[tuple, float] = defaultdict(float)
    for p in paths:
        if "f" not in p.kind or not p.fill_color:
            continue
        c = tuple(round(x, 3) for x in p.fill_color)
        if all(x < 0.05 for x in c) or all(x > 0.95 for x in c):
            continue
        if not z.contains(box(*p.bbox)):
            continue
        area[c] += sum(q.area for q in path_polygons(p))
    return max(area, key=area.get) if area else None


@dataclass
class FoundCore:
    sheet: str
    level: str
    lift: str
    shaft_centre_mm: tuple[float, float]     # sheet position, mm at drawing scale
    measure: CoreMeasure
    mm_per_pt: float
    seed_pt: tuple[float, float]
    bounds_pt: tuple[float, float, float, float]
    outline_pt: list | None = None           # rings of the wall fill (outside first), for showing it

    @property
    def inner_mm(self):
        return (self.measure.inner_w * self.mm_per_pt, self.measure.inner_h * self.mm_per_pt)

    @property
    def outer_mm(self):
        return (self.measure.outer_w * self.mm_per_pt, self.measure.outer_h * self.mm_per_pt)


def find_cores_on_sheet(con: sqlite3.Connection, plan: PlanLevel, docs: dict) -> list[FoundCore]:
    row = store.find_sheet(con, plan.sheet)
    ratio = parse_scale(row["scale_text"]).ratio
    if ratio is None:
        return []
    k = ratio * PT_TO_MM
    if row["document_id"] not in docs:
        d = store.document_of(con, row)
        docs[row["document_id"]] = open_verified(d["path"], d["sha256"])
    paths = extract_paths(docs[row["document_id"]][row["page_index"]])
    # drawing area: the sheet left of the title block strip (title blocks sit on the right of these A1 sheets)
    zone = (0.0, 0.0, row["width_pt"] * 0.85, row["height_pt"])
    colour = wall_fill_colour(paths, zone)
    if colour is None:
        return []
    region = fill_region(paths, colour, zone)
    out = []
    for g in getattr(region, "geoms", [region]):
        if not isinstance(g, Polygon):
            continue
        for ring in g.interiors:
            hole = Polygon(ring)
            a_m2 = hole.area * k * k / 1e6
            if not SHAFT_MIN_M2 <= a_m2 <= SHAFT_MAX_M2:
                continue
            seed = hole.representative_point()
            try:
                cm = measure_core(g, (seed.x, seed.y))
            except StopIteration:
                continue
            c = hole.centroid
            out.append(FoundCore(plan.sheet, plan.short, plan.lift, (c.x * k, c.y * k), cm, k,
                                 (seed.x, seed.y), g.bounds,
                                 [list(g.exterior.coords)] + [list(r.coords) for r in g.interiors]))
    return out


@dataclass
class CoreRecord:
    """One core followed through every plan it appears on."""
    id: str
    levels: list[FoundCore] = field(default_factory=list)

    @property
    def shaft_mm(self):
        return self.levels[0].inner_mm


def find_cores(con: sqlite3.Connection) -> tuple[list[PlanLevel], list[CoreRecord]]:
    plans = slab_plans(con)
    docs: dict = {}
    cores: list[CoreRecord] = []
    for plan in plans:
        for fc in find_cores_on_sheet(con, plan, docs):
            match = next((c for c in cores
                          if abs(c.levels[-1].shaft_centre_mm[0] - fc.shaft_centre_mm[0]) <= SAME_CORE_MM
                          and abs(c.levels[-1].shaft_centre_mm[1] - fc.shaft_centre_mm[1]) <= SAME_CORE_MM), None)
            if match is None:
                match = CoreRecord(f"CORE-{len(cores) + 1}")
                cores.append(match)
            match.levels.append(fc)
    return plans, cores


WALL_TAG_RE = re.compile(r"^[A-Z]{1,3}\d{1,3}[A-Z]?$")       # CW1, W12, SW3A


@dataclass
class FaceNames:
    names: dict[str, str]                     # face (top/bottom/left/right) -> wall mark
    unread: dict[str, str]                    # face -> partly read tag text (e.g. "CW?")
    missing: list[str]                        # faces with no tag found


def name_faces(inner: tuple[float, float, float, float], outer: tuple[float, float, float, float], words,
               reach_pt: float = 12.0) -> FaceNames:
    """Wall marks of a core's four faces from the tags written beside each wall.

    Structural plans write each wall's mark next to that wall, usually inside the shaft and
    turned to run along it (CW3 and CW4 read up the page on the side walls); sometimes it sits
    just outside. A tag belongs to the wall it is closest to, if it lies along that wall's
    length, within reach_pt of it, and runs the same way (horizontal tags for top/bottom walls,
    turned tags for left/right). A tag inside the shaft wins over one outside."""
    ix0, iy0, ix1, iy1 = inner
    ox0, oy0, ox1, oy1 = outer
    mid = {"top": (oy0 + iy0) / 2, "bottom": (iy1 + oy1) / 2, "left": (ox0 + ix0) / 2, "right": (ix1 + ox1) / 2}
    best: dict[str, tuple[int, float, str]] = {}
    for w in words:
        cx, cy = w.centre
        text = w.text
        if not (WALL_TAG_RE.match(text) or (len(text) >= 2 and "?" in text and text[0].isalpha())):
            continue
        inside = ix0 < cx < ix1 and iy0 < cy < iy1
        for face in ("top", "bottom", "left", "right"):
            horiz = face in ("top", "bottom")
            if (w.orientation == "h") != horiz:
                continue
            along_ok = (ox0 <= cx <= ox1) if horiz else (oy0 <= cy <= oy1)
            d = abs((cy if horiz else cx) - mid[face])
            if not along_ok or d > (abs(mid[face] - ((iy0 + iy1) / 2 if horiz else (ix0 + ix1) / 2)) if inside
                                    else reach_pt):
                continue
            if inside:
                # inside the shaft: the nearest wall only
                dists = {"top": cy - iy0, "bottom": iy1 - cy, "left": cx - ix0, "right": ix1 - cx}
                if min(dists, key=dists.get) != face:
                    continue
            rank = (0 if inside else 1, d, text)
            if face not in best or rank < best[face]:
                best[face] = rank
    names = {f: t for f, (_, _, t) in best.items() if "?" not in t}
    unread = {f: t for f, (_, _, t) in best.items() if "?" in t}
    missing = [f for f in ("top", "bottom", "left", "right") if f not in best]
    return FaceNames(names, unread, missing)


def sheet_words(con: sqlite3.Connection, sheet: str, docs: dict, zone_frac: float = 0.85):
    """Stroke-text words of one sheet's drawing area (not yet read)."""
    from .shx import glyphs_from_paths, group_words
    row = store.find_sheet(con, sheet)
    if row["document_id"] not in docs:
        d = store.document_of(con, row)
        docs[row["document_id"]] = open_verified(d["path"], d["sha256"])
    paths = extract_paths(docs[row["document_id"]][row["page_index"]])
    return group_words(glyphs_from_paths(paths, (0.0, 0.0, row["width_pt"] * zone_frac, row["height_pt"])))


def learn_alphabet(con: sqlite3.Connection, sheets: list[str], alphabet_path=None):
    """Learn (or extend) the stroke-letter alphabet from these sheets and save it."""
    from pathlib import Path
    from .shx import Alphabet, learn
    alphabet = Alphabet.load(Path(alphabet_path)) if alphabet_path else Alphabet()
    docs: dict = {}
    words = [w for s in sheets for w in sheet_words(con, s, docs) if len(w.glyphs) >= 2]
    learn(words, alphabet)
    if alphabet_path:
        alphabet.save(Path(alphabet_path))
    return alphabet


def core_face_names(con: sqlite3.Connection, core: CoreRecord, alphabet) -> dict[str, FaceNames]:
    """Face names of a core on every plan it appears on, read from that plan's tags."""
    from .shx import read_words
    docs: dict = {}
    out = {}
    for fc in core.levels:
        words = read_words(sheet_words(con, fc.sheet, docs), alphabet)
        out[fc.sheet] = name_faces(fc.measure.inner, fc.measure.outer, words)
    return out


@dataclass
class ElevationSheet:
    sheet: str
    walls: dict[str, tuple[float, float]]       # mark -> x range of its elevation (pt)
    title_y: float                              # elevations are drawn above their titles
    title_words: dict[str, tuple[float, float, float, float]]


def find_elevations(con: sqlite3.Connection, marks: list[str], alphabet, role: str = "structural",
                    title_scale: float = 1.3) -> ElevationSheet | None:
    """The sheet that draws an elevation of each wall in marks, and where each one is.

    Elevation sheets are found by title ("WALL ELEVATIONS ..."). On the sheet, each elevation
    has a title under it that starts with the wall mark in larger text than the notes
    ("CW1 200 THK UNO"). Each wall's elevation is taken as the band of the sheet nearer its
    title than any other title, above the titles."""
    from .shx import read_words
    rows = con.execute("""SELECT s.drawing_number FROM sheets s JOIN documents d ON d.id = s.document_id
                          WHERE d.role = ? AND upper(s.title) LIKE '%ELEVATION%'""", (role,)).fetchall()
    docs: dict = {}
    for r in rows:
        words = read_words(sheet_words(con, r["drawing_number"], docs), alphabet)
        heights = sorted(w.height for w in words if len(w.glyphs) >= 2)
        if not heights:
            continue
        note_h = heights[len(heights) // 2]
        titles = {}
        for w in words:
            if w.orientation == "h" and w.text in marks and w.height >= title_scale * note_h:
                titles.setdefault(w.text, w.bbox)
        if set(titles) != set(marks):
            continue
        # the whole title line ("CW1 200 THK UNO"), so its centre is the elevation's centre
        line = [w for w in words if w.orientation == "h" and len(w.glyphs) >= 2]
        for m, b in titles.items():
            x0, y0, x1, y1 = b
            grown = True
            while grown:
                grown = False
                for w in line:
                    wb = w.bbox
                    if abs(wb[1] - y0) < 1 and abs(wb[3] - y1) < 1 and 0 <= wb[0] - x1 <= 2 * (y1 - y0):
                        x1, grown = wb[2], True
            titles[m] = (x0, y0, x1, y1)
        order = sorted(titles, key=lambda m: titles[m][0])
        centres = [(titles[m][0] + titles[m][2]) / 2 for m in order]
        walls = {}
        for i, m in enumerate(order):
            left = (centres[i - 1] + centres[i]) / 2 if i else centres[i] - (centres[1] - centres[0]) / 2
            right = (centres[i] + centres[i + 1]) / 2 if i + 1 < len(order) else \
                centres[i] + (centres[i] - centres[i - 1]) / 2
            walls[m] = (left, right)
        return ElevationSheet(r["drawing_number"], walls, min(b[1] for b in titles.values()), titles)
    return None
