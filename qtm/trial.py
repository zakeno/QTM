"""Run a takeoff trial described in a JSON file.

Every input value names its source sheet and how it was read:
- kind "text":   printed as real PDF text; the runner checks the quoted text is
                 present on that sheet, and the value starts as Verified.
- kind "vector": drawn as stroked lines (no PDF text), so it was read by eye or
                 by an AI. It is Provisional until the operator confirms it.
- kind "operator" / "operator_confirmed": typed into the trial file from the
                 operator's own takeoff or messages. The file cannot prove who
                 typed it, so it is Provisional until the operator answers it.
- Only the answers file (<trial>.answers.json, written by `qtm review` or
  record_answer) makes an operator value Verified. Each answer is stamped with
  the sheet revision and file fingerprint it was given against; when either
  changes, the answer is stale and the value becomes a question again.
- An explicit "status" in the file can always downgrade a value. It can never
  upgrade one.
"""
from __future__ import annotations

import ast
import csv
import json
import operator
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from . import store
from .exception_register import QtmException, Severity
from .pdf_source import DocumentChanged, open_verified
from .quantities.formwork import by_wall as fw_by_wall, totals as fw_totals
from .quantities.walls import (Lift, LiftResult, Opening, Value, WallPiece, apply_errors, by_wall, plan_area_check,
                               totals, wall_concrete)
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


def _sheet(con: sqlite3.Connection, drawing: str, excs: list[QtmException] | None = None):
    """The current sheet (see store.find_sheet). Older copies it supersedes are reported."""
    row = store.find_sheet(con, drawing)
    if excs is not None:
        for old in store.superseded(con, drawing):
            excs.append(QtmException("REG_SUPERSEDED", Severity.INFO,
                                     f"{drawing} rev {row['revision'] or '?'} used; it supersedes rev {old['revision'] or '?'} "
                                     f"from an earlier package", sheet=drawing))
    return row


def _page(con: sqlite3.Connection, row, docs: dict):
    """The sheet's page, opened only if its file still matches the ingested fingerprint."""
    if row["document_id"] not in docs:
        d = store.document_of(con, row)
        docs[row["document_id"]] = open_verified(d["path"], d["sha256"])
    return docs[row["document_id"]][row["page_index"]]


def _sheet_words(con: sqlite3.Connection, drawing: str, cache: dict) -> set[str] | str:
    """Words on the sheet, or a string saying why they cannot be read."""
    if drawing not in cache:
        try:
            cache[drawing] = {w[4] for w in _page(con, _sheet(con, drawing), cache.setdefault("_docs", {})).get_text("words")}
        except (LookupError, DocumentChanged) as e:
            cache[drawing] = str(e)
    return cache[drawing]


_NUM_RE = re.compile(r"\d[\d,.]*")


def text_matches_value(text: str, value: float, unit: str) -> bool | None:
    """Does the written text say the same as the value? None when the unit is not a length.

    Drawings write lengths in mm ("2,100", "580") and levels in m with a comma
    decimal ("+45,155"), so the number is read both ways and in both units."""
    if unit not in ("m", "mm"):
        return None
    m = _NUM_RE.search(text)
    if not m:
        return False
    raw = m.group(0).rstrip(",.")
    nums = set()
    try:
        nums.add(float(raw.replace(",", "")))
    except ValueError:
        pass
    if raw.count(",") == 1 and "." not in raw:
        nums.add(float(raw.replace(",", ".")))
    want_mm = value * 1000 if unit == "m" else value
    return any(abs(n - want_mm) <= 0.5 or abs(n * 1000 - want_mm) <= 0.5 for n in nums)


_SSL_RE = re.compile(r"SSL\s*([+-]?)\s*(\d+)[,.](\d{3})\b")


def ssl_tags(con: sqlite3.Connection, drawing: str) -> tuple[list[tuple[float, float, float]], float]:
    """(value m, x, y) of every 'SSL +48,355' tag on a sheet (real PDF text), and the sheet's mm per point."""
    from .pdf_source import PT_TO_MM
    from .scale import parse_scale
    row = _sheet(con, drawing)
    ratio = parse_scale(row["scale_text"]).ratio
    if ratio is None:
        raise LookupError(f"{drawing} has no single stated scale ({row['scale_text']!r})")
    out = []
    for sp in store.load_spans(con, row["id"]):
        m = _SSL_RE.search(sp.text)
        if m:
            val = float(f"{m.group(2)}.{m.group(3)}") * (-1 if m.group(1) == "-" else 1)
            out.append((val, sp.cx, sp.cy))
    return out, ratio * PT_TO_MM


