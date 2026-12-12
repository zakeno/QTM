"""Write a lift core trial file from the drawings alone.

The operator should not have to do the takeoff reading. This module reads the
drawing set and writes the same trial file that was written by hand before:

- structural slab plans and their levels (titles), the lift core on each plan
  (wall fill) and the mark of each wall (stroke-text tags beside the walls);
- the wall elevation sheet and where each wall's elevation is (stroke-text titles);
- written sizes and levels from the architectural lift details sheet (real text):
  the inner shaft, the wall thickness, the floor RLs, the lift pit RL and the
  height from the roof to the underside of the lift lid;
- tails and extensions of the core walls from the plans, each matched to a written
  dimension on the architectural concrete setout plan of that level where there is one;
- the core's position on the architectural setout plans (for the SSL reader), from
  where the shaft dimensions are written.

Everything it cannot read for certain becomes a question for the operator (an
"operator" value, Provisional until answered), with the sheets to look at. Written
dimensions win over scaled ones; a scaled value is only used, Provisional, when no
written one is found.
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from . import store
from .discover import (CoreRecord, ElevationSheet, core_face_names, find_cores, find_elevations, level_rank,
                       sheet_words, short_level)
from .pdf_source import extract_spans, open_verified

_NUM_RE = re.compile(r"^\d{1,2},\d{3}$|^\d{2,4}$")
_RL_RE = re.compile(r"^(?:FFL|RL|SSL)?\s*\+(\d{2})[,.](\d{3})$")
_SETOUT_RE = re.compile(r"(GROUND FLOOR|LEVEL \d+|ROOF TERRACE|ROOF) CONCRETE SETOUT PLAN")

WRITTEN_TOL_MM = 25            # a written dimension matches a scaled one within this (or 1.5%)


def _mm(text: str) -> float | None:
    t = text.strip()
    if not _NUM_RE.match(t):
        return None
    return float(t.replace(",", ""))


def _close(written: float, scaled: float) -> bool:
    return abs(written - scaled) <= max(WRITTEN_TOL_MM, 0.015 * scaled)


@dataclass
class TextSheet:
    sheet: str
    spans: list
    width: float
    height: float

    def numbers(self, zone=None, frac: float = 0.85):
        out = []
        for s in self.spans:
            x0, y0, x1, y1 = s.bbox
            if x0 > self.width * frac:
                continue
            if zone and not (zone[0] <= x0 and x1 <= zone[2] and zone[1] <= y0 and y1 <= zone[3]):
                continue
            v = _mm(s.text)
            if v is not None:
                out.append((v, s))
        return out


def _text_sheet(con, sheet: str, docs: dict) -> TextSheet:
    row = store.find_sheet(con, sheet)
    if row["document_id"] not in docs:
        d = store.document_of(con, row)
        docs[row["document_id"]] = open_verified(d["path"], d["sha256"])
    return TextSheet(sheet, extract_spans(docs[row["document_id"]][row["page_index"]]), row["width_pt"],
                     row["height_pt"])


def _sheets_titled(con, pattern: str, role: str) -> list[sqlite3.Row]:
    return con.execute("""SELECT s.drawing_number, s.title FROM sheets s JOIN documents d ON d.id = s.document_id
                          WHERE d.role = ? AND upper(s.title) LIKE ? ORDER BY s.drawing_number""",
                       (role, pattern)).fetchall()


@dataclass
class Finding:
    """One thing the program read, for the report shown to the operator."""
    what: str
    value: str
    where: str
    status: str = "read"          # read | scaled | question


@dataclass
class Generated:
    spec: dict
    findings: list[Finding] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)


def _written_pair(ts: TextSheet, scaled_x: float, scaled_y: float, label: str = "SHAFT"):
    """The written shaft sizes: a horizontal dimension matching the scaled width and a turned one
    matching the scaled depth, each next to a label containing `label` (e.g. 'INNER SHAFT')."""
    labels = [s for s in ts.spans if label in s.text.upper()]
    best = {}
    for v, s in ts.numbers():
        x0, y0, x1, y1 = s.bbox
        turned = (y1 - y0) > (x1 - x0)
        near = any(abs((l.bbox[0] + l.bbox[2]) / 2 - (x0 + x1) / 2) < 40 and abs((l.bbox[1] + l.bbox[3]) / 2 -
                   (y0 + y1) / 2) < 40 for l in labels)
        if not near:
            continue
        key = "y" if turned else "x"
        target = scaled_y if turned else scaled_x
        if _close(v, target):
            best.setdefault(key, set()).add((v, s.text))
    return best


def _level_rls(ts: TextSheet, levels: list[str]) -> dict[str, tuple[float, str]]:
    """RL text written just above each level name (e.g. '+48,355' over '1 LEVEL 1')."""
    out = {}
    for lvl in levels:
        names = [s for s in ts.spans if re.sub(r"^\d+\s+", "", s.text.strip().upper()) == lvl]
        for n in names:
            for s in ts.spans:
                m = _RL_RE.match(s.text.strip())
                if not m:
                    continue
                if abs(s.bbox[2] - n.bbox[2]) < 6 and -2 <= n.bbox[1] - s.bbox[3] < 6:
                    out.setdefault(lvl, (float(f"{m.group(1)}.{m.group(2)}"), s.text.strip()))
    return out


def _pit_rl(ts: TextSheet):
    for n in ts.spans:
        if " ".join(n.text.split()).upper() == "LIFT PIT":
            for s in ts.spans:
                m = _RL_RE.match(s.text.strip())
                if m and abs(s.bbox[0] - n.bbox[0]) < 6 and -2 <= s.bbox[1] - n.bbox[3] < 6:
                    return float(f"{m.group(1)}.{m.group(2)}"), s.text.strip()
    return None


def _lid_above_roof(ts: TextSheet, roof_text: str):
    """The dimension written just above the roof level in the storey-height chain (the
    '3,000' column): roof FFL to the underside of the lift lid."""
    roof = next((s for s in ts.spans if s.text.strip() == roof_text), None)
    chain = [s for v, s in ts.numbers() if v == 3000]
    if roof is None or not chain:
        return None
    xs = sorted(round((s.bbox[0] + s.bbox[2]) / 2) for s in chain)
    col = max(set(xs), key=xs.count)
    above = [(v, s) for v, s in ts.numbers() if abs((s.bbox[0] + s.bbox[2]) / 2 - col) < 3
             and s.bbox[3] <= roof.bbox[3] + 2 and roof.bbox[1] - s.bbox[3] < 60]
    if not above:
        return None
    v, s = max(above, key=lambda t: t[1].bbox[3])
    return v, s.text.strip()


def _core_on_setout(ts: TextSheet, inner_x_text: str, inner_y_text: str):
    """The core's position on an architectural setout plan: where the written shaft width
    (horizontal) and depth (turned) dimensions meet."""
    xs = [s for s in ts.spans if s.text.strip() == inner_x_text and (s.bbox[2] - s.bbox[0]) > (s.bbox[3] - s.bbox[1])]
    ys = [s for s in ts.spans if s.text.strip() == inner_y_text and (s.bbox[3] - s.bbox[1]) > (s.bbox[2] - s.bbox[0])]
    best = None
    for a in xs:
        for b in ys:
            cx, cy = (a.bbox[0] + a.bbox[2]) / 2, (b.bbox[1] + b.bbox[3]) / 2
            d = abs(b.bbox[0] - cx) + abs(a.bbox[1] - cy)
            if d < 120 and (best is None or d < best[0]):
                best = (d, (round(cx), round(cy)))
    return best[1] if best else None


def generate(con: sqlite3.Connection, alphabet, checkpoint=None) -> Generated:
    """Write the trial from the drawings. checkpoint(stage, payload) is called after each stage
    (cores, faces, values, pieces, openings) so an operator can watch the run; it may return
    a correction that the rest of the run uses: {"core": id}, {"faces": {face: mark}} or
    {"openings": [{"wall", "lift", "count", "operator"}]}. Values are corrected as answers."""
    g = Generated({})
    stop = checkpoint or (lambda stage, payload: None)
    f, q = g.findings.append, g.questions.append

    # 1. the lift core on the structural plans
    plans, cores = find_cores(con)
    core: CoreRecord = max(cores, key=lambda c: len(c.levels))
    fix = stop("cores", {"plans": plans, "cores": cores, "core": core}) or {}
    if fix.get("core"):
        core = next(c for c in cores if c.id == fix["core"])
    f(Finding("structural slab plans", ", ".join(f"{p.sheet} {p.short}" for p in plans), "sheet titles"))
    ins = [lv.inner_mm for lv in core.levels]
    f(Finding("lift core", f"{core.id} on {len(core.levels)} plans, shaft {ins[0][0]:.0f} x {ins[0][1]:.0f} (scaled)",
              ", ".join(lv.sheet for lv in core.levels), "scaled"))
    others = [c for c in cores if c is not core]
    if others:
        f(Finding("other cores not taken off", "; ".join(f"{c.id} on {', '.join(l.sheet for l in c.levels)}"
                                                       for c in others), "wall fill", "question"))
    names = core_face_names(con, core, alphabet)
    votes: dict[str, dict[str, int]] = {}
    for fn in names.values():
        for face, mark in fn.names.items():
            votes.setdefault(face, {}).setdefault(mark, 0)
            votes[face][mark] += 1
    faces = {face: max(v, key=v.get) for face, v in votes.items()}
    fix = stop("faces", {"core": core, "faces": dict(faces), "votes": votes, "per_sheet": names}) or {}
    if fix.get("faces"):
        faces = {**faces, **fix["faces"]}
    for face in ("top", "bottom", "left", "right"):
        if face not in faces:
            q(f"Which wall is the {face} face of the lift core? (S6.xx plans, beside the shaft)")
        elif len(votes[face]) > 1:
            q(f"The {face} wall is tagged {sorted(votes[face])} on different plans. Which is right?")
    f(Finding("wall marks", ", ".join(f"{k} {v}" for k, v in faces.items()), "tags beside the walls on every plan"))
    marks = [faces[k] for k in ("top", "bottom", "left", "right") if k in faces]

    # 2. the lift details sheet: written sizes and levels
    docs: dict = {}
    lift_rows = _sheets_titled(con, "%LIFT DETAILS%", "architectural")
    det = _text_sheet(con, lift_rows[0]["drawing_number"], docs) if lift_rows else None
    k0 = core.levels[0]
    thk_scaled = sum(k0.measure.thickness_pt.values()) / 4 * k0.mm_per_pt
    values: dict[str, dict] = {}

    def text_value(name, sheet, text, mm, note, unit="m", look=None):
        values[name] = {"value": round(mm / 1000, 3) if unit == "m" else mm, "unit": unit, "sheet": sheet,
                        "kind": "text", "text": text, "note": note, "look": look or [sheet]}

    def vector_value(name, sheet, mm, note, look=None):
        values[name] = {"value": round(mm / 1000, 3), "unit": "m", "sheet": sheet, "kind": "vector",
                        "note": note, "look": look or [sheet]}

    def question(name, value, unit, note, look, keywords=()):
        values[name] = {"value": value, "unit": unit, "sheet": "OPERATOR", "kind": "operator", "note": note,
                        "look": list(look), "keywords": list(keywords)}

    if det:
        pair = _written_pair(det, *ins[0])
        for key, name in (("x", "inner_x"), ("y", "inner_y")):
            got = pair.get(key, set())
            if len(got) == 1:
                v, t = next(iter(got))
                text_value(name, det.sheet, t, v, "INNER SHAFT, written")
                f(Finding(name, t, det.sheet))
            else:
                vector_value(name, k0.sheet, ins[0][0 if key == "x" else 1], "scaled from the plan")
                q(f"{name}: no single written shaft size near 'INNER SHAFT' on {det.sheet}; "
                  f"scaled {ins[0][0 if key == 'x' else 1]:.0f} mm on {k0.sheet}.")
        # wall thickness: the dimensions either side of the written shaft width, in the same chain
        ix = values.get("inner_x", {}).get("text")
        anchors = [s for s in det.spans if ix and s.text.strip() == ix]
        thk = {(v, s.text) for v, s in det.numbers() if _close(v, thk_scaled) and v < 1000
               and (s.bbox[2] - s.bbox[0]) > (s.bbox[3] - s.bbox[1])
               and any(abs(s.bbox[1] - a.bbox[1]) < 2 and abs(s.bbox[3] - a.bbox[3]) < 2
                       and abs(s.bbox[0] - a.bbox[0]) < 120 for a in anchors)}
        if len(thk) == 1:
            v, t = next(iter(thk))
            text_value("wall_thk", det.sheet, t, v, "wall thickness written beside the shaft")
            f(Finding("wall_thk", t, det.sheet))
        else:
            vector_value("wall_thk", k0.sheet, thk_scaled, "scaled from the plan")
            q(f"wall_thk: written thickness not found on {det.sheet}; scaled {thk_scaled:.0f} mm.")
    # floor levels
    level_names = [p.level for p in plans]
    rls = _level_rls(det, level_names) if det else {}
    rl_names = {}
    for p in plans:
        name = f"rl_{p.short.lower()}"
        rl_names[p.short] = name
        if p.level in rls:
            v, t = rls[p.level]
            values[name] = {"value": v, "unit": "m", "sheet": det.sheet, "kind": "text", "text": t,
                            "note": f"{p.level} level in the lift section", "look": [det.sheet]}
            f(Finding(name, t, det.sheet))
        else:
            question(name, 0.0, "m", f"RL of {p.level} not found in the lift section", [det.sheet if det else ""])
            q(f"What is the RL of {p.level}? (lift section on {det.sheet if det else 'the lift details sheet'})")
    pit = _pit_rl(det) if det else None
    if pit:
        values["rl_pit"] = {"value": pit[0], "unit": "m", "sheet": det.sheet, "kind": "text", "text": pit[1],
                            "note": "lift pit RL; base of the walls", "look": [det.sheet]}
        f(Finding("rl_pit", pit[1], det.sheet))
    else:
        question("rl_pit", 0.0, "m", "lift pit RL", [det.sheet if det else ""])
        q("What is the lift pit RL?")
    top_plan = plans[-1]
    lid = _lid_above_roof(det, rls[top_plan.level][1]) if det and top_plan.level in rls else None
    if lid:
        text_value("lid_underside_above_roof", det.sheet, lid[1], lid[0],
                   "storey-height chain in the lift section: top floor to the underside of the lift lid")
        f(Finding("lid_underside_above_roof", lid[1], det.sheet))

    stop("values", {"values": values})

    # 3. lifts: walls under each slab plan; the walls on the top plan run on up to the lift lid
    lifts = []
    for i, p in enumerate(plans):
        base = "rl_pit" if i == 0 else rl_names[plans[i - 1].short]
        name = p.lift if p.lift else "PIT"
        if i + 1 == len(plans) and lid:
            continue
        lifts.append({"name": name, "base": base, "top": rl_names[p.short],
                      "slab_above": f"slab_{p.short.lower()}", "grade": "grade_low"})
    if lid:
        lifts.append({"name": f"{plans[-1].lift}-TOP", "base": rl_names[plans[-2].short],
                      "top": f"{rl_names[top_plan.short]} + lid_underside_above_roof", "slab_above": None,
                      "grade": "grade_low"})
    lift_of_sheet = {p.sheet: (lifts[i]["name"] if i < len(lifts) else lifts[-1]["name"]) for i, p in enumerate(plans)}

    # slab thickness above each lift: a thickness tag beside the core, else the plan's general note
    for p in plans:
        if lid and p is top_plan:
            continue
        tag, note_v = _slab_thickness(con, p.sheet, core, alphabet)
        val = note_v or tag
        how = "; ".join(x for x in (f"general note on {p.sheet}: internal slabs {note_v:g} thick" if note_v else "",
                                    f"a thickness tag {tag:g} is written near the core" if tag else "") if x) \
            or "no slab thickness found"
        question(f"slab_{p.short.lower()}", round((val or 0) / 1000, 3), "m",
                 f"{how}; please confirm the slab thickness at the lift core", [p.sheet], ["SLAB", "THICK"])
        f(Finding(f"slab_{p.short.lower()}", f"{val:g}" if val else "?", p.sheet, "question"))

    # 4. tails and extensions
    pieces = [{"mark": faces.get("top", "?"), "length": "inner_x", "thk": "wall_thk"},
              {"mark": faces.get("bottom", "?"), "length": "inner_x + 2*wall_thk", "thk": "wall_thk"},
              {"mark": faces.get("left", "?"), "length": "inner_y + wall_thk", "thk": "wall_thk"},
              {"mark": faces.get("right", "?"), "length": "inner_y + wall_thk", "thk": "wall_thk"}]
    groups: dict[tuple, dict] = {}
    for lv in core.levels:
        m = lv.measure
        for e in m.extras:
            past = ("right" if e.bbox[0] >= m.outer[2] - 1 else "left" if e.bbox[2] <= m.outer[0] + 1 else
                    "bottom" if e.bbox[1] >= m.outer[3] - 1 else "top")
            length_mm = round(e.length_pt * lv.mm_per_pt / 5) * 5
            key = (e.face, past, length_mm)
            groups.setdefault(key, {"lifts": [], "sheets": [], "scaled": e.length_pt * lv.mm_per_pt})
            groups[key]["lifts"].append(lift_of_sheet[lv.sheet])
            groups[key]["sheets"].append(lv.sheet)
    setouts = {}
    for r in _sheets_titled(con, "%CONCRETE SETOUT PLAN%", "architectural"):
        m = _SETOUT_RE.search(r["title"].upper())
        if m:
            setouts[short_level(m.group(1))] = r["drawing_number"]
    for (face, past, length_mm), gr in groups.items():
        mark = faces.get(face, "?")
        part = "tail" if len(gr["lifts"]) <= 2 and gr["lifts"][0] in ("PIT", "GF") else "extension"
        name = f"ext_{mark.lower()}_{gr['lifts'][0].lower()}_{gr['lifts'][-1].lower()}"
        written = set()
        looked = []
        for lift in gr["lifts"]:
            sh = setouts.get(lift)
            if not sh:
                continue
            looked.append(sh)
            ts = _text_sheet(con, sh, docs)
            at = (_core_on_setout(ts, values["inner_x"]["text"], values["inner_y"]["text"])
                  if values.get("inner_x", {}).get("kind") == "text" else None)
            if at is None:
                continue
            # only dimensions written around the core (within about 4 m at 1:100)
            written |= {(v, s.text) for v, s in ts.numbers() if _close(v, gr["scaled"]) and v >= 300
                        and abs((s.bbox[0] + s.bbox[2]) / 2 - at[0]) < 120 and abs((s.bbox[1] + s.bbox[3]) / 2 - at[1]) < 120}
        if len(written) == 1:
            v, t = next(iter(written))
            text_value(name, looked[0], t, v, f"{mark} {part} past {faces.get(past, past)}, written on the setout plan",
                       look=looked + gr["sheets"])
            values[name]["status"] = "Provisional"     # matched by value only, not by position
            f(Finding(name, f"{t} ({mark} {part}, {', '.join(gr['lifts'])})", looked[0], "question"))
            q(f"{name}: {mark} {part} scaled {gr['scaled']:.0f} mm on {gr['sheets'][0]}; {looked[0]} has '{t}' "
              f"written. Is that this {part}?")
        else:
            vector_value(name, gr["sheets"][0], gr["scaled"], f"{mark} {part} past {faces.get(past, past)}, scaled",
                         look=gr["sheets"] + looked)
            f(Finding(name, f"{gr['scaled']:.0f} scaled ({mark} {part}, {', '.join(gr['lifts'])})",
                      gr["sheets"][0], "scaled"))
            q(f"{name}: {mark} {part} past {faces.get(past, past)} scaled {gr['scaled']:.0f} mm on {gr['sheets'][0]}; "
              f"no single written dimension matches on {', '.join(looked) or 'the setout plans'}. Length?")
        pieces.append({"mark": mark, "length": name, "thk": "wall_thk", "lifts": gr["lifts"], "part": part,
                       "abuts": faces.get(past, past)})

    stop("pieces", {"core": core, "pieces": pieces, "values": values})

    # 5. structural levels at the core (SSL reader) on the setout plans
    near = None
    if "inner_x" in values and values["inner_x"]["kind"] == "text":
        for sh in setouts.values():
            near = _core_on_setout(_text_sheet(con, sh, docs), values["inner_x"]["text"], values["inner_y"]["text"])
            if near:
                f(Finding("core on the setout plans", f"at {near}", sh))
                break
    levels_ssl = {}
    if near:
        for p in [None] + plans:
            short = "PIT" if p is None else p.short
            sh = setouts.get("GF" if p is None else p.short)
            if not sh or (lid and p is top_plan):
                continue
            rl = "rl_pit" if p is None else rl_names[p.short]
            name = f"ssl_{short.lower()}"
            values[name] = {"value": values.get(rl, {}).get("value", 0.0), "unit": "m", "sheet": sh, "kind": "ssl",
                            "level": rl, "note": f"structural slab level at the core, read from the SSL tags on {sh}",
                            "look": [sh], "keywords": []}
            levels_ssl[rl] = name

    # 6. elevations and openings
    elev: ElevationSheet | None = find_elevations(con, marks, alphabet) if len(marks) == 4 else None
    if elev:
        f(Finding("wall elevations", ", ".join(f"{m} x {a:.0f}-{b:.0f}" for m, (a, b) in elev.walls.items()),
                  elev.sheet))
    else:
        q("Which sheet has the wall elevations of the lift core?")

    # 7. questions the drawings cannot settle (conventions and judgement)
    question("door_w", 0.0, "m", "lift door structural opening width: measured on the elevations, please confirm",
             [elev.sheet if elev else "", det.sheet if det else ""], ["OPENING"])
    question("door_h", 0.0, "m", "lift door structural opening height: measured on the elevations, please confirm",
             [elev.sheet if elev else "", det.sheet if det else ""], ["OPENING"])
    question("grade_low", 0, "N50", "concrete grade, lower walls", [elev.sheet if elev else ""], ["N50", "N40"])
    question("grade_high", 0, "N40", "concrete grade, upper walls", [elev.sheet if elev else ""], ["N50", "N40"])
    for name, note in (("fw_shaft_full", "formwork rule: shaft face formed floor to floor"),
                       ("fw_deduct_openings", "formwork rule: door openings deducted from both faces"),
                       ("fw_reveals", "formwork rule: door reveals added"),
                       ("fw_pit_outer", "formwork rule: outside of the pit walls formed")):
        question(name, 1, "1=yes/0=no", note, [])

    t = "wall_thk"
    spec = {
        "name": f"Lift core walls {', '.join(marks)} (generated from the drawings)",
        "generated": True,
        "convention": "both",
        "convention_note": "Generated. Corners: the bottom wall owns its two corners, the side walls own the top corners "
                           "(as in the operator's own takeoff). Floor levels are the structural slab levels at the core.",
        "sources": {"A": "architectural", "S": "structural"},
        "values": values,
        "pieces": pieces,
        "lifts": lifts,
        "measure": {"note": "found by the program: wall fill, shaft and tags", "fill_color": None,
                    "window": [round(v) for v in (k0.measure.outer[0] - 60, k0.measure.outer[1] - 60,
                                                   k0.measure.outer[2] + 120, k0.measure.outer[3] + 60)],
                    "seed": [round(v) for v in k0.seed_pt], "faces": faces,
                    "plans": {lift_of_sheet[lv.sheet]: lv.sheet for lv in core.levels}},
        "formwork": {"note": "contact area per wall per lift (generated)",
                     "faces": [{"mark": faces.get("top"), "kind": "shaft", "length": "inner_x"},
                               {"mark": faces.get("top"), "kind": "outer", "length": f"inner_x + 2*{t}"},
                               {"mark": faces.get("bottom"), "kind": "shaft", "length": "inner_x"},
                               {"mark": faces.get("bottom"), "kind": "outer", "length": f"inner_x + 2*{t}"},
                               {"mark": faces.get("left"), "kind": "shaft", "length": "inner_y"},
                               {"mark": faces.get("left"), "kind": "outer", "length": f"inner_y + 2*{t}"},
                               {"mark": faces.get("right"), "kind": "shaft", "length": "inner_y"},
                               {"mark": faces.get("right"), "kind": "outer", "length": f"inner_y + 2*{t}"}],
                     "rules": {"shaft_full_height": "fw_shaft_full", "deduct_openings": "fw_deduct_openings",
                               "reveals": "fw_reveals", "pit_outer_formed": "fw_pit_outer", "pit_lift": "PIT"}},
    }
    if elev:
        spec["measure_openings"] = {"note": "found by the program from the elevation titles", "sheet": elev.sheet,
                                    "walls": {m: [round(a), round(b)] for m, (a, b) in elev.walls.items()},
                                    "level_line_min_length": 1500, "y_max": round(elev.title_y),
                                    "levels": [l["top"].split(" ")[0] for l in lifts],
                                    "ignore_mm": [[ins[0][0], ins[0][1]]]}
    # wall fill colour of the plans
    from .discover import wall_fill_colour
    from .pdf_source import extract_paths
    row = store.find_sheet(con, k0.sheet)
    if row["document_id"] not in docs:
        d = store.document_of(con, row)
        docs[row["document_id"]] = open_verified(d["path"], d["sha256"])
    colour = wall_fill_colour(extract_paths(docs[row["document_id"]][row["page_index"]]),
                              (0.0, 0.0, row["width_pt"] * 0.85, row["height_pt"]))
    spec["measure"]["fill_color"] = list(colour) if colour else None
    if near:
        spec["ssl_search"] = {"near": list(near), "radius_mm": 6500, "near_mm": 4000, "ambiguity": 1.5,
                              "max_offset_m": 0.3}
        spec["levels_ssl"] = levels_ssl
        spec["ffl_kept"] = {rl_names[top_plan.short]: "only the top of the last lift uses it, up to the lid"}
    g.spec = spec
    found = _openings_from_elevations(con, g)
    fix = stop("openings", {"spec": spec, "found": found}) or {}
    if fix.get("openings") is not None:
        spec["openings"] = fix["openings"]
    return g


def _openings_from_elevations(con, g: Generated) -> None:
    """Openings per wall and lift as drawn on the elevations; the door size from their measured
    size (Provisional: the operator confirms the structural opening)."""
    from .trial import load_values, measure_openings
    spec = g.spec
    spec["openings"] = []
    if "measure_openings" not in spec:
        return []
    values, _ = load_values(spec, con)
    found, excs, _ = measure_openings(spec, con, values, {})
    counts: dict = {}
    for o in found:
        counts[(o.wall, o.lift)] = counts.get((o.wall, o.lift), 0) + 1
    spec["openings"] = [{"wall": w, "lift": l, "count": n} for (w, l), n in counts.items()]
    spec["openings_source"] = f"{spec['measure_openings']['sheet']} elevations (found by the program)"
    spec["openings_status"] = "Verified"
    sheet = spec["measure_openings"]["sheet"]
    for name, dim in (("door_w", "width_mm"), ("door_h", "height_mm")):
        sizes = sorted(getattr(o, dim) for o in found)
        if not sizes:
            continue
        med = round(sizes[len(sizes) // 2] / 5) * 5
        spec["values"][name] = {"value": med / 1000, "unit": "m", "sheet": sheet, "kind": "vector",
                                "note": f"door opening {dim[:-3]} measured on the {sheet} elevations "
                                        f"({min(sizes):.0f}-{max(sizes):.0f} mm); please confirm the structural opening",
                                "look": spec["values"][name]["look"], "keywords": ["OPENING"]}
        g.findings.append(Finding(name, f"{med:.0f} scaled", sheet, "question"))
    g.findings.append(Finding("openings", ", ".join(f"{w} {l}" + (f" x{n}" if n > 1 else "")
                                                   for (w, l), n in counts.items()), sheet))
    for e in excs:
        if e.code == "MEAS_OPENING_UNPLACED":
            g.questions.append(e.message)
    return found


def _slab_thickness(con, sheet: str, core: CoreRecord, alphabet) -> tuple[float | None, float | None]:
    """(thickness tag beside the core, internal slab thickness from the general note) on a slab plan."""
    from .shx import read_words
    words = [w for w in read_words(sheet_words(con, sheet, {}), alphabet) if len(w.glyphs) > 1]
    lv = next((l for l in core.levels if l.sheet == sheet), core.levels[0])
    reach = 2000 / lv.mm_per_pt
    ox0, oy0, ox1, oy1 = lv.measure.outer
    tags = {float(w.text) for w in words if w.orientation == "h" and w.text.isdigit() and 100 <= float(w.text) <= 1000
            and ox0 - reach <= w.centre[0] <= ox1 + reach and oy0 - reach <= w.centre[1] <= oy1 + reach
            and not (ox0 <= w.centre[0] <= ox1 and oy0 <= w.centre[1] <= oy1)}
    lines: dict = {}
    for w in words:
        if w.orientation == "h":
            lines.setdefault((round(w.bbox[1]), round(w.height)), []).append(w)
    note = None
    for l in lines.values():
        txt = " ".join(w.text for w in sorted(l, key=lambda w: w.bbox[0]))
        m = re.search(r"ALL INTERNAL SLABS TO BE (\d{3}) T|INTERNAL SLABS (\d{3}) T", txt)
        if m:
            note = float(m.group(1) or m.group(2))
    return (next(iter(tags)) if len(tags) == 1 else None), note


def write(gen: Generated, path: Path) -> None:
    path.write_text(json.dumps(gen.spec, indent=1))
