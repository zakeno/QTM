"""Run a takeoff trial described in a JSON file.

Every input value names its source sheet and how it was read:
- kind "text":   printed as real PDF text; the runner checks the quoted text is
                 present on that sheet, and the value starts as Verified.
- kind "vector": drawn as stroked lines (no PDF text), so it was read by eye or
                 by an AI. It is Provisional until the operator confirms it.
- kind "operator": supplied or confirmed by the operator; Verified.
- An explicit "status" in the file can always downgrade a value. It can never
  upgrade one.
"""
from __future__ import annotations

import ast
import csv
import json
import operator
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from . import store
from .exception_register import QtmException, Severity
from .pdf_source import open_readonly
from .quantities.walls import Lift, LiftResult, Opening, Value, WallPiece, by_wall, plan_area_check, totals, wall_concrete
from .status import Status

_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul}


def evaluate(expr: str, values: dict[str, Value]) -> Value:
    """Tiny arithmetic over named values: names, numbers, + - *. Status = weakest input."""
    used: list[Value] = []

    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](ev(node.left), ev(node.right))
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.Name):
            v = values[node.id]
            used.append(v)
            return v.value
        raise ValueError(f"unsupported expression {expr!r}")

    result = ev(ast.parse(expr, mode="eval"))
    if not used:
        return Value(result, "", Status.VERIFIED, f"constant {expr}")
    return Value(result, used[0].unit, Status.weakest(*[u.status for u in used]),
                 " | ".join(dict.fromkeys(u.source for u in used)))


def _sheet_words(con: sqlite3.Connection, drawing: str, cache: dict) -> set[str] | None:
    if drawing not in cache:
        try:
            row = store.find_sheet(con, drawing)
        except LookupError:
            cache[drawing] = None
            return None
        path = con.execute("SELECT path FROM documents WHERE id=?", (row["document_id"],)).fetchone()["path"]
        page = open_readonly(path)[row["page_index"]]
        cache[drawing] = {w[4] for w in page.get_text("words")}
    return cache[drawing]


def answers_path(spec_path: str | Path) -> Path:
    p = Path(spec_path)
    return p.with_name(p.stem + ".answers.json")


def load_answers(spec_path: str | Path) -> dict:
    p = answers_path(spec_path)
    return json.loads(p.read_text()) if p.exists() else {}


def load_values(spec: dict, con: sqlite3.Connection,
                answers: dict | None = None) -> tuple[dict[str, Value], list[QtmException]]:
    values: dict[str, Value] = {}
    excs: list[QtmException] = []
    cache: dict = {}
    answers = answers or {}
    for name, v in spec["values"].items():
        if name in answers:
            a = answers[name]
            values[name] = Value(float(a["value"]), v["unit"], Status.VERIFIED,
                                 f"operator answer {a['answered_at']}" + (f": {a['note']}" if a.get("note") else "")
                                 + f" (was {v['value']} from {v['sheet']})")
            continue
        src = f"{v['sheet']}: {v.get('note', '')}".strip(": ")
        if v["kind"] == "text":
            words = _sheet_words(con, v["sheet"], cache)
            if words is None:
                st = Status.UNRESOLVED
                excs.append(QtmException("TRIAL_SHEET_MISSING", Severity.ERROR,
                                         f"{name}: sheet {v['sheet']} is not in the register", sheet=v["sheet"]))
            elif v["text"] not in words:
                st = Status.UNRESOLVED
                excs.append(QtmException("TRIAL_TEXT_NOT_FOUND", Severity.ERROR,
                                         f"{name}: text {v['text']!r} not found on {v['sheet']}", sheet=v["sheet"]))
            else:
                st = Status.VERIFIED
            src = f"{v['sheet']} text '{v['text']}'" + (f" ({v['note']})" if v.get("note") else "")
        elif v["kind"] == "vector":
            st = Status.PROVISIONAL
        elif v["kind"] in ("operator", "operator_confirmed"):
            # the operator resolves uncertainty: a value they supplied or confirmed is Verified
            st = Status.VERIFIED
        else:
            raise ValueError(f"{name}: unknown kind {v['kind']!r}")
        if "status" in v:
            st = Status.weakest(st, Status(v["status"]))
        if st is not Status.VERIFIED:
            excs.append(QtmException(f"TRIAL_INPUT_{st.name}",
                                     Severity.ERROR if st is Status.UNRESOLVED else Severity.WARNING,
                                     f"{name} = {v['value']} {v['unit']} is {st.value}: {src}", sheet=v["sheet"]))
        values[name] = Value(float(v["value"]), v["unit"], st, src)
    return values, excs