def read_ssl(con: sqlite3.Connection, name: str, v: dict, search: dict, spec_values: dict):
    """Structural slab level at the core, read from the SSL tags of a setout plan.

    Only tags within `radius_mm` of the core centre and within `max_offset_m` of the
    level's FFL count (so the pit or a lid tag is not taken for a floor). The nearest
    one is taken when it lies within `near_mm` and no tag with another value is
    almost as near (within `ambiguity` x its distance). Otherwise the program asks.
    Returns (value, status, source, exception or None). Without a usable tag the
    FFL itself is returned as the fallback value."""
    ffl = float(spec_values[v["level"]]["value"])
    cx, cy = v.get("near", search.get("near"))
    radius, near = v.get("radius_mm", search.get("radius_mm", 6500)), v.get("near_mm", search.get("near_mm", 4000))
    amb, max_off = search.get("ambiguity", 1.5), search.get("max_offset_m", 0.3)
    try:
        tags, k = ssl_tags(con, v["sheet"])
    except (LookupError, DocumentChanged) as e:
        return ffl, Status.UNRESOLVED, f"{v['sheet']}: {e}", QtmException(
            "SSL_SHEET_MISSING", Severity.ERROR, f"{name}: {e}", sheet=v["sheet"])
    cands = sorted(((((x - cx) ** 2 + (y - cy) ** 2) ** 0.5 * k, val) for val, x, y in tags
                    if abs(val - ffl) <= max_off), key=lambda c: c[0])
    cands = [c for c in cands if c[0] <= radius]
    seen = ", ".join(f"+{val:.3f} at {d / 1000:.1f} m" for d, val in cands[:4]) or "none"
    if not cands:
        return ffl, Status.UNRESOLVED, f"{v['sheet']}: no SSL tag within {radius / 1000:g} m of the core; FFL {ffl:.3f} used", \
            QtmException("SSL_NOT_FOUND", Severity.ERROR, f"{name}: no SSL tag near the core on {v['sheet']}",
                         sheet=v["sheet"])
    d0, val0 = cands[0]
    rival = next(((d, val) for d, val in cands[1:] if abs(val - val0) > 0.0005 and d <= amb * d0), None)
    src = f"{v['sheet']} SSL +{val0:.3f}, {d0 / 1000:.1f} m from the core centre (tags seen: {seen})"
    if rival:
        return val0, Status.UNRESOLVED, src, QtmException(
            "SSL_AMBIGUOUS", Severity.ERROR,
            f"{name}: SSL tags of different levels are about as close to the core on {v['sheet']} ({seen})",
            sheet=v["sheet"])
    if d0 > near:
        return val0, Status.PROVISIONAL, src, QtmException(
            "SSL_FAR", Severity.WARNING,
            f"{name}: the nearest SSL tag (+{val0:.3f}) is {d0 / 1000:.1f} m from the core centre on {v['sheet']}; "
            f"confirm it applies at the core", sheet=v["sheet"])
    return val0, Status.VERIFIED, src, None


def sheet_stamp(con: sqlite3.Connection, drawing: str | None) -> dict:
    """Which revision and file an answer was given against ({} when the value has no register sheet)."""
    if not drawing:
        return {}
    try:
        row = store.find_sheet(con, drawing)
    except LookupError:
        return {}
    return {"sheet": drawing, "revision": row["revision"], "sha256": store.document_of(con, row)["sha256"]}


def answer_problem(con: sqlite3.Connection, spec_value: dict, answer: dict) -> str | None:
    """Why an answer no longer holds, or None if it still does."""
    prev = answer.get("previous")
    if prev is not None and abs(float(prev) - float(spec_value["value"])) > 1e-9 \
            and abs(float(answer["value"]) - float(spec_value["value"])) > 1e-9:
        return f"the trial file value changed from {prev:g} to {spec_value['value']:g} since you answered"
    if "sha256" in answer:
        now = sheet_stamp(con, answer.get("sheet"))
        if not now:
            return f"{answer.get('sheet')} is no longer in the register (or is ambiguous)"
        if now["revision"] != answer.get("revision"):
            return f"{answer['sheet']} was rev {answer.get('revision') or '?'} when you answered and is now rev {now['revision'] or '?'}"
        if now["sha256"] != answer["sha256"]:
            return f"{answer['sheet']} comes from a different file than when you answered"
    return None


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
            problem = answer_problem(con, v, a)
            if problem is None:
                values[name] = Value(float(a["value"]), v["unit"], Status.VERIFIED,
                                     f"operator answer {a['answered_at']}" + (f": {a['note']}" if a.get("note") else "")
                                     + f" (was {v['value']} from {v['sheet']})")
                if "sha256" not in a and sheet_stamp(con, v.get("sheet")):
                    excs.append(QtmException("ANSWER_UNSTAMPED", Severity.WARNING,
                                             f"{name}: your answer was recorded without the revision of {v['sheet']}, "
                                             f"so a later revision would not be noticed", sheet=v.get("sheet")))
                continue
            excs.append(QtmException("ANSWER_STALE", Severity.ERROR,
                                     f"{name}: your answer {float(a['value']):g} {v['unit']} needs checking again: {problem}",
                                     sheet=v.get("sheet")))
            values[name] = Value(float(v["value"]), v["unit"], Status.UNRESOLVED,
                                 f"{v['sheet']}: {v.get('note', '')}; earlier answer {float(a['value']):g} is stale: {problem}")
            continue
        src = f"{v['sheet']}: {v.get('note', '')}".strip(": ")
        if v["kind"] == "ssl":
            val, st, src, e = read_ssl(con, name, v, spec.get("ssl_search", {}), spec["values"])
            if e:
                excs.append(e)
            values[name] = Value(val, v["unit"], st, src)
            continue
        if v["kind"] == "text":
            words = _sheet_words(con, v["sheet"], cache)
            if isinstance(words, str):
                st = Status.UNRESOLVED
                excs.append(QtmException("TRIAL_SHEET_MISSING", Severity.ERROR, f"{name}: {words}", sheet=v["sheet"]))
            elif v["text"] not in words:
                st = Status.UNRESOLVED
                excs.append(QtmException("TRIAL_TEXT_NOT_FOUND", Severity.ERROR,
                                         f"{name}: text {v['text']!r} not found on {v['sheet']}", sheet=v["sheet"]))
            elif text_matches_value(v["text"], float(v["value"]), v["unit"]) is False:
                st = Status.UNRESOLVED
                excs.append(QtmException("TRIAL_TEXT_VALUE_MISMATCH", Severity.ERROR,
                                         f"{name}: the trial file says {v['value']} {v['unit']} but the text it quotes "
                                         f"from {v['sheet']} is {v['text']!r}", sheet=v["sheet"]))
            else:
                st = Status.VERIFIED
            src = f"{v['sheet']} text '{v['text']}'" + (f" ({v['note']})" if v.get("note") else "")
        elif v["kind"] == "vector":
            st = Status.PROVISIONAL
        elif v["kind"] in ("operator", "operator_confirmed"):
            # typed into the trial file: only an answer from the operator makes it Verified
            st = Status.PROVISIONAL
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
    formwork: list = field(default_factory=list)
    formwork_totals: dict = field(default_factory=dict)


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
    calibration_checks: str = ""
    shaft_perimeter_mm: float = 0.0     # the shaft (inner) outline
    outer_perimeter_mm: float = 0.0     # the outside outline, including tails, extensions and their ends


