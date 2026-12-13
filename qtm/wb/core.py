"""The workbench service: what the screen asks for and every action Zahoor takes.

It joins the element record (job.py), the sheets (sheets.py), the types (library.py) and the
quantity rules (quantities.py). Every action is one undoable change in the job.
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path

from ..takeoff_measure import measure as measure_shape
from .job import OPERATOR, Job, now
from .library import Library
from .quantities import RANK, element_quantities, weakest
from .sheets import MARK, THK, Sheets

TOL_PCT, TOL_MM = 0.005, 5.0          # written-dimension check: 0.5% or 5 mm, whichever is larger
LEVEL_WORDS = re.compile(r"\b(GROUND FLOOR|LEVEL \d+|ROOF TERRACE|ROOF|BASEMENT \d*|LOWER GROUND|PIT)\b")
COLOURS = ["#9467bd", "#8c564b", "#e377c2", "#17becf", "#bcbd22", "#ff7f0e", "#7f7f7f", "#393b79", "#637939"]
from . import rules as R


class RuleView(dict):
    """The rules one element uses: {key: (value, status)}, most specific scope first.
    Remembers which rules a quantity read, for the export (AT11.3) and the change list (AT6.5)."""
    def __init__(self, *a, sources=None, **k):
        super().__init__(*a, **k)
        self.sources = sources or {}
        self.used: set[str] = set()

    def get(self, key, default=None):
        self.used.add(key)
        return super().get(key, default)

    def src(self, key) -> str:
        return self.sources.get(key, "")


class Workbench:
    def __init__(self, work_dir: Path, db_path: Path, pdfs: list[dict], alphabet: Path | None):
        self.work_dir = Path(work_dir)
        self.job = Job(self.work_dir / "workbench_job.sqlite")
        self.library = Library(self.work_dir / "library.json")
        self.sheets = Sheets(db_path, alphabet, self.work_dir / "cache")
        from .finder import SheetWords
        self.words = SheetWords(self.sheets, self.work_dir / "cache")
        self.words_loading = ""
        from .grids import Grids
        self.grids = Grids(self.sheets, self.work_dir / "cache")
        self.grids_loading = ""
        self.pdfs = pdfs
        self.loading = "starting"
        self.notes: list[str] = []

    # ---------- start ----------
    def start(self):
        try:
            self.notes = self.sheets.load(self.pdfs, progress=lambda t: setattr(self, "loading", t))
            for p in self.pdfs:
                self.job.note_drawing(p["sha256"], p["path"])
            self.loading = ""
            if not self.job.meta("levels_read"):
                self.rules_loading = "reading the levels"
                try:
                    self.read_levels()
                except Exception as e:
                    self.notes.append(f"levels not read: {e}")
                finally:
                    self.rules_loading = ""
            self._read_all_words()
            self._read_all_grids()
            if not self.job.meta("rules_read"):
                self.rules_loading = "reading the general notes"
                try:
                    self.read_rules_from_notes(progress=lambda t: setattr(self, "rules_loading", t))
                finally:
                    self.rules_loading = ""
        except Exception as e:
            self.loading = f"error: {type(e).__name__}: {e}"

    def shas(self) -> list[str]:
        return [p["sha256"] for p in self.pdfs if p.get("sha256")]

    def sheet_list(self) -> list[dict]:
        out = self.sheets.list(self.shas())
        done: dict[str, int] = {}
        for m in self.job.rows("measurements"):
            done[f"{m['file_sha256']}/{m['page_index']}"] = done.get(f"{m['file_sha256']}/{m['page_index']}", 0) + 1
        for s in out:
            s["measured"] = done.get(f"{self._sha_of(s)}/{s['page']}", 0)
        return out

    def _sha_of(self, s) -> str | None:
        return next((p["sha256"] for p in self.pdfs if Path(p["path"]).name == s["set"]), None)

    def _sid(self, sha: str, page: int) -> int | None:
        con = self.sheets.con()
        r = con.execute("""SELECT s.id FROM sheets s JOIN documents d ON d.id = s.document_id
                           WHERE d.sha256 = ? AND s.page_index = ?""", (sha, page)).fetchone()
        return r["id"] if r else None

    # ---------- rules (F11) ----------
    def _rule_rows(self) -> list[dict]:
        out = []
        for r in self.job.rows("rules"):
            raw = json.loads(r["value_json"])
            d = raw if isinstance(raw, dict) and "v" in raw else {"v": raw}
            out.append({**r, "value": d["v"], "refs": d.get("refs", []), "options": d.get("options")})
        return out

    def rules(self) -> RuleView:
        """Project-level rules."""
        return self.rules_for(None)

    def rules_for(self, el: dict | None, sheets: list[str] | None = None, groups: list[int] | None = None) -> RuleView:
        """element > group > sheet > project: the most specific rule wins (AT11.9)."""
        rank = {"project": 0, "sheet": 1, "group": 2, "element": 3}
        best: dict[str, tuple] = {}
        for r in self._rule_rows():
            sc, k = r["scope"], r["scope_key"]
            if sc == "sheet" and k not in (sheets or []):
                continue
            if sc == "group" and (not groups or int(k or -1) not in groups):
                continue
            if sc == "element" and (el is None or str(el["id"]) != k):
                continue
            if r["value"] is None:
                if r["key"] not in best:
                    best[r["key"]] = (-1, None, "Unresolved", r["source"] or "")
                continue
            if r["key"] not in best or rank[sc] > best[r["key"]][0]:
                where = {"project": "project rule", "sheet": f"rule for {k} only", "group": "group rule",
                         "element": "this element's own rule"}[sc]
                shts = list(dict.fromkeys(f["sheet"] for f in r["refs"]))
                short = f"read from {', '.join(shts)}" if shts else (r["source"] or "")
                best[r["key"]] = (rank[sc], r["value"], r["status"], f"{where}, {short}, {r['status']}")
        rv = RuleView({k: (v[1], v[2]) for k, v in best.items() if v[1] is not None},
                      sources={k: v[3] for k, v in best.items()})
        return rv

    def rule_list(self) -> list[dict]:
        """Every rule for the Rules tab: what is set, what was read from the notes, and what QTM still asks."""
        rows = self._rule_rows()
        keys = list(R.FIXED) + [f"kgm:{b}" for b in R.BARS]
        lv = sorted([r for r in rows if r["key"].startswith("level:") and r["scope"] == "project"],
                    key=lambda r: r["value"] if r["value"] is not None else -1)
        for r in lv:
            keys += [r["key"]] + ([f"slab:{r['key'][6:]}"] if r["key"] != "level:Lift Pit" else [])
        keys += sorted({r["key"] for r in rows} - set(keys))
        out = []
        for k in keys:
            g, label, kind, unit = R.rule_def(k)
            mine = [r for r in rows if r["key"] == k]
            if not mine:
                out.append({"key": k, "group": g, "label": label, "kind": kind, "unit": unit, "scope": "project",
                            "scope_key": "", "value": None, "status": "Unresolved", "source": "", "refs": [], "id": None,
                            "options": None})
            for r in mine:
                out.append({"key": k, "group": g, "label": label, "kind": kind, "unit": unit, "scope": r["scope"],
                            "scope_key": r["scope_key"], "value": r["value"],
                            "status": "Unresolved" if r["value"] is None else r["status"], "source": r["source"],
                            "refs": r["refs"], "id": r["id"], "options": r["options"]})
        return out

    def _snapshot(self) -> dict:
        return {e["id"]: (e["name"], {p: e["totals"][p] for p in e["totals"]}, e["status"]) for e in self.elements()}

    def _changed(self, before: dict) -> list[str]:
        after = self._snapshot()
        out = []
        for i, (n, t, s) in after.items():
            if i in before and (before[i][1] != t or before[i][2] != s):
                parts = []
                for p in ("Pour", "Form", "Reo"):
                    for u in set(before[i][1].get(p, {})) | set(t.get(p, {})):
                        a, b = before[i][1].get(p, {}).get(u, 0), t.get(p, {}).get(u, 0)
                        if abs(a - b) > 1e-9:
                            parts.append(f"{p} {a:.4f} -> {b:.4f} {u}")
                if before[i][2] != s:
                    parts.append(f"{before[i][2]} -> {s}")
                out.append(f"{n}: " + ", ".join(parts))
        return out

    def set_rule(self, key: str, value, scope: str = "project", scope_key: str = "") -> dict:
        R.rule_def(key)
        if scope not in ("project", "sheet", "group", "element"):
            raise ValueError("scope must be project, sheet, group or element")
        value = R.parse_value(key, value) if value not in (None, "") else None
        if value is None:
            raise ValueError("enter a value (or delete the rule)")
        before = self._snapshot()
        old = [r for r in self._rule_rows() if r["key"] == key and r["scope"] == scope and r["scope_key"] == str(scope_key)]
        refs = old[0]["refs"] if old else []
        where = "" if scope == "project" else f" for {scope} {scope_key}"
        with self.job.change(f"rule {R.rule_def(key)[1]}{where} = {value}") as c:
            for r in old:
                c.delete("rules", r["id"])
            c.insert("rules", scope=scope, scope_key=str(scope_key), key=key,
                     value_json=json.dumps({"v": value, "refs": refs}), status="Verified",
                     source=(old[0]["source"] + f"; confirmed by {OPERATOR}") if old and old[0]["value"] == value
                     else f"set by {OPERATOR}", at=now())
        return {"ok": True, "changed": self._changed(before)}

    def confirm_rule(self, rid: int) -> dict:
        r = next(x for x in self._rule_rows() if x["id"] == rid)
        if r["value"] is None:
            raise ValueError("the notes disagree on this rule: choose a value first")
        before = self._snapshot()
        with self.job.change(f"confirm rule {R.rule_def(r['key'])[1]} = {r['value']}") as c:
            c.update("rules", rid, status="Verified", source=(r["source"] or "") + f"; confirmed by {OPERATOR}")
        return {"ok": True, "changed": self._changed(before)}

    def confirm_rules(self, ids: list[int]) -> dict:
        before = self._snapshot()
        rows = {x["id"]: x for x in self._rule_rows()}
        with self.job.change(f"confirm {len(ids)} rules") as c:
            for i in ids:
                r = rows.get(int(i))
                if r and r["value"] is not None and r["status"] != "Verified":
                    c.update("rules", r["id"], status="Verified", source=(r["source"] or "") + f"; confirmed by {OPERATOR}")
        return {"ok": True, "changed": self._changed(before)}

    def delete_rule(self, rid: int) -> dict:
        r = next(x for x in self._rule_rows() if x["id"] == rid)
        before = self._snapshot()
        with self.job.change(f"delete rule {R.rule_def(r['key'])[1]} ({r['scope']} {r['scope_key']})".strip()) as c:
            c.delete("rules", rid)
        return {"ok": True, "changed": self._changed(before)}

    def read_rules_from_notes(self, progress=None) -> dict:
        """F11: pre-fill the rule form from the general notes and the detail sheets. Pre-filled rules are
        Provisional with their source; notes that disagree leave the rule Unresolved with both values (AT11.8).
        Rules Zahoor already has are never overwritten."""
        sheets = [s for s in self.sheets.list(self.shas()) if s.get("role", "structural") != "architectural"]
        pick = [s for s in sheets if re.search(r"NOTES|DETAIL|SCHEDULE", (s["title"] or "").upper())]
        found = []
        for i, s in enumerate(pick):
            if progress:
                progress(f"reading the notes on {s['number']} ({i + 1} of {len(pick)})")
            try:
                ix = self.sheets.index(s["id"])
            except Exception:
                continue
            for p in R.proposals_from(ix.words):
                p.update(sid=s["id"], sheet=s["number"], rev=s["revision"])
                found.append(p)
        merged = R.merge(found)
        have = {r["key"] for r in self._rule_rows() if r["scope"] == "project"}
        added = 0
        with self.job.change(f"read {len(merged)} rules from the notes on {len(pick)} sheets") as c:
            for k, e in merged.items():
                if k in have:
                    continue
                refs = [{"sid": f["sid"], "sheet": f["sheet"], "rev": f["rev"], "bbox": f["bbox"], "note": f["note"],
                         "value": v} for v, fs in e["values"].items() for f in fs]
                if e["agreed"]:
                    src = "; ".join(f"{f['sheet']} rev {f['rev']}: {f['note']}" for f in next(iter(e["values"].values())))
                    c.insert("rules", scope="project", scope_key="", key=k, value_json=json.dumps({"v": e["value"], "refs": refs}),
                             status="Provisional", source=f"read from {src}", at=now())
                else:
                    opts = {str(v): ", ".join(f"{f['sheet']} ({f['note']})" for f in fs) for v, fs in e["values"].items()}
                    c.insert("rules", scope="project", scope_key="", key=k,
                             value_json=json.dumps({"v": None, "refs": refs, "options": opts}), status="Unresolved",
                             source="the notes disagree: " + "; ".join(f"{v} on {w}" for v, w in opts.items()), at=now())
                added += 1
            for b, kg in R.AS4671_KGM.items():
                if f"kgm:{b}" not in have:
                    c.insert("rules", scope="project", scope_key="", key=f"kgm:{b}", value_json=json.dumps({"v": kg}),
                             status="Provisional", source="AS/NZS 4671 nominal mass", at=now())
        self.job.set_meta("rules_read", now())
        return {"ok": True, "sheets": [s["number"] for s in pick], "added": added}

    # ---------- which sheets carry information about a type ----------
    def _read_all_words(self):
        rows = self.sheets.list(self.shas())
        try:
            for i, s in enumerate(rows):
                self.words_loading = f"reading the words on every sheet ({i + 1} of {len(rows)})"
                try:
                    self.words.words(s["id"])
                except Exception:
                    pass
        finally:
            self.words_loading = ""

    # ---------- grid lines (locating elements) ----------
    def _structural(self):
        return [s for s in self.sheets.list(self.shas()) if s.get("role") != "architectural"]

    def _read_all_grids(self):
        rows = self._structural()
        try:
            for i, s in enumerate(rows):
                self.grids_loading = f"reading the grid lines ({i + 1} of {len(rows)})"
                try:
                    self.grids.get(s["id"], keep_index=False)
                except Exception:
                    pass
        finally:
            self.grids_loading = ""

    def sheet_grids(self, sid: int) -> dict:
        return self.grids.get(sid)

    def grid_register(self) -> dict:
        """Every sheet's grid, and whether the plans agree with each other."""
        from .grids import compare
        per, ks, rows = {}, {}, []
        for s in self._structural():
            g = self.grids.cached(s["id"])
            if not g:
                continue
            rows.append({"sid": s["id"], "sheet": s["number"], "title": s["title"],
                         "grids": [x["label"] for x in g["grids"]], "shown": g.get("shown", [])})
            if g["grids"]:
                per[s["number"]] = g["grids"]
                ks[s["number"]] = g.get("mm_per_pt")
        return {"sheets": rows, "issues": compare(per, ks), "reading": self.grids_loading}

    def goto_grid(self, sid: int, text: str) -> dict:
        from .grids import locate
        g = self.grids.get(sid)
        if not g["grids"]:
            raise ValueError(f"QTM found no grid lines on {g.get('sheet', 'this sheet')}")
        return {"bbox": locate(g["grids"], text)}

    def grid_of(self, sid: int, geom) -> dict:
        from .grids import address
        g = self.grids.cached(sid)
        if not g or not g["grids"]:
            return {"text": "", "parts": {}, "detail": {}}
        return address(g["grids"], geom, g.get("mm_per_pt"))

    def related_sheets(self, parts: dict, exclude: str | None = None, mark: str | None = None) -> list[dict]:
        """Sections, elevations and details that show the same grid lines (or carry the element's mark)."""
        from .finder import kind_of
        want = set()
        for fam, t in parts.items():
            want |= set(re.split(r"[–\-]", re.sub(r"[+−]\d.*$", "", t)))
        want.discard("")
        out = []
        for s in self._structural():
            if s["number"] == exclude:
                continue
            g = self.grids.cached(s["id"])
            kind = kind_of(s["title"])
            if kind == "plan":
                continue
            shown = set((g or {}).get("shown", []))
            hit = sorted(want & shown)
            has_mark = False
            if mark:
                try:
                    has_mark = any(w["text"].strip().upper().replace("I?", "H") == mark.upper() for w in self.words.words(s["id"]))
                except Exception:
                    has_mark = False
            if (want and len(hit) == len(want)) or has_mark:
                out.append({"sid": s["id"], "sheet": s["number"], "title": s["title"], "kind": kind,
                            "why": ("shows grids " + ", ".join(hit) if hit else "") +
                                   (("; " if hit else "") + f"has {mark} written on it" if has_mark else "")})
        return out[:12]

    def _mark_places(self, mark: str) -> list[dict]:
        c = getattr(self, "_mark_cache", None)
        if c is None:
            c = self._mark_cache = {}
        if mark not in c:
            if self.words_loading or self.grids_loading:
                return []                       # still reading: don't cache a half answer
            c[mark] = self.locate_mark(mark)
        return c[mark]

    def locate_mark(self, mark: str) -> list[dict]:
        """Where a mark (CW2, C12) is written on the plans, with the grid address of each place."""
        from shapely.geometry import box as sbox
        from .finder import kind_of
        out = []
        m = mark.strip().upper()
        for s in self._structural():
            if kind_of(s["title"]) != "plan":
                continue
            try:
                ws = self.words.words(s["id"])
            except Exception:
                continue
            for w in ws:
                if w["text"].strip().upper().replace("I?", "H") == m:
                    a = self.grid_of(s["id"], sbox(*w["bbox"]))
                    out.append({"sid": s["id"], "sheet": s["number"], "title": s["title"], "bbox": w["bbox"],
                                "grid": a["text"]})
        return out

    def find_sheets(self, type_: str) -> dict:
        from .finder import find_sheets
        rows = self.sheets.list(self.shas())
        res = find_sheets(rows, self.words.words, type_)
        res["reading"] = self.words_loading
        return res

    # ---------- levels and heights (F12) ----------
    def read_levels(self, progress=None) -> dict:
        """Build the level table from the sections, elevations and setout plans (Provisional, with sources)."""
        import pymupdf
        from .levels import scan
        paths = {Path(p["path"]).name: p["path"] for p in self.pdfs}
        rows = [{**s, "path": paths.get(s["set"])} for s in self.sheets.list(self.shas()) if paths.get(s["set"])]
        docs: dict = {}
        if progress:
            progress("reading the levels from the sections and elevations")
        res = scan(rows, lambda p: docs.setdefault(p, pymupdf.open(p)))
        have = {r["key"] for r in self._rule_rows() if r["scope"] == "project"}
        added = 0
        with self.job.change(f"read the level table ({len(res['rows'])} levels)") as c:
            for r in res["rows"]:
                k = f"level:{r['name']}"
                if k in have:
                    continue
                refs = [{"sid": x["sid"], "sheet": x["sheet"], "rev": x["rev"], "note": x["text"], "value": r["rl"]} for x in r["sources"]]
                if r["rl"] is not None:
                    c.insert("rules", scope="project", scope_key="", key=k, value_json=json.dumps({"v": r["rl"], "refs": refs}),
                             status="Provisional", at=now(),
                             source="read from " + ", ".join(f"{x['sheet']} ('{x['text']}')" for x in r["sources"][:4])
                             + (f" and {len(r['sources']) - 4} more" if len(r["sources"]) > 4 else ""))
                else:
                    c.insert("rules", scope="project", scope_key="", key=k,
                             value_json=json.dumps({"v": None, "refs": refs, "options": {v: ", ".join(w) for v, w in r["options"].items()}}),
                             status="Unresolved", at=now(),
                             source="the sheets disagree: " + "; ".join(f"{v} on {', '.join(w)}" for v, w in r["options"].items()))
                added += 1
        self.job.set_meta("levels_read", now())
        return {"ok": True, "levels": [(r["name"], r["rl"]) for r in res["rows"]], "added": added}

    def level_table(self, rules=None) -> list[dict]:
        rules = rules if rules is not None else self.rules()
        rows = []
        for k, (v, st) in rules.items():
            if k.startswith("level:"):
                name = k[6:]
                slab = rules.get(f"slab:{name}")
                rows.append({"name": name, "rl": v, "status": st, "slab_mm": slab[0] if slab else None,
                             "slab_status": slab[1] if slab else "Unresolved", "source": rules.src(k)})
        rows.sort(key=lambda r: r["rl"])
        return rows

    def _height_from_levels(self, el: dict, rules) -> dict | None:
        """F12: a wall's or column's height from the level table, with its working, or what is missing."""
        if el["type"] not in ("wall", "column") or not el.get("level"):
            return None
        if (el["fields"].get("height_m") or {}).get("value") not in (None, ""):
            return None
        table = [r for r in self.level_table(rules) if r["name"] != "Lift Pit"]
        lv = (el["level"] or "").strip().lower()
        lv = {"gf": "ground floor", "ground": "ground floor", "l1": "level 1", "l2": "level 2", "l3": "level 3",
              "l4": "level 4", "l5": "level 5"}.get(lv, lv)
        i = next((j for j, r in enumerate(table) if r["name"].lower() == lv), None)
        if lv in ("lift pit", "pit"):
            pit = next((r for r in self.level_table(rules) if r["name"] == "Lift Pit"), None)
            if pit and table:
                return self._height(pit, table[0], rules)
        if i is None:
            return None
        if i + 1 >= len(table):
            return {"issue": f"no level above {table[i]['name']} in the level table"}
        return self._height(table[i], table[i + 1], rules)

    def _height(self, here: dict, above: dict, rules) -> dict:
        conv, cst = rules.get("height_convention") or (None, "Unresolved")
        if conv is None:
            return {"issue": "set the wall and column height convention in Rules (floor to floor less slab above, or floor to floor)"}
        less = "less" in str(conv).lower() or "soffit" in str(conv).lower()
        f2f = above["rl"] - here["rl"]
        if less:
            if above["slab_mm"] is None:
                return {"issue": f"enter the slab thickness at {above['name']} in Rules > Levels"}
            h = f2f - above["slab_mm"] / 1000
            txt = (f"level table: {above['name']} {above['rl']:.3f} - {here['name']} {here['rl']:.3f} "
                   f"- slab {above['slab_mm'] / 1000:.3f} = {h:.3f} m")
            st = weakest(above["status"], here["status"], above["slab_status"], cst)
        else:
            h = f2f
            txt = f"level table: {above['name']} {above['rl']:.3f} - {here['name']} {here['rl']:.3f} = {h:.3f} m (floor to floor)"
            st = weakest(above["status"], here["status"], cst)
        return {"value": round(h, 4), "status": st, "source": txt}

    # ---------- elements ----------
    def _measure(self, sid: int, kind: str, points: list, holes: list, role: str, how: str,
                 written_mm=None, label: str = "") -> dict:
        s = self.sheets.sheet(sid)
        k, status, note, _ = self.sheets.scale(sid)
        row = {"kind": kind, "role": role, "sheet": s["drawing_number"] or f"page {s['page_index'] + 1}",
               "revision": s["revision"], "file_sha256": s["sha256"], "page_index": s["page_index"],
               "points_json": json.dumps(points), "holes_json": json.dumps(holes or []), "mm_per_pt": k,
               "scale_status": status, "scale_note": note, "how": how, "created_at": now(),
               "written_mm": float(written_mm) if written_mm not in (None, "") else None,
               "length_m": None, "area_m2": None, "perimeter_m": None, "count": None}
        if kind == "count":
            row["count"] = len(points)
            return row
        if k is None:
            raise ValueError(f"{row['sheet']} has no usable scale ({note}), so nothing can be measured on it")
        m = measure_shape(kind, row["sheet"], s["revision"], points, holes or [], k, status, note)
        row.update(length_m=m.length_m, area_m2=m.area_m2, perimeter_m=m.perimeter_m, points_json=json.dumps(m.points))
        return row

    def suggest(self, sid: int, bbox, at=None, rings=None) -> dict:
        """What QTM can read near a selection: a mark (CW1) and a thickness (200 THK). Provisional."""
        tags = self.sheets.nearby_tags(sid, bbox)
        if at:
            tags.sort(key=lambda w: (w["dist"], math.hypot((w["bbox"][0] + w["bbox"][2]) / 2 - at[0],
                                                            (w["bbox"][1] + w["bbox"][3]) / 2 - at[1])))
        out: dict = {}
        for w in tags:
            t = w["text"].strip().upper()
            if "name" not in out and MARK.match(t):
                out["name"] = {"value": t, "source": f"{w['kind']} '{w['text']}' next to it"}
            m = THK.match(t)
            if "thickness_mm" not in out and m:
                out["thickness_mm"] = {"value": int(m.group(1)), "source": f"{w['kind']} '{w['text']}' next to it"}
        if rings and "thickness_mm" not in out:
            # a wall-like fill: its width is 2 x area / perimeter (exact for a strip, close for an L or a ring)
            from shapely.geometry import Polygon
            k = self.sheets.scale(sid)[0]
            polys = [Polygon(r["outer"], r["holes"]) for r in rings]
            a, p = sum(x.area for x in polys), sum(x.length for x in polys)
            if k and p and 2 * a / p * k < 1500:
                t = 2 * a / p * k
                out["thickness_mm"] = {"value": int(round(t / 5) * 5),
                                       "source": f"width of the fill measured on the drawing ({t:.0f} mm, rounded to 5 mm)"}
        s = self.sheets.sheet(sid)
        lv = LEVEL_WORDS.search((s["title"] or "").upper())
        if lv:
            out["level"] = {"value": lv.group(1).title(), "source": f"title of {s['drawing_number']}"}
        if "name" in out:
            prefix = re.match(r"[A-Z]+", out["name"]["value"]).group(0)
            guess = {"CW": "wall", "W": "wall", "RW": "wall", "C": "column", "PC": "pile cap", "P": "pile",
                     "SF": "strip footing", "B": "beam", "BB": "band beam", "S": "slab", "PF": "pad", "F": "footing"}.get(prefix)
            if guess:
                out["type"] = {"value": guess, "source": f"marks starting {prefix} are usually {guess}s"}
        # what Zahoor chose last time for this kind of mark (learning from his corrections, AT-L2)
        if "name" in out:
            prefix = re.match(r"[A-Z]+", out["name"]["value"]).group(0)
            past = [e for e in self.job.rows("elements") if re.match(rf"^{prefix}\d", e["name"] or "")]
            if past:
                last = past[-1]
                out["type"] = {"value": last["type"], "source": f"you typed {last['name']} as {last['type']}"}
                if last["subtype"]:
                    out["subtype"] = {"value": last["subtype"], "source": f"you gave {last['name']} this sub-type"}
        if rings:
            # a broad outline (many metres across) is a slab or footing, not the wall or column whose tag sits nearby
            from shapely.geometry import Polygon
            k = self.sheets.scale(sid)[0]
            polys = [Polygon(r["outer"], r["holes"]) for r in rings]
            a, p = sum(x.area for x in polys), sum(x.length for x in polys)
            if k and p and 2 * a / p * k >= 1500 and a * (k / 1000) ** 2 >= 4 and \
                    out.get("type", {}).get("value") not in ("slab", "footing", "pad", "pile cap", "lid"):
                lvl = out.get("level", {}).get("value") or ""
                out.pop("subtype", None)
                out["name"] = {"value": f"Slab {lvl}".strip(), "source": "the outline is several metres across, so QTM took it for a slab"}
                out["type"] = {"value": "slab", "source": f"outline {a * (k / 1000) ** 2:.1f} m2, far wider than a wall or column"}
        # where it is, in grid terms
        from shapely.geometry import Polygon, box as sbox
        try:
            geom = sbox(*bbox)
            if rings:
                geom = Polygon(rings[0]["outer"], rings[0]["holes"]).buffer(0)
            g = self.grid_of(sid, geom)
            if g["text"]:
                out["grid"] = {"value": g["text"], "detail": g["detail"], "source": f"grid lines of {s['drawing_number']}"}
        except Exception:
            pass
        # is it already in the list? (an element measured here on this sheet)
        try:
            out["existing"] = self._elements_at(sid, sbox(*bbox))
        except Exception:
            out["existing"] = []
        t = out.get("type", {}).get("value")
        bits = [f"a {t}" if t else "something QTM can't name yet",
                out["name"]["value"] if "name" in out and t != "slab" else "",
                f"on {out['level']['value']}" if "level" in out else "",
                f"at {out['grid']['value']}" if "grid" in out else ""]
        out["says"] = "This looks like " + " ".join(b for b in bits if b) + "."
        return out

    def _elements_at(self, sid: int, geom) -> list[dict]:
        from shapely.geometry import Polygon
        s = self.sheets.sheet(sid)
        hits = {}
        for m in self.job.rows("measurements"):
            if m.get("deleted") or m["file_sha256"] != s["sha256"] or m["page_index"] != s["page_index"]:
                continue
            pts = [(p["x"], p["y"]) for p in json.loads(m["points_json"])]
            if m["kind"] != "area" or len(pts) < 3:
                continue
            try:
                pg = Polygon(pts).buffer(0)
            except Exception:
                continue
            inter = pg.intersection(geom).area
            if inter > 0.5 * min(pg.area, geom.area or 1):
                hits[m["element_id"]] = m["id"]
        els = {e["id"]: e for e in self.job.rows("elements")}
        return [{"id": i, "name": els[i]["name"], "type": els[i]["type"], "mid": mid} for i, mid in hits.items() if i in els]

    def create_element(self, d: dict) -> dict:
        type_ = d.get("type") or "other"
        if type_ not in self.library.types():
            raise ValueError(f"unknown type {type_}")
        fields = {}
        for k, v in (d.get("fields") or {}).items():
            if v in (None, ""):
                continue
            fields[k] = v if isinstance(v, dict) else {"value": v, "status": "Verified", "source": f"typed by {OPERATOR}"}
        name = (d.get("name") or "").strip() or f"{type_} {len(self.job.rows('elements')) + 1}"
        with self.job.change(f"new {type_} {name}") as c:
            eid = c.insert("elements", name=name, type=type_, subtype=d.get("subtype") or None,
                           level=d.get("level") or None, zone=d.get("zone") or None, fields_json=json.dumps(fields),
                           created_at=now(), updated_at=now())
            if d.get("measurement"):
                self._add_measurement(c, eid, d["measurement"])
            for g in d.get("groups") or []:
                c.insert("element_groups", element_id=eid, group_id=int(g))
        return {"ok": True, "id": eid}

    def _add_measurement(self, c, eid: int, m: dict) -> int:
        if m["kind"] == "typed":
            row = self._typed(m)
        else:
            row = self._measure(int(m["sheet_id"]), m["kind"], m["points"], m.get("holes") or [],
                                m.get("role") or self._default_role(m["kind"]), m.get("how") or "drawn",
                                m.get("written_mm"))
        if row["kind"] == "count":
            self._refuse_double_count(eid, row)
        row["label"] = m.get("label") or ""
        return c.insert("measurements", element_id=eid, **{k: v for k, v in row.items() if k != "label"},
                        **({} if not row["label"] else {}))

    def _typed(self, m: dict) -> dict:
        """A value typed in, not drawn: an opening W x H, a length or an area. Its source is the operator."""
        w, h = float(m.get("w_m") or 0), float(m.get("h_m") or 0)
        n = int(m.get("number") or 1)
        role = m.get("role") or "opening"
        pts = {"w_m": w, "h_m": h, "number": n, "label": m.get("label") or "", "source": m.get("source") or ""}
        row = {"kind": "typed", "role": role, "sheet": m.get("sheet") or "typed", "revision": m.get("revision"),
               "file_sha256": None, "page_index": None, "points_json": json.dumps(pts), "holes_json": "[]",
               "mm_per_pt": None, "scale_status": "Verified", "scale_note": f"typed by {OPERATOR}", "how": "typed",
               "created_at": now(), "written_mm": None, "length_m": None, "area_m2": None, "perimeter_m": None,
               "count": n}
        if role == "opening":
            row["area_m2"] = w * h
        elif role == "length":
            row["length_m"] = w
        elif role == "plan":
            row["area_m2"], row["perimeter_m"] = w * (h or 1), 0.0
        return row

    def _refuse_double_count(self, eid: int, row: dict):
        pts = json.loads(row["points_json"])
        for i, p in enumerate(pts):
            for q in pts[:i]:
                if math.dist((p["x"], p["y"]), (q["x"], q["y"])) < 4:
                    raise ValueError("that item is already counted (two clicks on the same spot)")

    def _default_role(self, kind: str) -> str:
        return {"area": "plan", "line": "length", "polyline": "length", "count": "count"}[kind]

    def add_measurement(self, eid: int, m: dict) -> dict:
        el = self.job.row("elements", eid)
        with self.job.change(f"measure {el['name']} ({m.get('role') or m['kind']})") as c:
            mid = self._add_measurement(c, eid, m)
        return {"ok": True, "id": mid}

    def add_count_point(self, eid: int, sheet_id: int, x: float, y: float) -> dict:
        """One click of the count tool: add to the element's count on this sheet, refuse a double click."""
        el = self.job.row("elements", eid)
        s = self.sheets.sheet(sheet_id)
        mine = [m for m in self.job.rows("measurements", "deleted = 0 AND element_id = ? AND kind = 'count'", (eid,))
                if m["file_sha256"] == s["sha256"] and m["page_index"] == s["page_index"]]
        hit = self.sheets.pick(sheet_id, x, y, 1.5)
        for m in mine:
            for p in json.loads(m["points_json"]):
                same_fill = hit and hit["what"] == "fill" and _inside(hit["rings"], p["x"], p["y"])
                if math.dist((p["x"], p["y"]), (x, y)) < 4 or same_fill:
                    raise ValueError(f"already counted: that one is in {el['name']}'s count")
        with self.job.change(f"count {el['name']} +1") as c:
            if mine:
                m = mine[-1]
                pts = json.loads(m["points_json"]) + [{"x": x, "y": y}]
                c.update("measurements", m["id"], points_json=json.dumps(pts), count=len(pts))
            else:
                self._add_measurement(c, eid, {"kind": "count", "sheet_id": sheet_id, "points": [{"x": x, "y": y}], "how": "drawn"})
        return {"ok": True}

    def update_element(self, eid: int, d: dict) -> dict:
        el = self.job.row("elements", eid)
        vals = {k: (d[k] or None) for k in ("name", "type", "subtype", "level", "zone") if k in d}
        if "name" in vals and not vals["name"]:
            raise ValueError("an element needs a name")
        if vals.get("type") and vals["type"] not in self.library.types():
            raise ValueError(f"unknown type {vals['type']}")
        what = ", ".join(f"{k} {el[k] or '-'} to {v or '-'}" for k, v in vals.items() if el[k] != v)
        if not what:
            return {"ok": True}
        vals["updated_at"] = now()
        if el["confirmed_at"]:
            vals.update(confirmed_at=None, confirmed_by=None)       # a changed element must be confirmed again
        with self.job.change(f"{el['name']}: {what}") as c:
            c.update("elements", eid, **vals)
        return {"ok": True}

    def set_field(self, eid: int, key: str, value, status: str = "Verified", source: str | None = None) -> dict:
        el = self.job.row("elements", eid)
        fields = json.loads(el["fields_json"])
        old = fields.get(key, {}).get("value")
        if value in (None, ""):
            fields.pop(key, None)
        else:
            fields[key] = {"value": value, "status": status, "source": source or f"typed by {OPERATOR}"}
        vals = {"fields_json": json.dumps(fields), "updated_at": now()}
        if el["confirmed_at"]:
            vals.update(confirmed_at=None, confirmed_by=None)
        with self.job.change(f"{el['name']}: {key} {old if old is not None else '-'} to {value if value not in (None, '') else '-'}") as c:
            c.update("elements", eid, **vals)
        return {"ok": True}

    def add_bars(self, eid: int, b: dict) -> dict:
        """A bar set on an element (F6 Reo): bar size, spacing and run or a count, length or 'height', laps, cogs."""
        el = self.job.row("elements", eid)
        fields = json.loads(el["fields_json"])
        bar = str(b.get("bar") or "").upper().strip()
        if not re.match(r"^N\d{2}$", bar):
            raise ValueError("bar size like N16")
        keep = {k: b[k] for k in ("label", "spacing_mm", "run_m", "count", "length_m", "length", "laps", "cogs", "slab_mm")
                if b.get(k) not in (None, "")}
        keep.update(bar=bar, status=b.get("status") or "Verified", source=b.get("source") or f"typed by {OPERATOR}")
        sets = (fields.get("bars") or {}).get("value") or []
        sets.append(keep)
        fields["bars"] = {"value": sets, "status": "Verified", "source": f"bar sets typed by {OPERATOR}"}
        vals = {"fields_json": json.dumps(fields), "updated_at": now()}
        if el["confirmed_at"]:
            vals.update(confirmed_at=None, confirmed_by=None)
        what = keep.get("label") or (f"{bar} @ {keep.get('spacing_mm')}" if keep.get("spacing_mm") else f"{keep.get('count')} {bar}")
        with self.job.change(f"{el['name']}: add bars {what}") as c:
            c.update("elements", eid, **vals)
        return {"ok": True}

    def delete_bars(self, eid: int, index: int) -> dict:
        el = self.job.row("elements", eid)
        fields = json.loads(el["fields_json"])
        sets = (fields.get("bars") or {}).get("value") or []
        gone = sets.pop(int(index))
        if sets:
            fields["bars"]["value"] = sets
        else:
            fields.pop("bars", None)
        with self.job.change(f"{el['name']}: remove bars {gone.get('label') or gone['bar']}") as c:
            c.update("elements", eid, fields_json=json.dumps(fields), updated_at=now(),
                     **({"confirmed_at": None, "confirmed_by": None} if el["confirmed_at"] else {}))
        return {"ok": True}

    def accept_field(self, eid: int, key: str) -> dict:
        el = self.job.row("elements", eid)
        fields = json.loads(el["fields_json"])
        f = fields[key]
        f["status"] = "Verified"
        f["source"] = f"{f.get('source', '')}; accepted by {OPERATOR} {now()}"
        with self.job.change(f"{el['name']}: accept {key} {f['value']}") as c:
            c.update("elements", eid, fields_json=json.dumps(fields), updated_at=now())
        return {"ok": True}

    def confirm(self, eid: int, yes: bool = True) -> dict:
        el = self.job.row("elements", eid)
        info = self.element_info(el)
        if yes and info["blocking"]:
            raise ValueError(f"{el['name']} cannot be confirmed yet: " + "; ".join(info["blocking"]))
        with self.job.change(f"{'confirm' if yes else 'unconfirm'} {el['name']}") as c:
            c.update("elements", eid, confirmed_by=OPERATOR if yes else None, confirmed_at=now() if yes else None)
        return {"ok": True}

    def delete_element(self, eid: int) -> dict:
        el = self.job.row("elements", eid)
        with self.job.change(f"delete {el['name']}") as c:
            c.delete("elements", eid)
            for m in self.job.rows("measurements", "deleted = 0 AND element_id = ?", (eid,)):
                c.delete("measurements", m["id"])
            for g in self.job.rows("element_groups", "deleted = 0 AND element_id = ?", (eid,)):
                c.delete("element_groups", g["id"])
        return {"ok": True}

    def delete_measurement(self, mid: int) -> dict:
        m = self.job.row("measurements", mid)
        el = self.job.row("elements", m["element_id"])
        with self.job.change(f"{el['name']}: remove a {m['kind']} on {m['sheet']}") as c:
            c.delete("measurements", mid)
            if el["confirmed_at"]:
                c.update("elements", el["id"], confirmed_at=None, confirmed_by=None)
        return {"ok": True}

    def answer_conflict(self, mid: int, use: str, reason: str = "") -> dict:
        """A measured length that disagrees with its written dimension: keep both on record and decide."""
        m = self.job.row("measurements", mid)
        el = self.job.row("elements", m["element_id"])
        q = f"{el['name']}: measured {m['length_m'] * 1000:,.0f} mm vs written {m['written_mm']:,.0f} mm on {m['sheet']}"
        with self.job.change(f"answer: {q} -> {use}") as c:
            c.insert("answers", element_id=el["id"], question=q, answer=use, reason=reason or None, by=OPERATOR, at=now())
            if use == "written":
                # the written figure wins (spec: written dims win over scaled); the drawn line is kept as evidence
                k = m["written_mm"] / 1000 / m["length_m"]
                c.update("measurements", mid, length_m=m["written_mm"] / 1000,
                         scale_note=(m["scale_note"] or "") + f"; set to the written {m['written_mm']:,.0f} mm by {OPERATOR} (drawn x {k:.4f})")
        return {"ok": True}

    # ---------- measure it for me (F5) ----------
    def split_core(self, sid: int, x: float, y: float, owners: dict | None = None, seed=None) -> dict:
        """A core's wall fill split into walls, named from the tags beside each face."""
        from shapely.geometry import Point, Polygon
        from .trace import walls_of_core
        hit = self.sheets.pick(sid, x, y, 2)
        if not hit or hit["what"] != "fill":
            raise ValueError("click on the wall fill of a core")
        ring = next((r for r in hit["rings"] if r["holes"]), None)
        if ring is None:
            raise ValueError("this fill does not go round a shaft; trace or measure its walls one by one")
        region = Polygon(ring["outer"], ring["holes"])
        if seed is None:
            hole = max((Polygon(h) for h in ring["holes"]), key=lambda h: h.area)
            seed = hole.representative_point().coords[0]
        res = walls_of_core(region, seed, owners)
        k = self.sheets.scale(sid)[0]
        if not k:
            raise ValueError("this sheet has no usable scale")
        out = {"sid": sid, "owners": res["owners"], "closes": res["closes"],
               "region_m2": res["region_area_pt2"] * (k / 1000) ** 2, "sum_m2": res["sum_area_pt2"] * (k / 1000) ** 2,
               "inner_mm": [round((res["inner"][2] - res["inner"][0]) * k, 1), round((res["inner"][3] - res["inner"][1]) * k, 1)],
               "walls": [], "pieces": []}
        ix0, iy0, ix1, iy1 = res["inner"]
        mids = {"top": ((ix0 + ix1) / 2, iy0), "bottom": ((ix0 + ix1) / 2, iy1), "left": (ix0, (iy0 + iy1) / 2), "right": (ix1, (iy0 + iy1) / 2)}
        tags = [w for w in self.sheets.nearby_tags(sid, list(region.bounds), 30) if MARK.match(w["text"].strip().upper())]
        used = set()
        for f, w in res["walls"].items():
            mx, my = mids[f]
            near = sorted(tags, key=lambda t: math.hypot((t["bbox"][0] + t["bbox"][2]) / 2 - mx, (t["bbox"][1] + t["bbox"][3]) / 2 - my))
            name = next((t["text"].strip().upper() for t in near if t["text"] not in used), f"wall {f}")
            used.add(name)
            out["walls"].append({"face": f, "name": name, "length_mm": round(w["length_pt"] * k, 1),
                                 "thickness_mm": round(w["thickness_pt"] * k, 1), "owns": w["owns"],
                                 "area_m2": w["geom"].area * (k / 1000) ** 2, "rings": rings_of_geom(w["geom"])})
        for p in res["pieces"]:
            out["pieces"].append({"face": p["face"], "length_mm": round(p["length_pt"] * k, 1),
                                  "thickness_mm": round(p["thickness_pt"] * k, 1),
                                  "area_m2": p["geom"].area * (k / 1000) ** 2, "rings": rings_of_geom(p["geom"])})
        return out

    def make_walls(self, d: dict) -> dict:
        """Make the walls of a split core: one element per wall, its tails and extensions as extra plan areas."""
        prop = self.split_core(int(d["sid"]), float(d["x"]), float(d["y"]), d.get("owners"))
        names = d.get("names") or {}
        level = d.get("level")
        common = {k: v for k, v in (d.get("fields") or {}).items() if v not in (None, "")}
        ids = []
        with self.job.change(f"split the core on {self.sheets.sheet(prop['sid'])['drawing_number']} into walls") as c:
            for w in prop["walls"]:
                name = names.get(w["face"]) or w["name"]
                fields = {"thickness_mm": {"value": int(round(w["thickness_mm"] / 5) * 5), "status": "Provisional",
                                           "source": f"wall fill measured {w['thickness_mm']:.0f} mm wide"},
                          **{k: {"value": v, "status": "Verified", "source": f"typed by {OPERATOR}"} for k, v in common.items()}}
                eid = c.insert("elements", name=name, type="wall", subtype=d.get("subtype") or "core wall", level=level,
                               zone=None, fields_json=json.dumps(fields), created_at=now(), updated_at=now())
                ids.append(eid)
                own = ", ".join(w["owns"]) or "no corners"
                for r in w["rings"]:
                    self._add_measurement(c, eid, {"kind": "area", "sheet_id": prop["sid"], "role": "plan", "how": "traced",
                                                   "points": [{"x": a, "y": b} for a, b in r["outer"]],
                                                   "holes": [[{"x": a, "y": b} for a, b in h] for h in r["holes"]]})
                for p in [p for p in prop["pieces"] if p["face"] == w["face"]]:
                    for r in p["rings"]:
                        self._add_measurement(c, eid, {"kind": "area", "sheet_id": prop["sid"], "role": "plan", "how": "traced",
                                                       "points": [{"x": a, "y": b} for a, b in r["outer"]], "holes": []})
                for g in d.get("groups") or []:
                    c.insert("element_groups", element_id=eid, group_id=int(g))
        return {"ok": True, "ids": ids, "closes": prop["closes"]}

    def update_points(self, mid: int, points: list, holes: list | None = None) -> dict:
        """Zahoor reshaped an outline: measure it again; the element must be confirmed again."""
        m = self.job.row("measurements", mid)
        el = self.job.row("elements", m["element_id"])
        sid = self._sid(m["file_sha256"], m["page_index"])
        row = self._measure(sid, m["kind"], points, holes if holes is not None else json.loads(m["holes_json"]), m["role"],
                            "reshaped", m["written_mm"])
        with self.job.change(f"{el['name']}: reshape the {m['kind']} on {m['sheet']}") as c:
            c.update("measurements", mid, points_json=row["points_json"], holes_json=row["holes_json"], length_m=row["length_m"],
                     area_m2=row["area_m2"], perimeter_m=row["perimeter_m"], how="reshaped")
            if el["confirmed_at"]:
                c.update("elements", el["id"], confirmed_at=None, confirmed_by=None)
        return {"ok": True}

    # ---------- groups (F3a) ----------
    def add_group(self, name: str, kind: str = "custom") -> dict:
        name = name.strip()
        if not name:
            raise ValueError("a group needs a name")
        if kind not in ("custom", "pour"):
            raise ValueError("a group is custom or a pour")
        n = len(self.job.rows("groups"))
        with self.job.change(f"new {'pour' if kind == 'pour' else 'group'} {name}") as c:
            gid = c.insert("groups", name=name, kind=kind, colour=COLOURS[n % len(COLOURS)])
        return {"ok": True, "id": gid}

    def set_group_kind(self, gid: int, kind: str) -> dict:
        g = self.job.row("groups", gid)
        if g["kind"] == "package":
            raise ValueError("Form, Reo and Pour are always there")
        if kind == "pour":
            self._check_pour_grades(gid, [])
        with self.job.change(f"{g['name']} is {'a pour' if kind == 'pour' else 'a plain group'}") as c:
            c.update("groups", gid, kind=kind)
        return {"ok": True}

    def _grade(self, eid: int):
        f = json.loads(self.job.row("elements", eid)["fields_json"]).get("grade") or {}
        return f.get("value") or None

    def _check_pour_grades(self, gid: int, adding: list[int]):
        """AT6.8: a pour is one concrete order, so one grade."""
        ids = {eg["element_id"] for eg in self.job.rows("element_groups", "deleted = 0 AND group_id = ?", (gid,))} | set(adding)
        grades = {self._grade(e) for e in ids if not self.job.row("elements", e)["deleted"]} - {None}
        if len(grades) > 1:
            raise ValueError(f"a pour has one grade; this would mix {', '.join(sorted(map(str, grades)))}")

    def split_pour(self, eid: int, mid: int, points: list[dict]) -> dict:
        """AT6.7: a pour break drawn across a slab: the slab becomes two pours whose areas add up to the whole."""
        return self.split_element(eid, mid, points, pours=True)

    def split_element(self, eid: int, mid: int, points: list[dict], pours: bool = False) -> dict:
        """Cut one element into parts along a line drawn across its plan area (for example a stair-core wall
        that is three wall types). Each part is its own element, so it can take its own type, sub-type and
        groups; the parts add up to the whole."""
        from shapely.geometry import LineString, Polygon
        from shapely.ops import split
        el = self.job.row("elements", eid)
        m = self.job.row("measurements", mid)
        if m["kind"] != "area" or m["element_id"] != eid:
            raise ValueError("draw the pour break across the element's plan area")
        poly = Polygon([(p["x"], p["y"]) for p in json.loads(m["points_json"])],
                       [[(p["x"], p["y"]) for p in h] for h in json.loads(m["holes_json"])])
        pts = [(p["x"], p["y"]) for p in points]
        if len(pts) < 2:
            raise ValueError("a pour break needs two points")
        # carry the ends past the outline so a break drawn to the edge cuts right through
        (ax, ay), (bx, by) = pts[0], pts[1]
        (cx, cy), (dx, dy) = pts[-2], pts[-1]
        big = max(poly.bounds[2] - poly.bounds[0], poly.bounds[3] - poly.bounds[1])
        n0, n1 = math.hypot(bx - ax, by - ay) or 1, math.hypot(dx - cx, dy - cy) or 1
        line = LineString([(ax - (bx - ax) / n0 * big, ay - (by - ay) / n0 * big), *pts,
                           (dx + (dx - cx) / n1 * big, dy + (dy - cy) / n1 * big)])
        others = self.job.rows("measurements", "deleted = 0 AND element_id = ? AND id != ?", (eid, mid))
        if others:
            raise ValueError(f"{el['name']} has {len(others)} other measurement(s); draw the pour break before adding them")
        parts = [g for g in split(poly, line).geoms if g.area > 1e-6]
        if len(parts) < 2:
            raise ValueError("the line must cross the outline from edge to edge")
        parts.sort(key=lambda g: (g.centroid.x, g.centroid.y))
        sid = self._sid(m["file_sha256"], m["page_index"])
        groups = [eg["group_id"] for eg in self.job.rows("element_groups", "deleted = 0 AND element_id = ?", (eid,))]
        n_groups = len(self.job.rows("groups"))
        ids = []
        with self.job.change(f"{'pour break across' if pours else 'split'} {el['name']} on {m['sheet']} into {len(parts)} parts") as c:
            for i, g in enumerate(parts, 1):
                name = f"{el['name']} {'pour' if pours else 'part'} {i}"
                nid = c.insert("elements", name=name, type=el["type"], subtype=el["subtype"], level=el["level"], zone=el["zone"],
                               fields_json=el["fields_json"], created_at=now(), updated_at=now())
                ids.append(nid)
                outer = [{"x": x, "y": y} for x, y in list(g.exterior.coords)[:-1]]
                holes = [[{"x": x, "y": y} for x, y in list(h.coords)[:-1]] for h in g.interiors]
                self._add_measurement(c, nid, {"kind": "area", "sheet_id": sid, "role": "plan",
                                               "how": "split at a pour break" if pours else "split from " + el["name"],
                                               "points": outer, "holes": holes})
                for gid in groups:
                    c.insert("element_groups", element_id=nid, group_id=gid)
                if pours:
                    pg = c.insert("groups", name=name, kind="pour", colour=COLOURS[(n_groups + i) % len(COLOURS)])
                    c.insert("element_groups", element_id=nid, group_id=pg)
            c.delete("elements", eid)
        return {"ok": True, "ids": ids, "areas_pt2": [g.area for g in parts], "whole_pt2": poly.area}

    def rename_group(self, gid: int, name: str) -> dict:
        g = self.job.row("groups", gid)
        with self.job.change(f"rename group {g['name']} to {name}") as c:
            c.update("groups", gid, name=name.strip())
        return {"ok": True}

    def delete_group(self, gid: int) -> dict:
        g = self.job.row("groups", gid)
        if g["kind"] == "package":
            raise ValueError("Form, Reo and Pour are always there")
        with self.job.change(f"delete group {g['name']}") as c:
            c.delete("groups", gid)
            for eg in self.job.rows("element_groups", "deleted = 0 AND group_id = ?", (gid,)):
                c.delete("element_groups", eg["id"])
        return {"ok": True}

    def group_elements(self, gid: int, eids: list[int], add: bool = True, move_from: int | None = None) -> dict:
        g = self.job.row("groups", gid)
        if add and g["kind"] == "pour":
            self._check_pour_grades(gid, list(eids))
        have = {eg["element_id"]: eg["id"] for eg in self.job.rows("element_groups", "deleted = 0 AND group_id = ?", (gid,))}
        names = [self.job.row("elements", e)["name"] for e in eids]
        verb = "move" if move_from else ("add" if add else "remove")
        src = f" from {self.job.row('groups', move_from)['name']}" if move_from else ""
        with self.job.change(f"{verb} {', '.join(names[:6])}{'...' if len(names) > 6 else ''}{src} {'to' if add else 'from'} {g['name']}") as c:
            for e in eids:
                if add and e not in have:
                    c.insert("element_groups", element_id=e, group_id=gid)
                elif not add and e in have:
                    c.delete("element_groups", have[e])
                if move_from:
                    for eg in self.job.rows("element_groups", "deleted = 0 AND group_id = ? AND element_id = ?", (move_from, e)):
                        c.delete("element_groups", eg["id"])
        return {"ok": True}

    # ---------- sub-types ----------
    def add_subtype(self, type_: str, name: str) -> dict:
        self.library.add_subtype(type_, name)
        return {"ok": True}

    def add_subtype_field(self, type_: str, subtype: str, label: str, unit: str) -> dict:
        return {"ok": True, "field": self.library.add_subtype_field(type_, subtype, label, unit)}

    # ---------- the computed view ----------
    def _live_measurements(self, eid: int) -> list[dict]:
        out = []
        sheets_now = {}
        for m in self.job.rows("measurements", "deleted = 0 AND element_id = ?", (eid,)):
            m = dict(m)
            m["points"] = json.loads(m["points_json"])
            m["holes"] = json.loads(m["holes_json"])
            m["sheet_id"] = self._sid(m["file_sha256"], m["page_index"]) if m["file_sha256"] else None
            m["issues"] = []
            status = m["scale_status"] or "Unresolved"
            if m["kind"] == "typed":
                p = m["points"]
                m["dims"] = f"{p['w_m']:.3f} x {p['h_m']:.3f} m" if p.get("h_m") else f"{p['w_m']:.3f} m"
                m["label"] = p.get("label") or ""
                status = "Verified"
            else:
                m["label"] = ""
                m["dims"] = ""
                if m["sheet_id"] is None:
                    status = "Unresolved"
                    m["issues"].append(f"the drawing it was measured on ({m['sheet']} rev {m['revision']}) is not loaded")
                else:
                    if m["sheet_id"] not in sheets_now:
                        sheets_now[m["sheet_id"]] = self.sheets.scale(m["sheet_id"])
                    k, st, note, _ = sheets_now[m["sheet_id"]]
                    status = st if m["kind"] != "count" else "Verified"
                    if st != "Verified" and m["kind"] != "count":
                        m["issues"].append(f"the scale of {m['sheet']} is {st}: {note}")
                    newer = self._newer_revision(m)
                    if newer:
                        status = weakest(status, "Provisional")
                        m["issues"].append(f"revision changed: measured on {m['sheet']} rev {m['revision']}, now rev {newer}")
                if m["written_mm"] and m["length_m"] is not None:
                    got = m["length_m"] * 1000
                    tol = max(TOL_PCT * m["written_mm"], TOL_MM)
                    m["check"] = {"written": m["written_mm"], "measured": round(got, 1), "ok": abs(got - m["written_mm"]) <= tol,
                                  "tol": round(tol, 1)}
                    answered = any(a["question"].startswith(f"{self.job.row('elements', eid)['name']}: measured")
                                   and f"on {m['sheet']}" in a["question"] for a in self.job.rows("answers", "deleted = 0 AND element_id = ?", (eid,)))
                    if not m["check"]["ok"] and not answered:
                        status = weakest(status, "Provisional")
                        m["issues"].append(f"conflict: measured {got:,.0f} mm but the drawing says {m['written_mm']:,.0f} mm "
                                           f"(tolerance {tol:,.0f} mm)")
                        m["conflict"] = True
            if m["kind"] == "area" and m["holes"] and m["mm_per_pt"]:
                from ..takeoff_measure import area as _area
                k2 = (m["mm_per_pt"] / 1000) ** 2
                m["outline_m2"] = _area(m["points"]) * k2
                m["cutouts_m2"] = [_area(h) * k2 for h in m["holes"]]
            m["status"] = status
            out.append(m)
        # AT5.4: a traced outline is Verified only when a key length on that sheet agrees with a written figure
        for m in out:
            if m["how"] in ("traced", "reshaped") and m["kind"] != "typed":
                ok = any((x.get("check") or {}).get("ok") and x["sheet"] == m["sheet"] for x in out)
                if not ok:
                    m["status"] = weakest(m["status"], "Provisional")
                    m["issues"].append(f"{m['how']} outline: draw a line on one of its edges with the written "
                                       f"figure from the drawing; when they agree it becomes Verified")
        return out

    def _newer_revision(self, m) -> str | None:
        con = self.sheets.con()
        rows = con.execute("""SELECT s.revision, d.sha256 FROM sheets s JOIN documents d ON d.id = s.document_id
                              WHERE s.drawing_number = ?""", (m["sheet"],)).fetchall()
        from .. import store
        for r in rows:
            if r["sha256"] in self.shas() and r["sha256"] != m["file_sha256"]:
                c = store.compare_revisions(r["revision"], m["revision"])
                if c and c > 0:
                    return r["revision"]
        return None

    def element_info(self, el: dict, rules: dict | None = None) -> dict:
        el = dict(el)
        el["fields"] = json.loads(el["fields_json"])
        ms = self._live_measurements(el["id"])
        groups = [eg["group_id"] for eg in self.job.rows("element_groups", "deleted = 0 AND element_id = ?", (el["id"],))]
        rules = self.rules_for(el, sorted({m["sheet"] for m in ms if m.get("sheet")}), groups)
        hl = self._height_from_levels(el, rules)
        height_issue = None
        if hl and "issue" in hl:
            height_issue = hl["issue"]
        elif hl:
            el["fields"]["height_m"] = {"value": hl["value"], "status": "Verified" if hl["status"] == "Verified" else "Provisional",
                                        "source": hl["source"], "from_levels": True}
        abut = getattr(self, "_abut", None)
        if abut is None:
            abut = self._wall_junctions()
        for m in ms:
            m["junction_m"] = abut.get(m["id"], 0.0)
        calc = element_quantities(el, ms, rules)
        grid = self._element_grid(ms)
        hint = None
        need, prov = [], []
        for f in self.library.fields_for(el["type"], el["subtype"]):
            v = el["fields"].get(f["key"])
            if f["key"] == "height_m" and height_issue and (not v or v.get("value") in (None, "")):
                need.append(height_issue)
                continue
            if f["required"] and (not v or v.get("value") in (None, "")):
                if el["type"] == "column" and f["key"] in ("width_mm", "depth_mm") and el["fields"].get("diameter_mm"):
                    continue
                if el["type"] == "column" and f["key"] in ("width_mm", "depth_mm") and any(m["role"] == "plan" for m in ms):
                    continue
                if el["type"] == "wall" and f["key"] == "thickness_mm" and any(m["role"] == "plan" for m in ms):
                    continue
                need.append(f"enter its {f['label'].lower()}")
            elif v and v.get("status") != "Verified":
                if v.get("from_levels"):
                    prov.append(f"confirm the level table and the height rule (Rules > Levels): {v.get('source', '')}")
                else:
                    prov.append(f"accept its {f['label'].lower()} {v['value']} ({v.get('source', '')})")
        if not ms and el["type"] not in ("pile", "column", "opening"):
            mm = re.match(r"^([A-Z]{1,4}\d{1,3}[A-Z]?)\b", (el["name"] or "").upper())
            seen = self._mark_places(mm.group(1)) if mm else []
            seen = [t for t in seen if not el["level"] or (el["level"] or "").upper() in (t["title"] or "").upper()] or seen
            if seen:
                t = hint = seen[0]
                need.append(f"measure it on a drawing: {mm.group(1)} is written at {t['grid'] or 'a spot'} on {t['sheet']}"
                            " (press Show me, then click its outline)")
            else:
                need.append("measure it on a drawing")
        blocking = list(dict.fromkeys(need + [i for i in calc.issues
                                              if not any(i.split(" and ")[0] in n or n in i for n in need)]))
        m_issues = [i for m in ms for i in m["issues"]]
        status = "Unresolved" if blocking else weakest(*[m["status"] for m in ms], *[l["status"] for l in calc.lines],
                                                       "Provisional" if prov else "Verified")
        confirmed = bool(el["confirmed_at"])
        if status == "Verified" and not confirmed:
            status = "Provisional"
        todo = blocking + prov + list(dict.fromkeys(m_issues)) + ([] if confirmed or blocking else [f"confirm {el['name']}"])
        totals = {p: {u: round(calc.total(p, u), 6) for u in ("m3", "m2", "kg") if any(l["package"] == p and l["unit"] == u for l in calc.lines)}
                  for p in ("Pour", "Form", "Reo")}
        sums = {}
        for p, unit in (("Pour", "m3"), ("Form", "m2"), ("Reo", "kg")):
            parts = [l for l in calc.lines if l["package"] == p and l["unit"] == unit and l["qty"] != 0]
            if parts:
                expr = " ".join(("- " if l["qty"] < 0 else ("+ " if i else "")) + f"{abs(l['qty']):.4f}" for i, l in enumerate(parts))
                sums[p] = f"{expr} = {sum(l['qty'] for l in parts):.4f} {unit}" if len(parts) > 1 else f"{parts[0]['qty']:.4f} {unit}"
        return {**{k: el[k] for k in ("id", "name", "type", "subtype", "level", "zone", "confirmed_by", "confirmed_at", "created_at", "updated_at")},
                "fields": el["fields"], "measurements": [{k: v for k, v in m.items() if not k.endswith("_json")} for m in ms],
                "lines": calc.lines, "totals": totals, "sums": sums, "status": status, "todo": todo,
                "blocking": blocking, "groups": groups, "confirmed": confirmed,
                "rules_used": {k: {"value": rules[k][0] if k in rules else None, "status": rules[k][1] if k in rules else "Unresolved",
                                   "source": rules.src(k)} for k in sorted(rules.used)},
                "bars": calc.bars, "grid": grid, "hint": hint}

    def _element_grid(self, ms) -> dict:
        """Grid address of an element: from its plan outline (or its first measurement with a grid)."""
        from shapely.geometry import LineString, MultiPoint, Polygon
        order = sorted(ms, key=lambda m: (m["role"] != "plan", m["id"]))
        for m in order:
            sid = self._sid(m["file_sha256"], m["page_index"])
            if sid is None or not (self.grids.cached(sid) or {}).get("grids"):
                continue
            pts = [(p["x"], p["y"]) for p in json.loads(m["points_json"])]
            try:
                geom = Polygon(pts) if m["kind"] == "area" and len(pts) >= 3 else \
                    LineString(pts) if len(pts) >= 2 and m["kind"] != "count" else MultiPoint(pts)
            except Exception:
                continue
            a = self.grid_of(sid, geom)
            if a["text"]:
                return {**a, "sheet": m.get("sheet"), "sid": sid}
        return {"text": "", "parts": {}, "detail": {}}

    def element_where(self, eid: int) -> dict:
        """Where an element is: grid address, the plans its mark is written on, and the sections,
        elevations and details that show the same grid lines."""
        el = next(e for e in self.job.rows("elements") if e["id"] == eid)
        ms = self._live_measurements(eid)
        g = self._element_grid(ms)
        mm = re.match(r"^([A-Z]{1,4}\d{1,3}[A-Z]?)\b", (el["name"] or "").upper())
        mark = mm.group(1) if mm else None
        tagged = self.locate_mark(mark) if mark else []
        return {"grid": g, "tagged": tagged,
                "related": self.related_sheets(g.get("parts", {}), exclude=g.get("sheet"), mark=mark)}

    def elements(self) -> list[dict]:
        self._abut = self._wall_junctions()
        rows = self._rule_rows()
        self._rule_rows = lambda: rows                  # one read of the rules for the whole list
        try:
            return [self.element_info(e) for e in self.job.rows("elements")]
        finally:
            self._abut = None
            del self._rule_rows

    def _wall_junctions(self) -> dict:
        """For each wall plan outline: how much of its perimeter (m) is a junction with another wall on the
        same sheet. Junctions are not formed, so they come off the wall's formwork."""
        from shapely.geometry import Polygon
        from shapely.ops import unary_union
        walls = {e["id"] for e in self.job.rows("elements") if e["type"] == "wall"}
        ms = [m for m in self.job.rows("measurements") if m["element_id"] in walls and m["kind"] == "area"
              and m["role"] == "plan" and m["mm_per_pt"]]
        polys = {}
        for m in ms:
            pts = [(p["x"], p["y"]) for p in json.loads(m["points_json"])]
            holes = [[(p["x"], p["y"]) for p in h] for h in json.loads(m["holes_json"])]
            try:
                polys[m["id"]] = (m, Polygon(pts, holes).buffer(0))
            except Exception:
                continue
        out = {}
        for mid, (m, g) in polys.items():
            others = [h for oid, (om, h) in polys.items() if oid != mid and om["element_id"] != m["element_id"]
                      and om["file_sha256"] == m["file_sha256"] and om["page_index"] == m["page_index"]]
            if not others:
                continue
            shared = g.boundary.intersection(unary_union(others).buffer(0.05)).length
            if shared > 0.01:
                out[mid] = shared * m["mm_per_pt"] / 1000
        return out

    def state(self) -> dict:
        els = self.elements()
        groups = self.job.rows("groups")
        for g in groups:
            ids = {eg["element_id"] for eg in self.job.rows("element_groups", "deleted = 0 AND group_id = ?", (g["id"],))}
            g["elements"] = sorted(ids)
            g["totals"] = _totals([e for e in els if e["id"] in ids], g["name"] if g["kind"] == "package" else None)
            if g["kind"] == "pour":
                grades = sorted({str((e["fields"].get("grade") or {}).get("value")) for e in els
                                 if e["id"] in ids and (e["fields"].get("grade") or {}).get("value")})
                levels = sorted({e["level"] or "" for e in els if e["id"] in ids})
                g["grade"] = grades[0] if len(grades) == 1 else None
                g["levels"] = levels
                g["problem"] = (f"two grades in one pour: {', '.join(grades)}" if len(grades) > 1 else
                                "no grade yet" if not grades and ids else None)
        return {"loading": self.loading, "notes": self.notes, "types": self.library.types(), "groups": groups,
                "elements": els, "totals": _totals(els), "undo": self.job.can(),
                "rules": self.rule_list(), "rules_loading": getattr(self, "rules_loading", "") or self.words_loading or self.grids_loading,
                "questions": sum(1 for e in els if e["status"] != "Verified"),
                "metrics": self.metrics()}

    def metrics(self) -> dict:
        """Time per element and how often QTM's suggestions were kept unchanged (learning, AT-L4)."""
        h = [x for x in self.job.history(10000) if not x["undone"]]
        new = [x for x in h if x["action"].startswith("new ")]
        secs = [x["seconds"] for x in h if x["seconds"] is not None and x["seconds"] < 600]
        return {"actions": len(h), "elements": len(new),
                "minutes_working": round(sum(secs) / 60, 1),
                "seconds_per_element": round(sum(secs) / len(new), 0) if new else None}


def _totals(els: list[dict], package: str | None = None) -> dict:
    out = {}
    for p, unit in (("Pour", "m3"), ("Form", "m2"), ("Reo", "kg")):
        if package and p != package:
            continue
        row = {}
        for st in ("Verified", "Provisional", "Unresolved"):
            row[st] = round(sum(e["totals"].get(p, {}).get(unit, 0) for e in els if e["status"] == st), 4)
        row["all"] = round(sum(row.values()), 4)
        out[p] = {"unit": unit, **row}
    return out


def rings_of_geom(g):
    from .sheets import rings_of
    return rings_of(g)


def _inside(rings, x, y) -> bool:
    from shapely.geometry import Point, Polygon
    pt = Point(x, y)
    return any(Polygon(r["outer"], r["holes"]).contains(pt) for r in rings)