@dataclass
class TrialResult:
    convention: str
    lifts: list[LiftResult]
    totals: dict[str, float]
    measures: list = field(default_factory=list)
    openings: list = field(default_factory=list)


@dataclass
class LevelMeasure:
    lift: str
    sheet: str
    inner_mm: tuple[float, float]
    outer_mm: tuple[float, float]
    thickness_mm: dict[str, float]
    plan_area_m2: float
    extras: list[tuple[str, str, float, float]]   # (face, mark, length_mm, thickness_mm)
    calibration: Status


def _tol(written_mm: float, ratio: float) -> float:
    from .scale import WRITTEN_TOL_PAPER_MM, WRITTEN_TOL_REL
    return max(WRITTEN_TOL_REL * written_mm, WRITTEN_TOL_PAPER_MM * ratio)


def measure_levels(spec: dict, con: sqlite3.Connection, values: dict[str, Value],
                   answers: dict) -> tuple[list[LevelMeasure], list[QtmException], dict[str, Value]]:
    """Measure the core on each lift's plan, check it against the written values, and
    downgrade any input the drawing disagrees with (unless the operator has answered it)."""
    from .geometry import fill_region, measure_core, region_around
    from .pdf_source import extract_paths
    from .scale import WrittenDimension, calibrate

    m = spec.get("measure")
    if not m:
        return [], [], values
    excs: list[QtmException] = []
    out: list[LevelMeasure] = []
    values = dict(values)
    seed = tuple(m["seed"])
    disagree: dict[str, list[str]] = {}
    outer_w = evaluate("inner_x + 2*wall_thk", values).value * 1000
    outer_h = evaluate("inner_y + 2*wall_thk", values).value * 1000
    docs: dict = {}
    for lift, sheet in m["plans"].items():
        try:
            row = store.find_sheet(con, sheet)
        except LookupError:
            excs.append(QtmException("MEAS_SHEET_MISSING", Severity.ERROR, f"{lift}: plan {sheet} not in register", sheet=sheet))
            continue
        path = con.execute("SELECT path FROM documents WHERE id=?", (row["document_id"],)).fetchone()["path"]
        doc = docs.setdefault(path, open_readonly(path))
        region = fill_region(extract_paths(doc[row["page_index"]]), tuple(m["fill_color"]), tuple(m["window"]))
        core = region_around(region, seed)
        if core is None:
            excs.append(QtmException("MEAS_CORE_NOT_FOUND", Severity.ERROR,
                                     f"{lift}: no wall ring found around the shaft on {sheet}", sheet=sheet))
            continue
        cm = measure_core(core, seed)
        # calibrate this sheet against the written outer size of the core
        cal, cal_excs = calibrate(row["scale_text"], (row["width_pt"], row["height_pt"]), sheet=sheet,
                                  written=[WrittenDimension(outer_w, cm.outer_w, "text", "core outer width (A1001)"),
                                           WrittenDimension(outer_h, cm.outer_h, "text", "core outer depth (A1001)")])
        excs += [e for e in cal_excs if e.code != "CAL_NOT_VERIFIED"]
        if cal.mm_per_pt is None:
            continue
        k = cal.mm_per_pt
        ratio = cal.stated.ratio
        lm = LevelMeasure(lift, sheet, (cm.inner_w * k, cm.inner_h * k), (cm.outer_w * k, cm.outer_h * k),
                          {f: t * k for f, t in cm.thickness_pt.items()}, cm.area_pt2 * k * k / 1e6,
                          [(e.face, m["faces"].get(e.face, "?"), e.length_pt * k, e.thickness_pt * k) for e in cm.extras],
                          cal.status)
        out.append(lm)
        # written values vs drawing
        for name, got in (("inner_x", lm.inner_mm[0]), ("inner_y", lm.inner_mm[1]),
                          *((("wall_thk", t) for t in lm.thickness_mm.values()))):
            want = values[name].value * 1000
            if abs(got - want) > _tol(want, ratio):
                excs.append(QtmException("MEAS_WRITTEN_DIFFERS", Severity.ERROR,
                                         f"{lift} ({sheet}): {name} written {want:.0f} mm, measured {got:.1f} mm", sheet=sheet))
        # tails / extensions vs the takeoff's wall pieces
        pieces = [p for p in spec["pieces"] if p.get("part", "core") != "core" and lift in p.get("lifts", [])]
        matched: set[int] = set()
        for face, mark, length, thk in lm.extras:
            cand = [i for i, p in enumerate(pieces) if p["mark"] == mark and i not in matched]
            if not cand:
                excs.append(QtmException("MEAS_UNMODELLED_WALL", Severity.ERROR,
                                         f"{lift} ({sheet}): {mark} continues {length:.0f} mm past the core on the drawing, "
                                         f"but the takeoff has no piece for it", sheet=sheet))
                continue
            i = cand[0]
            matched.add(i)
            name = pieces[i]["length"]
            want = values[name].value * 1000 if name in values else evaluate(name, values).value * 1000
            if abs(length - want) > _tol(want, ratio):
                msg = f"{lift} ({sheet}): {mark} {pieces[i].get('part')} is {want:.0f} mm in the takeoff, measured {length:.0f} mm"
                if name in values and name not in answers:
                    disagree.setdefault(name, []).append(f"{length:.0f} mm on {sheet}")
                excs.append(QtmException("MEAS_LENGTH_DIFFERS",
                                         Severity.INFO if name in answers else Severity.ERROR, msg, sheet=sheet,
                                         evidence={"lift": lift, "mark": mark, "takeoff_mm": want, "measured_mm": round(length, 1)}))
        for i, p in enumerate(pieces):
            if i not in matched:
                excs.append(QtmException("MEAS_PIECE_NOT_ON_DRAWING", Severity.ERROR,
                                         f"{lift} ({sheet}): takeoff has a {p['mark']} {p.get('part')} that the plan does not show",
                                         sheet=sheet))
    for name, found in disagree.items():
        v = values[name]
        values[name] = Value(v.value, v.unit, Status.UNRESOLVED,
                             v.source + f"; the plans measure {', '.join(dict.fromkeys(found))}")
    return out, excs, values


