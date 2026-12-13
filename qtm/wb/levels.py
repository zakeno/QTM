"""F12: one level table for the job, read from the drawings.

Sections and elevations write each level's RL just above its name ('+48,355' over '1 LEVEL 1').
Every sheet that does so is a source; two sheets that disagree are flagged, never averaged.
The lift pit RL is the RL written next to 'LIFT PIT' on a plan. The table is Provisional until
Zahoor confirms it; wall and column heights then come from it (floor to floor less the slab above,
or the convention set in the rules).
"""
from __future__ import annotations

import re

import pymupdf

from ..pdf_source import extract_spans

RL_RE = re.compile(r"^(?:FFL|RL|SSL)?\s*\+\s*(\d{2})[,.](\d{3})$")
NAME_RE = re.compile(r"^(?:\d+\s+)?(GROUND FLOOR|GROUND|LEVEL \d+|ROOF TERRACE|ROOF|BASEMENT \d*|LOWER GROUND)$")


def level_name(text: str) -> str | None:
    m = NAME_RE.match(" ".join(text.strip().upper().split()))
    if not m:
        return None
    n = m.group(1)
    return "Ground Floor" if n.startswith("GROUND") else n.title()


def _rl(text: str):
    m = RL_RE.match(" ".join(text.strip().upper().split()))
    return float(f"{m.group(1)}.{m.group(2)}") if m else None


def read_page(page) -> dict:
    """{'levels': {name: rl}, 'pit': rl or None} written on one page."""
    spans = extract_spans(page)
    names = [(s, level_name(s.text)) for s in spans]
    names = [(s, n) for s, n in names if n]
    rls = [(s, _rl(s.text)) for s in spans]
    rls = [(s, v) for s, v in rls if v is not None]
    out = {}
    for n, name in names:
        best = None
        for s, v in rls:
            # the RL sits just above the name, right-aligned or left-aligned with it
            dy = n.bbox[1] - s.bbox[3]
            if -2 <= dy < 8 and (abs(s.bbox[2] - n.bbox[2]) < 8 or abs(s.bbox[0] - n.bbox[0]) < 8):
                if best is None or dy < best[0]:
                    best = (dy, v, s.text.strip())
        if best:
            out.setdefault(name, (best[1], best[2]))
    pit = None
    for s in spans:
        if " ".join(s.text.upper().split()) == "LIFT PIT":
            near = sorted(((abs((r.bbox[0] + r.bbox[2]) / 2 - (s.bbox[0] + s.bbox[2]) / 2) + abs(r.bbox[1] - s.bbox[3]), v, r.text.strip())
                           for r, v in rls), key=lambda t: t[0])
            if near and near[0][0] < 60:
                pit = (near[0][1], near[0][2])
    return {"levels": out, "pit": pit}


def scan(sheets: list[dict], open_doc) -> dict:
    """sheets: register rows (number, title, revision, page, path); open_doc(path) -> pymupdf.Document.
    Reads the sections, elevations and concrete setout plans."""
    found: dict[str, dict] = {}
    pits: dict[float, list] = {}
    for s in sheets:
        t = (s["title"] or "").upper()
        if not re.search(r"SECTION|ELEVATION|CONCRETE SETOUT", t):
            continue
        try:
            page = open_doc(s["path"])[s["page"]]
        except Exception:
            continue
        r = read_page(page)
        for name, (v, txt) in r["levels"].items():
            found.setdefault(name, {}).setdefault(v, []).append({"sheet": s["number"], "rev": s["revision"], "text": txt, "sid": s["id"]})
        if r["pit"]:
            pits.setdefault(r["pit"][0], []).append({"sheet": s["number"], "rev": s["revision"], "text": r["pit"][1], "sid": s["id"]})
    rows = []
    for name, vals in found.items():
        best = max(vals.items(), key=lambda kv: len(kv[1]))
        rows.append({"name": name, "rl": best[0] if len(vals) == 1 else None, "sources": best[1] if len(vals) == 1 else [],
                     "options": {f"{v:.3f}": [f"{x['sheet']}" for x in xs] for v, xs in vals.items()} if len(vals) > 1 else None})
    if pits:
        v, xs = max(pits.items(), key=lambda kv: len(kv[1]))
        rows.append({"name": "Lift Pit", "rl": v if len(pits) == 1 else None, "sources": xs if len(pits) == 1 else [],
                     "options": {f"{k:.3f}": [x["sheet"] for x in ys] for k, ys in pits.items()} if len(pits) > 1 else None})
    rows.sort(key=lambda r: r["rl"] if r["rl"] is not None else -1)
    return {"rows": rows}