def _tol(written_mm: float, ratio: float) -> float:
    from .scale import WRITTEN_TOL_PAPER_MM, WRITTEN_TOL_REL
    return max(WRITTEN_TOL_REL * written_mm, WRITTEN_TOL_PAPER_MM * ratio)


def sheet_calibration(con: sqlite3.Connection, row, page, paths, written: list) -> tuple:
    """Calibrate a sheet for measuring: stated scale and sheet size, the printed ruler,
    the written checks stored for it (check-dim), plus the given written dimensions."""
    from .ingest import written_checks
    from .pdf_source import extract_spans, stroked_segments
    from .scale import calibrate, find_print_ruler
    ruler = find_print_ruler(extract_spans(page), stroked_segments(paths))
    stored = written_checks(store.current_calibration(con, row["id"]))
    return calibrate(row["scale_text"], (row["width_pt"], row["height_pt"]), sheet=row["drawing_number"],
                     page_index=row["page_index"], ruler=ruler, written=stored + list(written))


def checks_summary(cal) -> str:
    """e.g. 'ruler ok, 2 of 2 written'."""
    parts = []
    for c in cal.checks:
        if c.name == "print_ruler":
            parts.append("ruler ok" if c.passed else ("ruler BAD" if c.evidence.get("factor") else "no ruler"))
        elif c.name == "sheet_size" and not c.passed:
            parts.append("sheet size BAD")
    w = [c for c in cal.checks if c.name == "written_dimension"]
    if w:
        parts.append(f"{sum(c.passed for c in w)} of {len(w)} written")
    return ", ".join(parts)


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
            row = _sheet(con, sheet, excs)
            page = _page(con, row, docs)
        except (LookupError, DocumentChanged) as e:
            excs.append(QtmException("MEAS_SHEET_MISSING", Severity.ERROR, f"{lift}: plan {sheet}: {e}", sheet=sheet,
                                     evidence={"lift": lift}))
            continue
        paths = extract_paths(page)
        region = fill_region(paths, tuple(m["fill_color"]), tuple(m["window"]))
        core = region_around(region, seed)
        if core is None:
            excs.append(QtmException("MEAS_CORE_NOT_FOUND", Severity.ERROR,
                                     f"{lift}: no wall ring found around the shaft on {sheet}", sheet=sheet,
                                     evidence={"lift": lift}))
            continue
        cm = measure_core(core, seed)
        wx0, wy0, wx1, wy1 = m["window"]
        cx0, cy0, cx1, cy1 = core.bounds
        if min(cx0 - wx0, cy0 - wy0, wx1 - cx1, wy1 - cy1) < 0.5:
            excs.append(QtmException("MEAS_WINDOW_CLIPS", Severity.ERROR,
                                     f"{lift} ({sheet}): the wall fill reaches the edge of the search window, so part "
                                     f"of it may be cut off; widen the window in the trial file", sheet=sheet,
                                     evidence={"lift": lift}))
        # Calibrate this sheet from independent evidence: sheet size, the printed ruler,
        # any written checks stored for it (check-dim), and the outer core size written on
        # the architectural plans. The inner/thickness checks below then test the drawing
        # against the takeoff, not the scale.
        cal, cal_excs = sheet_calibration(con, row, page, paths, [
            WrittenDimension(outer_w, cm.outer_w, "text", "core outer width (A1001)"),
            WrittenDimension(outer_h, cm.outer_h, "text", "core outer depth (A1001)")])
        excs += [e for e in cal_excs if e.code != "CAL_NOT_VERIFIED"]
        if cal.mm_per_pt is None:
            excs.append(QtmException("MEAS_NO_SCALE", Severity.ERROR,
                                     f"{lift}: {sheet} cannot be measured (its scale is {cal.status.value})",
                                     sheet=sheet, evidence={"lift": lift}))
            continue
        k = cal.mm_per_pt
        ratio = cal.stated.ratio
        lm = LevelMeasure(lift, sheet, (cm.inner_w * k, cm.inner_h * k), (cm.outer_w * k, cm.outer_h * k),
                          {f: t * k for f, t in cm.thickness_pt.items()}, cm.area_pt2 * k * k / 1e6,
                          [(e.face, m["faces"].get(e.face, "?"), e.length_pt * k, e.thickness_pt * k) for e in cm.extras],
                          cal.status, checks_summary(cal))
        from shapely.geometry import Point as _Pt, Polygon as _Poly
        lm.shaft_perimeter_mm = sum(r.length for r in core.interiors if _Poly(r).contains(_Pt(seed))) * k
        lm.outer_perimeter_mm = core.exterior.length * k
        out.append(lm)
        # thickness along each face (M2): a spread means a nib, recess or merged fill
        for face, mark in m["faces"].items():
            rng = cm.thickness_range(face)
            if face in cm.capped:
                excs.append(QtmException("MEAS_THICKNESS_CAPPED", Severity.ERROR,
                                         f"{lift} ({sheet}): {mark} is thicker than the probe reaches; check the plan",
                                         sheet=sheet, evidence={"lift": lift, "wall": mark}))
            elif rng and (rng[1] - rng[0]) * k > _tol(values["wall_thk"].value * 1000, ratio):
                excs.append(QtmException("MEAS_THICKNESS_VARIES", Severity.ERROR,
                                         f"{lift} ({sheet}): {mark} measures {rng[0] * k:.0f} to {rng[1] * k:.0f} mm "
                                         f"thick along its length", sheet=sheet, evidence={"lift": lift, "wall": mark}))
            if cm.gaps(face):
                excs.append(QtmException("MEAS_FACE_GAP", Severity.WARNING,
                                         f"{lift} ({sheet}): {mark} has a gap at {cm.gaps(face)} of 9 probe points "
                                         f"(an opening drawn on the plan?)", sheet=sheet))
        # pieces past the core must be walls of the same thickness (M3): a column or another
        # element drawn in the same grey would merge in here
        for face, mark, length, thk in lm.extras:
            want_t = values["wall_thk"].value * 1000
            if abs(thk - want_t) > _tol(want_t, ratio):
                excs.append(QtmException("MEAS_EXTRA_THICKNESS", Severity.ERROR,
                                         f"{lift} ({sheet}): the piece past the core on the {mark} side is {thk:.0f} mm "
                                         f"thick, not {want_t:.0f}; it may not be a wall", sheet=sheet,
                                         evidence={"lift": lift, **({"wall": mark} if mark != "?" else {"scope": "all"})}))
        # written values vs drawing
        for name, got in (("inner_x", lm.inner_mm[0]), ("inner_y", lm.inner_mm[1]),
                          *((("wall_thk", t) for t in lm.thickness_mm.values()))):
            want = values[name].value * 1000
            if abs(got - want) > _tol(want, ratio):
                excs.append(QtmException("MEAS_WRITTEN_DIFFERS", Severity.ERROR,
                                         f"{lift} ({sheet}): {name} written {want:.0f} mm, measured {got:.1f} mm", sheet=sheet,
                                         evidence={"lift": lift}))
        # tails / extensions vs the takeoff's wall pieces
        pieces = [p for p in spec["pieces"] if p.get("part", "core") != "core" and lift in p.get("lifts", [])]
        matched: set[int] = set()
        for face, mark, length, thk in lm.extras:
            cand = [i for i, p in enumerate(pieces) if p["mark"] == mark and i not in matched]
            if not cand:
                excs.append(QtmException("MEAS_UNMODELLED_WALL", Severity.ERROR,
                                         f"{lift} ({sheet}): {mark} continues {length:.0f} mm past the core on the drawing, "
                                         f"but the takeoff has no piece for it", sheet=sheet,
                                         evidence={"lift": lift, **({"wall": mark} if mark != "?" else {})}))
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
                                         evidence={"lift": lift, "wall": mark, "takeoff_mm": want, "measured_mm": round(length, 1)}))
        for i, p in enumerate(pieces):
            if i not in matched:
                excs.append(QtmException("MEAS_PIECE_NOT_ON_DRAWING", Severity.ERROR,
                                         f"{lift} ({sheet}): takeoff has a {p['mark']} {p.get('part')} that the plan does not show",
                                         sheet=sheet, evidence={"lift": lift, "wall": p["mark"]}))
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
    takeoff_mm: tuple[float, float] | None = None    # the size the takeoff deducts for it
    bbox: tuple[float, float, float, float] | None = None   # sheet position (pt), for showing it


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
        row = _sheet(con, sheet, excs)
        page = _page(con, row, {})
        paths = extract_paths(page)
        segs = stroked_segments(paths)
    except (LookupError, DocumentChanged) as e:
        return [], [QtmException("MEAS_SHEET_MISSING", Severity.ERROR, f"elevation {sheet}: {e}", sheet=sheet,
                                 evidence={"scope": "all"})], values
    cal, cal_excs = sheet_calibration(con, row, page, paths, [])
    excs += cal_excs              # e.g. CAL_NOT_VERIFIED: openings are measured on a stated scale only
    if cal.mm_per_pt is None:
        return [], [QtmException("MEAS_NO_SCALE", Severity.ERROR, f"{sheet} has no usable scale", sheet=sheet,
                                 evidence={"scope": "all"})], values
    k = cal.mm_per_pt
    lines = level_lines(segs, m["level_line_min_length"], m.get("y_max"))
    rls = [(n, values[n].value) for n in m["levels"]]
    at = match_levels(lines, rls, k)
    if at is None:
        return [], [QtmException("MEAS_LEVELS_NOT_MATCHED", Severity.ERROR,
                                 f"level lines on {sheet} do not match the RLs {[n for n, _ in rls]}", sheet=sheet,
                                 evidence={"scope": "all"})], values
    base_to_lift = {l["base"]: l["name"] for l in spec["lifts"]}
    found: list[OpeningMeasure] = []
    zx0 = min(x0 for x0, _ in m["walls"].values())
    zx1 = max(x1 for _, x1 in m["walls"].values())
    zy0, zy1 = min(at.values()) - 6000 / k, max(at.values())     # top level (plus 6 m) down to the lowest
    ignore = [tuple(sorted(sz)) for sz in m.get("ignore_mm", [])]
    for b in crossed_boxes(segs):
        size = tuple(sorted((b.w * k, b.h * k)))
        if any(abs(size[0] - i[0]) <= 25 and abs(size[1] - i[1]) <= 25 for i in ignore):
            continue          # e.g. the shaft itself drawn as a void on a key plan beside the elevations
        in_zone = b.x1 >= zx0 and b.x0 <= zx1 and b.y1 >= zy0 and b.y0 <= zy1
        wall = next((w for w, (x0, x1) in m["walls"].items() if x0 <= b.x0 and b.x1 <= x1), None)
        if wall is None:
            if in_zone:
                excs.append(QtmException("MEAS_OPENING_UNPLACED", Severity.WARNING,
                                         f"{sheet}: an opening {b.w * k:.0f} x {b.h * k:.0f} mm at x {b.x0:.0f}-{b.x1:.0f} "
                                         f"is not inside any wall's range in the trial file; it is not deducted",
                                         sheet=sheet, bbox=(b.x0, b.y0, b.x1, b.y1)))
            continue
        level = next((n for n, y in at.items() if abs(b.y1 - y) * k <= 30), None)
        if level is None:              # not standing on a floor: e.g. a penetration
            excs.append(QtmException("MEAS_OPENING_UNPLACED", Severity.WARNING,
                                     f"{sheet}: an opening {b.w * k:.0f} x {b.h * k:.0f} mm in {wall} does not stand on a "
                                     f"floor line (a penetration?); it is not deducted", sheet=sheet,
                                     bbox=(b.x0, b.y0, b.x1, b.y1)))
            continue
        found.append(OpeningMeasure(wall, base_to_lift.get(level, level), b.w * k, b.h * k, sheet,
                                    bbox=(b.x0, b.y0, b.x1, b.y1)))
    found.sort(key=lambda o: (o.wall, [l["name"] for l in spec["lifts"]].index(o.lift)
                              if o.lift in [l["name"] for l in spec["lifts"]] else 99))
    # counts per wall and lift against the takeoff
    want = {(o["wall"], o["lift"]): o["count"] for o in spec["openings"]}
    got: dict[tuple[str, str], int] = {}
    for o in found:
        got[(o.wall, o.lift)] = got.get((o.wall, o.lift), 0) + 1
    # an opening count the operator set on purpose (live app: a door the drawing misses, or one
    # that is not real) stays reported, but is the operator's decision, not an error
    by_operator = {(o["wall"], o["lift"]): o["operator"] for o in spec["openings"] if o.get("operator")}
    for key in sorted(set(want) | set(got)):
        if want.get(key, 0) != got.get(key, 0):
            why = by_operator.get(key)
            excs.append(QtmException("MEAS_OPENING_COUNT", Severity.WARNING if why else Severity.ERROR,
                                     f"{key[0]} {key[1]}: takeoff has {want.get(key, 0)} opening(s), {sheet} shows {got.get(key, 0)}"
                                     + (f"; operator: {why}" if why else ""),
                                     sheet=sheet, evidence={"wall": key[0], "lift": key[1]}))
    # sizes against each opening's own takeoff size (default door_w x door_h)
    names = {(o["wall"], o["lift"]): (o.get("width", "door_w"), o.get("height", "door_h")) for o in spec["openings"]}
    for o in found:
        n = names.get((o.wall, o.lift))
        if n:
            o.takeoff_mm = (evaluate(n[0], values).value * 1000, evaluate(n[1], values).value * 1000)
    groups: dict[str, list[int]] = {}
    for i, dim in ((0, "width_mm"), (1, "height_mm")):
        for o in found:
            n = names.get((o.wall, o.lift))
            if n:
                groups.setdefault(n[i], []).append(round(getattr(o, dim)))
    for name, measured in groups.items():
        sizes = sorted(set(measured))
        if name not in values:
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
    # the opening count is typed into the trial file: it is Verified only when the
    # elevations were measured (a count that disagrees raises an error on that wall/lift)
    checked = bool(spec.get("measure_openings")) and not any(
        e.code in ("MEAS_SHEET_MISSING", "MEAS_NO_SCALE", "MEAS_LEVELS_NOT_MATCHED") and e.evidence.get("scope") == "all"
        for e in excs)
    op_status = Status.weakest(Status.VERIFIED if checked else Status.PROVISIONAL,
                               Status(spec.get("openings_status", "Verified")))
    openings = [Opening(o["wall"], o["lift"], evaluate(o.get("width", "door_w"), values),
                        evaluate(o.get("height", "door_h"), values),
                        Value(o["count"], "No.", op_status, spec.get("openings_source", "")))
                for o in spec["openings"]]

    def grade(l):
        g = spec["values"][l["grade"]]
        return g["unit"], values[l["grade"]].status

    # Floor levels (M6). Architectural FFLs stand in for the top of the structural slab
    # unless the trial maps a level to its structural slab level ("levels_ssl":
    # {"rl_l1": "ssl_l1"}, read from the setout plans) or gives a set-down
    # ("setdowns": {"rl_l1": "0.05"}).
    ssl_map = spec.get("levels_ssl", {})
    for name, ssl_name in ssl_map.items():
        rl, ssl = values[name], values[ssl_name]
        values = {**values, name: Value(ssl.value, rl.unit, ssl.status,
                                        f"SSL for {name} (FFL {rl.value:.3f}): {ssl.source}")}
    setdowns = spec.get("setdowns", {})
    for name, expr in setdowns.items():
        sd, rl = evaluate(expr, values), values[name]
        values = {**values, name: Value(rl.value - sd.value, rl.unit, Status.weakest(rl.status, sd.status),
                                        f"{rl.source} less set-down {sd.value:g} ({sd.source})")}
    used = {l["base"] for l in spec["lifts"]} | {n for l in spec["lifts"] for n in re.findall(r"[a-z_]\w*", l["top"])
                                                 if n.startswith("rl_")}
    kept = spec.get("ffl_kept", {})        # levels deliberately left at FFL, with the reason
    for n, why in kept.items():
        excs.append(QtmException("QTY_FFL_KEPT", Severity.INFO, f"{n}: FFL kept on purpose: {why}"))
    plain = sorted(n for n in used if n not in ssl_map and n not in setdowns and n not in kept)
    if spec.get("levels_are", "FFL") == "FFL" and plain:
        excs.append(QtmException(
            "QTY_FFL_AS_SSL", Severity.WARNING,
            f"{', '.join(plain)}: architectural FFL used as the top of the structural slab (no SSL read for it)"))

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
        apply_errors(res, excs + e)          # an error about a wall or lift makes it Unresolved
        excs += [x for x in e if x.describe() not in {y.describe() for y in excs}]
        tr = TrialResult(conv, res, totals(res), measures, measured_openings)
        if spec.get("formwork"):
            fw, fe = trial_formwork(spec, values, conv, openings, thk, measures)
            apply_errors(fw, excs + fe, "formwork")
            excs += [x for x in fe if x.describe() not in {y.describe() for y in excs}]
            tr.formwork, tr.formwork_totals = fw, fw_totals(fw)
        out.append(tr)
    excs += compare_reference(spec, out)
    return out, excs


