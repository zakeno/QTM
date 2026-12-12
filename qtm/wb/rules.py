"""F11: the project rule set.

No measurement rule is built in. Every rule has a value, a status (Provisional until Zahoor
confirms it), a source (the sheet and note it was read from, or who typed it) and a scope:
project, sheet (S3.02), group or element. The most specific scope wins.

Rules are read from the drawings' own notes where they are written: bar lap charts and
cover tables on the general-notes and detail sheets. Where two notes disagree, the rule is
left Unresolved with both values, and QTM asks. Where the notes are silent, QTM asks.
"""
from __future__ import annotations

import ast
import math
import operator
import re

BARS = ("N10", "N12", "N16", "N20", "N24", "N28", "N32", "N36")
# AS/NZS 4671 nominal masses (kg/m). Pre-filled, Provisional until confirmed per job.
AS4671_KGM = {"N10": 0.632, "N12": 0.888, "N16": 1.58, "N20": 2.47, "N24": 3.55, "N28": 4.83, "N32": 6.31, "N36": 7.99}
LAP_GROUPS = ("slabs", "columns", "walls", "piles", "beams top", "beams bottom", "footings")
TYPE_LAP_GROUP = {"column": "columns", "wall": "walls", "pile": "piles", "slab": "slabs", "band beam": "beams bottom",
                  "beam": "beams bottom", "footing": "footings", "pad": "footings", "pile cap": "footings",
                  "strip footing": "footings", "stair": "slabs", "lid": "slabs", "upstand": "walls", "kerb": "walls"}

# fixed rules: key -> (group, label, kind, unit)
FIXED = {
    "termination": ("Ends", "Cog / termination length (mm). Use db (bar size) and slab (mm), e.g. MAX(300, 30*db - (slab - 100))", "formula", "mm"),
    "starter_length": ("Starters", "Starter bar length (mm), e.g. lap + (slab - 100) + cog", "formula", "mm"),
    "starters_count_with": ("Starters", "Starters are counted with (the element below / the element above)", "text", ""),
    "tie_extra_under_slab": ("Ties", "Extra tie sets under each slab", "number", "sets"),
    "height_convention": ("Heights", "Wall and column height (floor to floor less slab above / floor to floor)", "text", ""),
    "deduct_openings_over_m2": ("Deductions", "Deduct openings from concrete when larger than (m2)", "number", "m2"),
    "formwork_deducts_openings": ("Deductions", "Formwork deducts openings (yes / no)", "yesno", ""),
    "waste_pct": ("Allowances", "Waste allowance added in the export only (%)", "number", "%"),
    "assumptions": ("Assumptions", "Project assumptions (free text)", "text", ""),
}


def rule_def(key: str) -> tuple[str, str, str, str]:
    """(group, label, kind, unit) of any rule key, including the per-bar and per-location ones."""
    if key in FIXED:
        return FIXED[key]
    if key.startswith("kgm:"):
        return ("Bars", f"Mass of {key[4:]} (kg/m)", "number", "kg/m")
    if key.startswith("lap:"):
        _, grp, bar = key.split(":")
        return ("Laps", f"Lap of {bar} in {grp} (mm)", "number", "mm")
    if key.startswith("level:"):
        return ("Levels", f"RL of {key[6:]} (m)", "number", "m")
    if key.startswith("slab:"):
        return ("Levels", f"Slab thickness at {key[5:]} (mm)", "number", "mm")
    if key.startswith("cover:"):
        return ("Cover", f"Cover to {key[6:]} (mm)", "number", "mm")
    raise ValueError(f"unknown rule {key}")


def parse_value(key: str, value):
    kind = rule_def(key)[2]
    if value is None:
        return None
    if kind == "number":
        return float(value)
    if kind == "yesno":
        return str(value).strip().lower() in ("yes", "y", "true", "1")
    if kind == "formula":
        s = str(value).strip()
        evaluate(s, db=16, slab=200, lap=650, cog=300)   # refuse a formula QTM can't work out
        return s
    return str(value).strip()


# ---------------- safe formulas ----------------
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.USub: operator.neg, ast.UAdd: operator.pos}
_FUNCS = {"max": max, "min": min, "ceil": math.ceil, "floor": math.floor, "round": round}


def evaluate(formula: str, **names) -> float:
    """Work out a rule formula such as 'MAX(300, 30*db - (slab - 100))'. Only numbers, + - * /,
    MAX, MIN, CEIL, FLOOR, ROUND and the given names are allowed."""
    tree = ast.parse(formula.strip().lower().replace("×", "*"), mode="eval")

    def ev(n):
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return n.value
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.left), ev(n.right))
        if isinstance(n, ast.UnaryOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.operand))
        if isinstance(n, ast.Name):
            if n.id not in names or names[n.id] is None:
                raise ValueError(f"the formula needs {n.id}")
            return names[n.id]
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in _FUNCS:
            return _FUNCS[n.func.id](*[ev(a) for a in n.args])
        raise ValueError(f"QTM can't work out '{formula}'")
    return float(ev(tree))


# ---------------- reading rules from the notes ----------------
_BAR = re.compile(r"^N(10|12|16|20|24|28|32|36)$")
_NUM = re.compile(r"^\d{2,4}$")
_COVER_LOC = re.compile(r"^(INTERNAL|EXTERNAL|IN|EXPOSED|BURIED|PILES?|FOOTINGS?|SLABS?|WALLS?|COLUMNS?|BEAMS?)\b")


def _t(w) -> str:
    """Word text for matching. The stroke-text reader reads an H it is unsure of as 'I?' (SI?EET, CI?ART)."""
    return w["text"].strip().upper().replace("I?", "H")


def _cx(w):
    return (w["bbox"][0] + w["bbox"][2]) / 2