@dataclass
class OpeningMeasure:
    wall: str
    lift: str
    width_mm: float
    height_mm: float
    sheet: str


def measure_openings(spec: dict, con: sqlite3.Connection, values: dict[str, Value],
                     answers: dict) -> tuple[list[OpeningMeasure], list[QtmException], dict[str, Value]]:
    """Find the openings on the wall elevations, place each on its wall and lift, and
    check them against the takeoff's openings and door size."""
    from .geometry import crossed_boxes, level_lines, match_levels
    from .pdf_source import extract_paths, stroked_segments
    from .scale import calibrate

    m = spec.get("measure_openings")
    if not m:
        return [], [], values
    excs: list[QtmException] = []
    values = dict(values)
    sheet = m["sheet"]
    try:
        row = store.find_sheet(con, sheet)
    except LookupError:
        return [], [QtmException("MEAS_SHEET_MISSING", Severity.ERROR, f"elevation {sheet} not in register", sheet=sheet)], values
    path = con.execute("SELECT path FROM documents WHERE id=?", (row["document_id"],)).fetchone()["path"]
    segs = stroked_segments(extract_paths(open_readonly(path)[row["page_index"]]))
    cal, _ = calibrate(row["scale_text"], (row["width_pt"], row["height_pt"]), sheet=sheet)
    if cal.mm_per_pt is None:
        return [], [QtmException("MEAS_NO_SCALE", Severity.ERROR, f"{sheet} has no usable scale", sheet=sheet)], values
    k = cal.mm_per_pt
    lines = level_lines(segs, m["level_line_min_length"], m.get("y_max"))
    rls = [(n, values[n].value) for n in m["levels"]]
    at = match_levels(lines, rls, k)
    if at is None:
        return [], [QtmException("MEAS_LEVELS_NOT_MATCHED", Severity.ERROR,
                                 f"level lines on {sheet} do not match the RLs {[n for n, _ in rls]}", sheet=sheet)], values
    base_to_lift = {l["base"]: l["name"] for l in spec["lifts"]}
    found: list[OpeningMeasure] = []
    for b in crossed_boxes(segs):
        wall = next((w for w, (x0, x1) in m["walls"].items() if x0 <= b.x0 and b.x1 <= x1), None)
        if wall is None:
            continue
        level = next((n for n, y in at.items() if abs(b.y1 - y) * k <= 30), None)
        if level is None:
            continue                       # not standing on a floor: e.g. a penetration
        found.append(OpeningMeasure(wall, base_to_lift.get(level, level), b.w * k, b.h * k, sheet))
    found.sort(key=lambda o: (o.wall, [l["name"] for l in spec["lifts"]].index(o.lift)
                              if o.lift in [l["name"] for l in spec["lifts"]] else 99))
    # counts per wall and lift against the takeoff
    want = {(o["wall"], o["lift"]): o["count"] for o in spec["openings"]}
    got: dict[tuple[str, str], int] = {}
    for o in found:
        got[(o.wall, o.lift)] = got.get((o.wall, o.lift), 0) + 1
    for key in sorted(set(want) | set(got)):
        if want.get(key, 0) != got.get(key, 0):
            excs.append(QtmException("MEAS_OPENING_COUNT", Severity.ERROR,
                                     f"{key[0]} {key[1]}: takeoff has {want.get(key, 0)} opening(s), {sheet} shows {got.get(key, 0)}",
                                     sheet=sheet))
    # sizes against the takeoff's door size
    for name, dim in (("door_w", "width_mm"), ("door_h", "height_mm")):
        sizes = sorted({round(getattr(o, dim)) for o in found})
        if not sizes or name not in values:
            continue
        target = values[name].value * 1000
        off = [s for s in sizes if abs(s - target) > _tol(target, cal.stated.ratio)]
        if off:
            v = values[name]
            note = f"; {sheet} elevations measure {', '.join(map(str, sizes))} mm"
            values[name] = Value(v.value, v.unit, v.status if name in answers else Status.UNRESOLVED, v.source + note)
            excs.append(QtmException("MEAS_OPENING_SIZE", Severity.INFO if name in answers else Severity.ERROR,
                                     f"{name} is {target:.0f} mm in the takeoff{note}", sheet=sheet))
    return found, excs, values