def formwork_faces(spec: dict, values: dict[str, Value]) -> list:
    """Faces from the trial's formwork section, plus both sides, the stop-end and the
    abutment of every tail or extension piece."""
    from .quantities.formwork import Face
    faces = []
    for f in spec["formwork"]["faces"]:
        faces.append(Face(f["mark"], f["kind"], evaluate(f["length"], values),
                          frozenset(f["lifts"]) if f.get("lifts") else None, f.get("count", 1)))
    for p in spec["pieces"]:
        if p.get("part", "core") == "core":
            continue
        lifts = frozenset(p["lifts"]) if p.get("lifts") else None
        faces.append(Face(p["mark"], "outer", evaluate(p["length"], values), lifts, 2))    # both sides
        faces.append(Face(p["mark"], "end", evaluate(p["thk"], values), lifts, 1))         # stop-end
        if p.get("abuts"):                                                                  # covered strip
            faces.append(Face(p["abuts"], "outer", evaluate(p["thk"], values), lifts, -1))
    return faces


def trial_formwork(spec: dict, values: dict[str, Value], conv: str, openings: list, thk: Value, measures: list):
    """Formwork for one convention, checked against the outlines measured on the plans."""
    from .quantities.formwork import FormLift, Rules, wall_formwork
    fws = spec["formwork"]
    faces = formwork_faces(spec, values)
    lifts = []
    for l in spec["lifts"]:
        full = evaluate(f"{l['top']} - {l['base']}", values)
        soffit = evaluate(f"{l['top']} - {l['slab_above']} - {l['base']}", values) if l.get("slab_above") else full
        lifts.append(FormLift(l["name"], full, soffit))
    r = fws["rules"]
    rules = Rules(values[r["shaft_full_height"]], values[r["deduct_openings"]], values[r["reveals"]],
                  values[r["pit_outer_formed"]], r.get("pit_lift", "PIT"))
    res, excs = wall_formwork(faces, lifts, openings, thk, rules, conv)
    # the face lengths must add up to the outlines measured on each plan
    for lm in measures:
        mine = [f for f in faces if f.applies(lm.lift)]
        for kind, measured in (("shaft", lm.shaft_perimeter_mm),
                               ("outer", lm.outer_perimeter_mm)):
            got = sum(f.length_m.value * f.count for f in mine
                      if (f.kind == "shaft") == (kind == "shaft")) * 1000
            if measured and abs(got - measured) > _tol(got, 100):
                excs.append(QtmException(
                    "FW_PERIMETER_DIFFERS", Severity.ERROR,
                    f"{lm.lift} ({lm.sheet}): {kind} faces add up to {got:.0f} mm but the plan outline is "
                    f"{measured:.0f} mm", sheet=lm.sheet, evidence={"lift": lm.lift, "only": "formwork"}))
    return res, excs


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