def _cy(w):
    return (w["bbox"][1] + w["bbox"][3]) / 2


def _lap_group_of(header: str) -> list[str]:
    h = header.upper()
    out = []
    for word, grp in (("SLAB", "slabs"), ("COLUMN", "columns"), ("WALL", "walls"), ("PILE", "piles"),
                      ("FOOTING", "footings")):
        if word in h:
            out.append(grp)
    if "BEAM" in h:
        out.append("beams bottom" if ("BTM" in h or "BOT" in h) else "beams top")
    return out


def read_lap_charts(words: list[dict]) -> list[dict]:
    """Bar lap charts: a column of bar sizes (N12, N16 ...) with lap lengths in columns to the right,
    each column headed by the element it is for. On a sheet titled for one element type (a column
    lap chart) the single column is that element's."""
    out = []
    bars = [w for w in words if _BAR.match(w["text"].strip().upper())]
    charts = []
    for b in sorted(bars, key=lambda w: (round(w["bbox"][0] / 6), w["bbox"][1])):
        for ch in charts:
            if abs(ch[-1]["bbox"][0] - b["bbox"][0]) < 6 and 0 < _cy(b) - _cy(ch[-1]) < 22:
                ch.append(b)
                break
        else:
            charts.append([b])
    for ch in charts:
        if len(ch) < 3:
            continue
        x0, y_top = ch[0]["bbox"][2], ch[0]["bbox"][1]
        cells = {}
        for b in ch:
            row = [w for w in words if _NUM.match(w["text"].strip()) and 0 < w["bbox"][0] - x0 < 300
                   and abs(_cy(w) - _cy(b)) < 4]
            for w in row:
                cells.setdefault(round(_cx(w) / 8), []).append((b["text"].strip().upper(), int(w["text"]), w))
        heads = [w for w in words if y_top - 45 < w["bbox"][3] <= y_top + 1 and w["bbox"][0] > x0 - 80
                 and w["bbox"][2] < x0 + 320]
        title = next((w for w in words if "LAP" in _t(w) and ("CHART" in _t(w) or
                      any("CHART" in _t(v) for v in words if abs(_cy(v) - _cy(w)) < 3 and 0 < v["bbox"][0] - w["bbox"][2] < 30))
                      and y_top - 80 < w["bbox"][1] < y_top), None)
        title_words = [v for v in words if title and abs(_cy(v) - _cy(title)) < 3
                       and title["bbox"][0] - 80 < v["bbox"][0] < title["bbox"][2] + 80]
        title_text = " ".join(_t(v) for v in sorted(title_words, key=lambda v: v["bbox"][0]))
        for col, vals in cells.items():
            if len(vals) < 3:
                continue
            cx = sum(_cx(w) for _, _, w in vals) / len(vals)
            above = sorted([h for h in heads if abs(_cx(h) - cx) < 30 and not _NUM.match(h["text"].strip())
                            and h not in title_words], key=lambda h: h["bbox"][1])
            header = " ".join(_t(h) for h in above)
            groups = _lap_group_of(header) or _lap_group_of(title_text)
            if not groups:
                continue
            for grp in groups:
                for bar, v, w in vals:
                    out.append({"key": f"lap:{grp}:{bar}", "value": float(v),
                                "note": f"{(title_text or 'lap chart').strip()}, {header.strip() or grp} column, {bar}",
                                "bbox": [min(b["bbox"][0] for b in ch) - 5, y_top - 30, max(_cx(w) for _, _, w in vals) + 30,
                                         ch[-1]["bbox"][3] + 5]})
    return out


def read_cover_tables(words: list[dict]) -> list[dict]:
    """Cover tables: rows such as 'INTERNAL COLUMNS 30' under a heading containing COVER."""
    out = []
    covers = [w for w in words if "COVER" in _t(w)]
    starts = [w for w in words if _COVER_LOC.match(_t(w))]
    for s in starts:
        if any(abs(_cy(w) - _cy(s)) < 3 and 0 < s["bbox"][0] - w["bbox"][2] < 15 for w in words):
            continue                                    # not the first word of its row
        if not any(0 < s["bbox"][1] - c["bbox"][1] < 90 and abs(c["bbox"][0] - s["bbox"][0]) < 200 for c in covers):
            continue
        row = sorted([w for w in words if abs(_cy(w) - _cy(s)) < 3 and 0 <= w["bbox"][0] - s["bbox"][0] < 200],
                     key=lambda w: w["bbox"][0])
        if len(row) < 2 or not _NUM.match(row[-1]["text"].strip()):
            continue
        label = " ".join(_t(w) for w in row[:-1]).lower()
        if len(label.split()) > 6 or "?" in label:
            continue
        v = float(row[-1]["text"])
        if not 15 <= v <= 120:
            continue
        out.append({"key": f"cover:{label}", "value": v, "note": f"cover table: {label} {v:g}",
                    "bbox": [row[0]["bbox"][0] - 5, row[0]["bbox"][1] - 20, row[-1]["bbox"][2] + 5, row[-1]["bbox"][3] + 5]})
    return out


def proposals_from(words: list[dict]) -> list[dict]:
    return read_lap_charts(words) + read_cover_tables(words)


def merge(found: list[dict]) -> dict[str, dict]:
    """Proposals from several sheets: one entry per key; agreeing sources are all kept,
    disagreeing values make the rule a question (AT11.8)."""
    by: dict[str, dict] = {}
    for f in found:
        e = by.setdefault(f["key"], {"key": f["key"], "values": {}})
        e["values"].setdefault(f["value"], []).append(f)
    for e in by.values():
        e["agreed"] = len(e["values"]) == 1
        e["value"] = next(iter(e["values"])) if e["agreed"] else None
    return by