def prepare(spec_path: str | Path, con: sqlite3.Connection):
    spec = json.loads(Path(spec_path).read_text())
    answers = load_answers(spec_path)
    values, excs = load_values(spec, con, answers)
    measures, mexcs, values = measure_levels(spec, con, values, answers)
    openings, oexcs, values = measure_openings(spec, con, values, answers)
    return spec, values, excs + mexcs + oexcs, (measures, openings)


def run(spec_path: str | Path, con: sqlite3.Connection) -> tuple[list[TrialResult], list[QtmException]]:
    spec, values, excs, (measures, measured_openings) = prepare(spec_path, con)
    thk = values["wall_thk"]
    pieces = [WallPiece(p["mark"], evaluate(p["length"], values), evaluate(p["thk"], values),
                        frozenset(p["lifts"]) if p.get("lifts") else None, p.get("part", "core"))
              for p in spec["pieces"]]
    chk = plan_area_check(pieces,
                          (evaluate("inner_x + 2*wall_thk", values).value, evaluate("inner_y + 2*wall_thk", values).value),
                          (values["inner_x"].value, values["inner_y"].value))
    if chk:
        excs.append(chk)
    op_status = Status(spec.get("openings_status", "Verified"))
    openings = [Opening(o["wall"], o["lift"], values["door_w"], values["door_h"],
                        Value(o["count"], "No.", op_status, spec.get("openings_source", "")))
                for o in spec["openings"]]

    def grade(l):
        g = spec["values"][l["grade"]]
        return g["unit"], values[l["grade"]].status

    conventions = ["full_height", "to_soffit"] if spec["convention"] == "both" else [spec["convention"]]
    out: list[TrialResult] = []
    for conv in conventions:
        lifts = []
        for l in spec["lifts"]:
            top = evaluate(l["top"], values)
            if conv == "to_soffit" and l.get("slab_above"):
                top = evaluate(f"{l['top']} - {l['slab_above']}", values)
            g, gs = grade(l)
            lifts.append(Lift(l["name"], values[l["base"]], top, g, gs))
        res, e = wall_concrete(pieces, lifts, openings, thk)
        excs += e
        out.append(TrialResult(conv, res, totals(res), measures, measured_openings))
    excs += compare_reference(spec, out)
    return out, excs


REFERENCE_TOL_M3 = 0.005