def _sha(path: Path) -> str | None:
    import hashlib
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def code_version() -> str:
    """The git commit of the QTM code that made a report ('+changes' if files were edited since)."""
    import subprocess
    here = Path(__file__).resolve().parent
    try:
        rev = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=here, capture_output=True, text=True,
                             timeout=5).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain", "--", str(here)], cwd=here, capture_output=True,
                               text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return (rev + ("+changes" if dirty else "")) if rev else "unknown"


def run_stamp(spec_path: str | Path, con: sqlite3.Connection) -> dict:
    """What a report was made from: time, code, trial and answers files, and every drawing it read."""
    from datetime import datetime
    spec_path = Path(spec_path)
    spec = json.loads(spec_path.read_text())
    sheets = {v["sheet"] for v in spec["values"].values() if v.get("kind") == "text"}
    sheets |= set(spec.get("measure", {}).get("plans", {}).values())
    if spec.get("measure_openings"):
        sheets.add(spec["measure_openings"]["sheet"])
    drawings = []
    for num in sorted(sheets):
        try:
            row = store.find_sheet(con, num)
        except LookupError as e:
            drawings.append({"sheet": num, "problem": str(e)})
            continue
        d = store.document_of(con, row)
        drawings.append({"sheet": num, "revision": row["revision"], "file": Path(d["path"]).name, "sha256": d["sha256"]})
    return {"run_at": datetime.now().astimezone().isoformat(timespec="seconds"), "code": code_version(),
            "trial": spec_path.name, "trial_sha256": _sha(spec_path),
            "answers": answers_path(spec_path).name, "answers_sha256": _sha(answers_path(spec_path)),
            "drawings": drawings}


