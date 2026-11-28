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
from dataclasses import dataclass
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


def load_values(spec: dict, con: sqlite3.Connection) -> tuple[dict[str, Value], list[QtmException]]:
    values: dict[str, Value] = {}
    excs: list[QtmException] = []
    cache: dict = {}
    for name, v in spec["values"].items():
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


def run(spec_path: str | Path, con: sqlite3.Connection) -> tuple[list[TrialResult], list[QtmException]]:
    spec = json.loads(Path(spec_path).read_text())
    values, excs = load_values(spec, con)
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
        out.append(TrialResult(conv, res, totals(res)))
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
    md += ["## Exceptions", ""] + [f"- {e.describe()}" for e in excs] + [""]
    path = out_dir / "lift_core_concrete.md"
    path.write_text("\n".join(md))
    return path