def compare_reference(spec: dict, results: list["TrialResult"]) -> list[QtmException]:
    """Compare against an independent (e.g. manual) takeoff, wall by wall and lift by lift."""
    ref = spec.get("reference")
    if not ref:
        return []
    excs = []
    res = next((r for r in results if r.convention == ref["convention"]), None)
    if res is None:
        return [QtmException("REF_NO_CONVENTION", Severity.ERROR, f"no {ref['convention']} results to compare")]
    mine = {(x.wall, x.lift): x.net_m3 for x in res.lifts}
    for wall, lifts in ref["m3"].items():
        for lift, theirs in lifts.items():
            ours = mine.get((wall, lift))
            if ours is None:
                excs.append(QtmException("REF_MISSING", Severity.ERROR, f"{wall} {lift}: reference has {theirs} m3, QTM has none"))
            elif abs(ours - theirs) > REFERENCE_TOL_M3:
                excs.append(QtmException("REF_DIFFERS", Severity.WARNING,
                                         f"{wall} {lift}: QTM {ours:.3f} m3 vs reference {theirs:.3f} m3 ({ours - theirs:+.3f})",
                                         evidence={"wall": wall, "lift": lift, "qtm": round(ours, 3), "reference": theirs}))
    return excs


def write_reports(results: list[TrialResult], excs: list[QtmException], out_dir: str | Path, title: str) -> Path:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    with open(out_dir / "lift_core_concrete.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["convention", "wall", "lift", "height_m", "gross_m3", "openings_m3", "net_m3", "status", "grade",
                    "grade_status", "sources"])
        for r in results:
            for x in r.lifts:
                w.writerow([r.convention, x.wall, x.lift, f"{x.height_m:.3f}", f"{x.gross_m3:.3f}", f"{x.openings_m3:.3f}",
                            f"{x.net_m3:.3f}", x.status.value, x.grade, x.grade_status.value, " ; ".join(x.inputs)])
    md = [f"# {title}", ""]
    for r in results:
        md += [f"## Convention: {r.convention.replace('_', ' ')}", "",
               "| Wall | Lift | Height m | Gross m³ | Openings m³ | Net m³ | Status | Grade |",
               "|---|---|---:|---:|---:|---:|---|---|"]
        for x in r.lifts:
            md.append(f"| {x.wall} | {x.lift} | {x.height_m:.3f} | {x.gross_m3:.3f} | {x.openings_m3:.3f} | {x.net_m3:.3f} | "
                      f"{x.status.value} | {x.grade} ({x.grade_status.value}) |")
        md += ["", "| Total by wall | m³ |", "|---|---:|"]
        md += [f"| {k} | {v:.3f} |" for k, v in by_wall(r.lifts).items()]
        md += ["", "| Total by status | m³ |", "|---|---:|"]
        md += [f"| {k} | {v:.3f} |" for k, v in r.totals.items()]
        md.append("")
    if results and results[0].measures:
        md += ["## Measured from the plans", "",
               "| Lift | Plan | Inner mm | Outer mm | Thickness mm | Plan area m² | Past the core | Scale |",
               "|---|---|---|---|---|---:|---|---|"]
        for lm in results[0].measures:
            ex = "; ".join(f"{mark} {length:.0f} long" for _, mark, length, _ in lm.extras) or "-"
            th = "/".join(f"{t:.0f}" for t in lm.thickness_mm.values())
            md.append(f"| {lm.lift} | {lm.sheet} | {lm.inner_mm[0]:.0f} × {lm.inner_mm[1]:.0f} | "
                      f"{lm.outer_mm[0]:.0f} × {lm.outer_mm[1]:.0f} | {th} | {lm.plan_area_m2:.3f} | {ex} | {lm.calibration.value} |")
        md.append("")
    if results and results[0].openings:
        md += ["## Openings measured from the elevations", "", "| Wall | Lift | Width mm | Height mm | Sheet |",
               "|---|---|---:|---:|---|"]
        md += [f"| {o.wall} | {o.lift} | {o.width_mm:.0f} | {o.height_mm:.0f} | {o.sheet} |" for o in results[0].openings]
        md.append("")
    md += ["## Exceptions", ""] + [f"- {e.describe()}" for e in excs] + [""]
    path = out_dir / "lift_core_concrete.md"
    path.write_text("\n".join(md))
    return path


# ---------------------------------------------------------------- operator questions

@dataclass
class Hint:
    drawing_number: str
    title: str
    reason: str


@dataclass
class Question:
    name: str
    value: float
    unit: str
    status: Status
    source: str
    hints: list[Hint] = field(default_factory=list)