def report_trial(spec_path: str | Path, con: sqlite3.Connection, out_dir: str | Path) -> Path:
    """Run a trial, write its stamped reports, and save the run and its exceptions in the database."""
    results, excs = run(spec_path, con)
    stamp = run_stamp(spec_path, con)
    title = json.loads(Path(spec_path).read_text())["name"]
    path = write_reports(results, excs, out_dir, title, stamp)
    store.insert_trial_run(con, stamp, str(path), {r.convention: {"concrete_m3": r.totals, "formwork_m2": r.formwork_totals}
                                                   for r in results}, excs)
    return path


def write_reports(results: list[TrialResult], excs: list[QtmException], out_dir: str | Path, title: str,
                  stamp: dict | None = None) -> Path:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    with open(out_dir / "lift_core_concrete.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["convention", "wall", "lift", "height_m", "gross_m3", "openings_m3", "net_m3", "status", "grade",
                    "grade_status", "issues", "sources"])
        for r in results:
            for x in r.lifts:
                w.writerow([r.convention, x.wall, x.lift, f"{x.height_m:.3f}", f"{x.gross_m3:.3f}", f"{x.openings_m3:.3f}",
                            f"{x.net_m3:.3f}", x.status.value, x.grade, x.grade_status.value, " ; ".join(x.issues),
                            " ; ".join(x.inputs)])
    md = [f"# {title}", ""] + _stamp_lines(stamp)
    for r in results:
        md += [f"## Convention: {r.convention.replace('_', ' ')}", "",
               "| Wall | Lift | Height m | Gross m³ | Openings m³ | Net m³ | Status | Grade |",
               "|---|---|---:|---:|---:|---:|---|---|"]
        for x in r.lifts:
            md.append(f"| {x.wall} | {x.lift} | {x.height_m:.3f} | {x.gross_m3:.3f} | {x.openings_m3:.3f} | {x.net_m3:.3f} | "
                      f"{x.status.value}{' (' + ', '.join(x.issues) + ')' if x.issues else ''} | {x.grade} ({x.grade_status.value}) |")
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
                      f"{lm.outer_mm[0]:.0f} × {lm.outer_mm[1]:.0f} | {th} | {lm.plan_area_m2:.3f} | {ex} | {lm.calibration.value} ({lm.calibration_checks}) |")
        md.append("")
    if results and results[0].openings:
        md += ["## Openings measured from the elevations", "",
               "| Wall | Lift | Measured mm | Deducted mm | Sheet |", "|---|---|---:|---:|---|"]
        md += [f"| {o.wall} | {o.lift} | {o.width_mm:.0f} × {o.height_mm:.0f} | "
               + (f"{o.takeoff_mm[0]:.0f} × {o.takeoff_mm[1]:.0f}" if o.takeoff_mm else "-") + f" | {o.sheet} |"
               for o in results[0].openings]
        md.append("")
    md += ["## Exceptions", ""] + [f"- {e.describe()}" for e in excs] + [""]
    path = out_dir / "lift_core_concrete.md"
    path.write_text("\n".join(md))
    if results and results[0].formwork:
        write_formwork_report(results, excs, out_dir, title, stamp)
    return path


