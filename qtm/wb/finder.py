"""Which sheets carry information about an element type (Zahoor 13-12: "if I am going for the walls,
QTM should tell me which sheets carry the relevant information").

Every sheet's words are read once per drawing file (real text, and the stroke text of the structural
set through the glyph reader) and kept in the work folder. For a type, each sheet scores on:
its title (WALL ELEVATIONS, COLUMN SCHEDULE ...), the element marks drawn on it (CW1, C17 ...),
and words about the type in its notes and details (STARTER, THK ...). Each hit says why.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

PROFILES = {
    "wall": {"marks": r"^(?:(?:CW|RW|BW|SW|LW)\d{1,3}[A-Z]?|W[1-9]\d?)$", "title": ["WALL", "CORE", "LIFT"],
             "words": ["WALL", "CORE WALL", "BLADE", "STARTER", "VERT", "HORIZ", "THK", "LIFT"], "label": "walls"},
    "column": {"marks": r"^C\d{1,3}[A-Z]?$", "title": ["COLUMN"], "words": ["COLUMN", "STARTER", "TIES", "FITMENT", "LAP"],
               "label": "columns"},
    "slab": {"marks": r"^(?:S|SL)\d{1,3}$", "title": ["SLAB"], "words": ["SLAB", "THK", "SET DOWN", "SETDOWN", "PT", "MESH", "FABRIC"],
             "label": "slabs"},
    "beam": {"marks": r"^(?:B|BB|TB)\d{1,3}$", "title": ["BEAM"], "words": ["BEAM", "BAND", "STIRRUP", "LIG"], "label": "beams"},
    "band beam": {"marks": r"^BB\d{1,3}$", "title": ["BEAM"], "words": ["BAND BEAM", "BAND"], "label": "band beams"},
    "pile": {"marks": r"^P\d{1,2}$", "title": ["PILE", "PILING", "FOOTING"], "words": ["PILE", "PILING", "SOCKET", "BORED"],
             "label": "piles"},
    "pile cap": {"marks": r"^PC\d{1,2}$", "title": ["PILE", "FOOTING"], "words": ["PILE CAP", "CAP"], "label": "pile caps"},
    "footing": {"marks": r"^(?:F|PF|SF|PC)\d{1,2}$", "title": ["FOOTING", "PILE"], "words": ["FOOTING", "PAD", "STRIP", "BEARING"],
                "label": "footings"},
    "pad": {"marks": r"^(?:F|PF)\d{1,2}$", "title": ["FOOTING"], "words": ["PAD", "FOOTING"], "label": "pad footings"},
    "strip footing": {"marks": r"^SF\d{1,2}$", "title": ["FOOTING"], "words": ["STRIP"], "label": "strip footings"},
    "stair": {"marks": r"^(?:ST|STAIR)\d{0,2}$", "title": ["STAIR"], "words": ["STAIR", "TREAD", "RISER", "LANDING", "FLIGHT"],
              "label": "stairs"},
}
KINDS = [("notes", r"NOTES"), ("schedule", r"SCHEDULE"), ("detail", r"DETAIL|TYPICAL"), ("elevation", r"ELEVATION"),
         ("section", r"SECTION"), ("setout plan", r"SETOUT|SET OUT"), ("plan", r"PLAN|ARRANGEMENT|SLAB|FOOTING|LAYOUT")]
KIND_ORDER = ["plan", "setout plan", "elevation", "section", "schedule", "detail", "notes", "other"]


def kind_of(title: str) -> str:
    t = (title or "").upper()
    for k, rx in KINDS:
        if re.search(rx, t):
            return k
    return "other"


def _norm(t: str) -> str:
    return (t or "").strip().upper().replace("I?", "H")


class SheetWords:
    """Words of every sheet, read once per drawing file and kept in the work folder."""

    def __init__(self, sheets, cache_dir: Path):
        self.sheets = sheets
        self.dir = Path(cache_dir) / "words"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.mem: dict[int, list] = {}

    def _path(self, s) -> Path:
        return self.dir / f"{s['sha256'][:16]}_{s['page_index']}.json"

    def words(self, sid: int) -> list[dict]:
        if sid in self.mem:
            return self.mem[sid]
        s = self.sheets.sheet(sid)
        p = self._path(s)
        if p.exists():
            w = json.loads(p.read_text())
        else:
            ix = self.sheets._index.get(sid)
            if ix is not None:
                w = [{"text": x["text"], "bbox": [round(v, 1) for v in x["bbox"]]} for x in ix.words]
            else:
                w = self._read(sid)
            p.write_text(json.dumps(w))
        self.mem[sid] = w
        return w

    def _read(self, sid: int) -> list[dict]:
        from ..pdf_source import extract_paths
        con = self.sheets.con()
        out = [{"text": r["text"], "bbox": [round(r["x0"], 1), round(r["y0"], 1), round(r["x1"], 1), round(r["y1"], 1)]}
               for r in con.execute("SELECT * FROM text_spans WHERE sheet_id = ?", (sid,))]
        role = con.execute("SELECT d.role FROM sheets s JOIN documents d ON d.id = s.document_id WHERE s.id = ?",
                           (sid,)).fetchone()[0]
        if role == "architectural":
            return out                    # the architectural set is real text: no stroke text to read
        try:
            from ..shx import glyphs_from_paths, group_words, read_words
            with self.sheets._lock:
                _, page = self.sheets.page(sid)
                paths = extract_paths(page)
            ws = group_words(glyphs_from_paths(paths))
            if self.sheets.alphabet_path and Path(self.sheets.alphabet_path).exists():
                from ..shx import Alphabet
                if self.sheets._alphabet is None:
                    self.sheets._alphabet = Alphabet.load(Path(self.sheets.alphabet_path))
                ws = read_words(ws, self.sheets._alphabet)
            out += [{"text": w.text, "bbox": [round(v, 1) for v in w.bbox]} for w in ws if len(w.glyphs) >= 2]
        except Exception:
            pass
        return out


def find_sheets(sheet_rows: list[dict], words_of, type_: str) -> dict:
    """Sheets with information about one element type, best first, each with its reasons."""
    prof = PROFILES.get(type_)
    if prof is None:
        return {"type": type_, "sheets": [], "note": f"QTM has no sheet profile for {type_} yet"}
    mark = re.compile(prof["marks"])
    out = []
    for s in sheet_rows:
        title = _norm(s["title"])
        ws = words_of(s["id"])
        texts = [_norm(w["text"]) for w in ws]
        why, score = [], 0.0
        t_hits = [k for k in prof["title"] if k in title]
        if t_hits:
            score += 10
            why.append(f"title: {s['title']}")
        marks = Counter(t for t in texts if mark.match(t))
        if marks:
            names = sorted(marks, key=lambda m: (re.sub(r"\d.*", "", m), int(re.sub(r"\D", "", m) or 0)))
            score += min(12, 2 + len(marks))
            why.append(f"shows {len(names)} {prof['label'][:-1] if prof['label'].endswith('s') else prof['label']} mark{'s' if len(names) > 1 else ''}: {_range(names)}")
        hits = Counter()
        for t in texts:
            for k in prof["words"]:
                if re.search(rf"\b{re.escape(k)}\b", t):
                    hits[k] += 1
        if hits:
            n = sum(hits.values())
            score += min(6, n * 0.5)
            why.append("mentions " + ", ".join(f"{k.lower()} ({v})" for k, v in hits.most_common(4)))
        if score < 2.5 or (not t_hits and not marks and sum(hits.values()) < 12):
            continue
        kind = kind_of(s["title"])
        if kind in ("notes", "detail", "schedule") and (t_hits or hits):
            score += 2
        boxes = [w["bbox"] for w in ws if mark.match(_norm(w["text"]))][:200]
        out.append({"id": s["id"], "number": s["number"], "title": s["title"], "set": s.get("role") or "",
                    "kind": kind, "score": round(score, 1), "why": why, "marks": boxes})
    out.sort(key=lambda x: (KIND_ORDER.index(x["kind"]), -x["score"], x["number"]))
    return {"type": type_, "label": prof["label"], "sheets": out}


def _range(names: list[str]) -> str:
    if len(names) <= 6:
        return ", ".join(names)
    return f"{', '.join(names[:4])} … {names[-1]}"