def find_hints(con: sqlite3.Connection, look: list[str], keywords: list[str], limit: int = 8) -> list[Hint]:
    """Sheets that may answer a question, best first:
    1. sheets named in the trial file ("look"),
    2. sheets whose title contains a keyword,
    3. sheets whose real PDF text contains a keyword (most hits first).
    Structural drawings draw their notes as lines, so (3) only sees architectural
    text and title blocks; (1) and (2) cover the rest."""
    out: dict[str, Hint] = {}

    def title_of(num: str) -> str | None:
        r = con.execute("SELECT title FROM sheets WHERE drawing_number = ?", (num,)).fetchone()
        return r["title"] if r else None

    for num in look:
        t = title_of(num)
        out[num] = Hint(num, t or "(not in the register)", "named for this question"
                        + ("" if t else "; sheet not supplied"))
    for kw in keywords:
        for r in con.execute("SELECT drawing_number, title FROM sheets WHERE title LIKE ? AND drawing_number IS NOT NULL",
                             (f"%{kw}%",)):
            out.setdefault(r["drawing_number"], Hint(r["drawing_number"], r["title"], f"title mentions '{kw}'"))
    text_hits: dict[str, tuple[int, str, str]] = {}
    for kw in keywords:
        for r in con.execute(
                """SELECT s.drawing_number, s.title, COUNT(*) AS n FROM text_spans t JOIN sheets s ON s.id = t.sheet_id
                   WHERE t.text LIKE ? AND s.drawing_number IS NOT NULL GROUP BY s.id""", (f"%{kw}%",)):
            n, _, kws = text_hits.get(r["drawing_number"], (0, r["title"], ""))
            text_hits[r["drawing_number"]] = (n + r["n"], r["title"], (kws + ", " if kws else "") + f"'{kw}'")
    for num, (n, title, kws) in sorted(text_hits.items(), key=lambda x: -x[1][0]):
        out.setdefault(num, Hint(num, title, f"text mentions {kws} ({n}x)"))
    return list(out.values())[:limit]


def questions(spec_path: str | Path, con: sqlite3.Connection) -> list[Question]:
    """Every input the program cannot treat as Verified, i.e. what it needs from the operator."""
    spec, values, _, _ = prepare(spec_path, con)
    order = {Status.UNRESOLVED: 0, Status.PROVISIONAL: 1}
    qs = [Question(n, v.value, spec["values"][n]["unit"], v.status, v.source,
                   find_hints(con, spec["values"][n].get("look", []), spec["values"][n].get("keywords", [])))
          for n, v in values.items() if v.status is not Status.VERIFIED]
    return sorted(qs, key=lambda q: order[q.status])


def _now() -> str:
    from datetime import datetime
    return datetime.now().isoformat(timespec="minutes")


def review(spec_path: str | Path, con: sqlite3.Connection, ask=input, say=print) -> int:
    """Ask the operator each open question. Answers are saved after every reply
    to <trial>.answers.json (kept beside the trial, so they are traceable and reusable).
    Returns the number of answers recorded."""
    qs = questions(spec_path, con)
    if not qs:
        say("Nothing needs your decision. All inputs are Verified.")
        return 0
    say(f"{len(qs)} input(s) need your decision.")
    say("Press Enter to confirm the value shown, type a new value, 's' to skip or 'q' to stop.")
    say("You can add a note after '#', e.g.  1.05 # per S4.10 lift door detail")
    answers = load_answers(spec_path)
    recorded = 0
    for i, q in enumerate(qs, 1):
        say("")
        say(f"[{i}/{len(qs)}] {q.name} = {q.value:g} {q.unit}   ({q.status.value})")
        say(f"    why: {q.source}")
        for h in q.hints:
            say(f"    see: {h.drawing_number:7} {h.title}  [{h.reason}]")
        reply = ask("    > ").strip()
        text, _, note = reply.partition("#")
        text, note = text.strip(), note.strip()
        if text.lower() == "q":
            break
        if text.lower() == "s":
            continue
        if text == "":
            value = q.value
        else:
            try:
                value = float(text)
            except ValueError:
                say("    not a number; skipped")
                continue
        answers[q.name] = {"value": value, "previous": q.value, "note": note, "answered_at": _now()}
        answers_path(spec_path).write_text(json.dumps(answers, indent=1))
        recorded += 1
        say(f"    recorded {q.name} = {value:g} {q.unit} (Verified)")
    return recorded