def _stamp_lines(stamp: dict | None) -> list[str]:
    if not stamp:
        return []
    md = [f"Run {stamp['run_at']} with QTM code {stamp['code']}. "
          f"Trial file {stamp['trial']} ({(stamp['trial_sha256'] or '-')[:12]}), "
          f"answers {stamp['answers']} ({(stamp['answers_sha256'] or 'none')[:12]}).", "",
          "| Drawing | Rev | File | Fingerprint |", "|---|---|---|---|"]
    md += [f"| {d['sheet']} | {d.get('revision') or '-'} | {d.get('file', d.get('problem', ''))} | "
           f"{(d.get('sha256') or '-')[:12]} |" for d in stamp["drawings"]]
    return md + [""]


def write_formwork_report(results: list[TrialResult], excs: list[QtmException], out_dir: Path, title: str,
                          stamp: dict | None = None) -> Path:
    out_dir = Path(out_dir)
    with open(out_dir / "lift_core_formwork.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["convention", "wall", "lift", "shaft_m2", "outer_m2", "ends_m2", "openings_m2", "reveals_m2",
                    "net_m2", "status", "issues", "sources"])
        for r in results:
            for x in r.formwork:
                w.writerow([r.convention, x.wall, x.lift] + [f"{v:.3f}" for v in
                           (x.shaft_m2, x.outer_m2, x.ends_m2, x.openings_m2, x.reveals_m2, x.net_m2)]
                           + [x.status.value, " ; ".join(x.issues), " ; ".join(x.inputs)])
    md = [f"# {title.replace('concrete', 'formwork')}", ""] + _stamp_lines(stamp)
    md += ["Contact area. Shaft = face inside the lift shaft; outer = outside face; ends = stop-ends of tails and "
           "extensions; openings are deducted and reveals added as the formwork rules say.", ""]
    for r in results:
        md += [f"## Convention: {r.convention.replace('_', ' ')}", "",
               "| Wall | Lift | Shaft m² | Outer m² | Ends m² | Openings m² | Reveals m² | Net m² | Status |",
               "|---|---|---:|---:|---:|---:|---:|---:|---|"]
        for x in r.formwork:
            md.append(f"| {x.wall} | {x.lift} | {x.shaft_m2:.3f} | {x.outer_m2:.3f} | {x.ends_m2:.3f} | "
                      f"-{x.openings_m2:.3f} | +{x.reveals_m2:.3f} | {x.net_m2:.3f} | "
                      f"{x.status.value}{' (' + ', '.join(x.issues) + ')' if x.issues else ''} |")
        md += ["", "| Total by wall | m² |", "|---|---:|"]
        md += [f"| {k} | {v:.3f} |" for k, v in fw_by_wall(r.formwork).items()]
        md += ["", "| Total by status | m² |", "|---|---:|"]
        md += [f"| {k} | {v:.3f} |" for k, v in r.formwork_totals.items()]
        md.append("")
    fx = [e for e in excs if e.code.startswith("FW_") or e.code.startswith("TRIAL_INPUT")]
    md += ["## Exceptions", ""] + [f"- {e.describe()}" for e in fx] + ["", "Exceptions shared with the concrete "
                                                                      "report are listed there."]
    path = out_dir / "lift_core_formwork.md"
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
    return datetime.now().astimezone().isoformat(timespec="minutes")


def record_answer(spec_path: str | Path, con: sqlite3.Connection, name: str, value: float, note: str = "") -> dict:
    """Save one operator answer, stamped with the revision and file of the value's sheet.
    Written to a temporary file first, so a crash cannot leave a half-written answers file."""
    spec = json.loads(Path(spec_path).read_text())
    v = spec["values"][name]
    answers = load_answers(spec_path)
    answers[name] = {"value": float(value), "previous": float(v["value"]), "note": note, "answered_at": _now(),
                     **sheet_stamp(con, v.get("sheet"))}
    p = answers_path(spec_path)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(answers, indent=1))
    tmp.replace(p)
    return answers[name]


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
        record_answer(spec_path, con, q.name, value, note)
        recorded += 1
        say(f"    recorded {q.name} = {value:g} {q.unit} (Verified)")
    return recorded
