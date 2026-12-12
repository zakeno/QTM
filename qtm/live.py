"""The live app: watch QTM read the drawings step by step, and correct it as it goes.

Runs on the operator's own computer (python standard library web server, nothing leaves the
machine). The browser page polls /api/state. A run goes through these steps:

  register  -> ingest the PDFs (drawing register, title blocks, scale checks)
  cores     -> the slab plans and the lift core on each       (operator may pick another core)
  faces     -> which wall is CW1..CW4, from the tags           (operator may rename a face)
  values    -> written sizes and levels from the lift details  (operator answers -> answers file)
  pieces    -> tails and extensions past the core              (operator answers lengths)
  openings  -> doors on the elevations                         (operator removes / adds doors)
  quantities-> concrete and formwork per wall and lift

With "stop after each step" on, the run waits at each step until the operator continues, and
the correction given with "continue" is used by the rest of the run. Corrections of values are
stored as answers (trial.record_answer), so they carry the sheet revision and fingerprint and
go stale when the drawing changes, as everywhere else in QTM.
"""
from __future__ import annotations

import json
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf

from . import store
from .pdf_source import open_verified

ZOOM_PLAN = 2.5      # whole sheets are shown: zoom out to the full sheet, in to the detail
ZOOM_ELEV = 2.5
ZOOM_TEXT = 3.0
STEPS = ["register", "cores", "faces", "values", "pieces", "openings", "quantities"]
STEP_TITLES = {"register": "Read the drawing register", "cores": "Find the lift core on the slab plans",
               "faces": "Name the walls", "values": "Read the written sizes and levels",
               "pieces": "Find tails and extensions", "openings": "Find the doors on the elevations",
               "quantities": "Work out the quantities"}


class Images:
    """Rendered crops, served by id; kept in memory for the session."""

    def __init__(self):
        self._data: dict[str, bytes] = {}
        self._n = 0
        self._lock = threading.Lock()

    def add(self, jpeg: bytes) -> str:
        with self._lock:
            self._n += 1
            key = f"i{self._n}"
            self._data[key] = jpeg
            return key

    def get(self, key: str) -> bytes | None:
        return self._data.get(key)


def render(page: pymupdf.Page, rect_pt, zoom: float) -> tuple[bytes, int, int]:
    """A crop of a sheet. rect_pt is in sheet coordinates (rotation applied, as QTM measures)."""
    # get_pixmap already shows the page turned by its /Rotate, and its clip is in those
    # same turned coordinates, which are the coordinates QTM measures in. (Turning it again
    # put the overlays in the wrong place on rotated sheets, such as the Casula S6 plans.)
    pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=pymupdf.Rect(rect_pt), alpha=False)
    return pix.tobytes("jpeg", jpg_quality=75), pix.width, pix.height


def _px(points, x0, y0, z):
    return [[round((x - x0) * z, 1), round((y - y0) * z, 1)] for x, y in points]


@dataclass
class Session:
    db_path: Path
    work_dir: Path
    alphabet_path: Path
    pdfs: list[dict] = field(default_factory=list)       # {"path", "role"}
    pause: bool = True
    state: str = "idle"                                  # idle / running / waiting / done / error
    step: str | None = None
    events: list[dict] = field(default_factory=list)     # one per finished step, with what to show
    error: str | None = None
    images: Images = field(default_factory=Images)

    def __post_init__(self):
        self._go = threading.Event()
        self._fix: dict | None = None
        self._lock = threading.Lock()
        self._docs: dict = {}
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.spec_path = self.work_dir / "lift_core.generated.json"
        self.pending: list[dict] = []
        self._sheet_imgs: dict = {}
        self._img_sheet: dict[str, tuple[str, float]] = {}   # image id -> (sheet, zoom)
        self._snappers: dict = {}
        self._trial_cal: dict[str, tuple[str, str]] = {}      # sheet -> (status, checks) from the last run
        self._pdf_lock = threading.RLock()                   # PyMuPDF is not shared across threads
        self.last_totals: dict | None = None

    # ---------- state for the page ----------
    def snapshot(self) -> dict:
        with self._lock:
            return {"state": self.state, "step": self.step, "pause": self.pause, "error": self.error,
                    "steps": [{"id": s, "title": STEP_TITLES[s]} for s in STEPS],
                    "events": self.events, "pdfs": self.pdfs, "fixes": self.saved_fixes(),
                    "notes": self.notes(), "measurements": self.measurements()}

    def _event(self, step: str, **data):
        with self._lock:
            self.events = [e for e in self.events if e["step"] != step] + [{"step": step, "title": STEP_TITLES[step],
                                                                            "at": time.strftime("%H:%M:%S"), **data}]

    # ---------- the run ----------
    def start(self, pause: bool):
        if self.state in ("running", "waiting"):
            return
        self.pause, self.events, self.error, self.state, self.pending = pause, [], None, "running", []
        threading.Thread(target=self._run, daemon=True).start()

    def proceed(self, fix: dict | None):
        self._fix = fix or None
        self._go.set()

    # Corrections are kept per step in work/fixes.json, so a later run (or a re-run after
    # correcting a step that has already passed) uses them without asking again.
    @property
    def _fixes_path(self) -> Path:
        return self.work_dir / "fixes.json"

    def saved_fixes(self) -> dict:
        try:
            return json.loads(self._fixes_path.read_text())
        except (OSError, ValueError):
            return {}

    def save_fix(self, step: str, fix: dict | None) -> dict:
        fixes = self.saved_fixes()
        if fix:
            fixes[step] = fix
        else:
            fixes.pop(step, None)
        self._fixes_path.write_text(json.dumps(fixes, indent=1))
        return fixes

    def _checkpoint(self, step: str, payload) -> dict | None:
        self.step = step
        self._event(step, **self._show(step, payload))
        fix = self.saved_fixes().get(step)
        if self.pause:
            self.state = "waiting"
            self._go.clear()
            self._go.wait()
            self.state = "running"
            given, self._fix = self._fix, None
            if given is not None:                    # what the operator sent with "continue"
                fix = given or None
                self.save_fix(step, fix)
        fix = json.loads(json.dumps(fix)) if fix else None
        if fix and fix.get("answers"):              # value corrections: recorded once the trial file exists
            self.pending += fix.pop("answers")
        if fix:
            with self._lock:
                for e in self.events:
                    if e["step"] == step:
                        e["applied"] = True
        return fix

    # ---------- the operator's notes ----------
    @property
    def _notes_path(self) -> Path:
        return self.work_dir / "operator_notes.json"

    def notes(self) -> list[dict]:
        try:
            return json.loads(self._notes_path.read_text())
        except (OSError, ValueError):
            return []

    def add_note(self, note: dict) -> dict:
        """What the operator says is wrong, in their words, kept with the step, sheet and spot.
        QTM does not act on the text by itself: it is listed as an open item until resolved."""
        notes = self.notes()
        notes.append({**{k: note.get(k) for k in ("step", "sheet", "x", "y", "text")},
                      "at": time.strftime("%Y-%m-%d %H:%M"), "open": True})
        self._notes_path.write_text(json.dumps(notes, indent=1))
        return {"ok": True, "notes": notes}

    def close_note(self, i: int) -> dict:
        notes = self.notes()
        notes[i]["open"] = False
        self._notes_path.write_text(json.dumps(notes, indent=1))
        return {"ok": True, "notes": notes}

    def _run(self):
        from .autotrial import generate, write
        from .shx import Alphabet
        try:
            self.step = "register"
            con = store.connect(self.db_path)
            self._register(con)
            self._checkpoint("register", None)
            if not self.alphabet_path.exists():       # first drawing set from this consultant
                from .discover import learn_alphabet, slab_plans
                learn_alphabet(con, [p.sheet for p in slab_plans(con)], self.alphabet_path)
            gen = generate(con, Alphabet.load(self.alphabet_path), checkpoint=self._checkpoint)
            write(gen, self.spec_path)
            for a in self.pending:
                if a["name"] in gen.spec["values"]:
                    from .trial import record_answer
                    record_answer(self.spec_path, con, a["name"], float(a["value"]), a.get("note") or "corrected during the live run")
            self.pending = []
            self.questions_left = gen.questions
            self.step = "quantities"
            self._event("quantities", **self.quantities(con))
            self.state = "done"
        except Exception as e:                      # shown to the operator, never swallowed
            self.error = f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=4)}"
            self.state = "error"

    def _register(self, con):
        from .ingest import ingest
        # ingest skips a file it already has (same fingerprint)
        for p in self.pdfs:
            ingest(con, p["path"], p["role"])

    # ---------- what each step shows ----------
    def _page(self, con, sheet):
        row = store.find_sheet(con, sheet)
        if row["document_id"] not in self._docs:
            d = store.document_of(con, row)
            self._docs[row["document_id"]] = open_verified(d["path"], d["sha256"])
        return row, self._docs[row["document_id"]][row["page_index"]]

    def _sheet_image(self, con, sheet: str, zoom: float):
        """The whole sheet, rendered once per session and reused by every step."""
        row, page = self._page(con, sheet)
        key = (sheet, row["document_id"], zoom)
        if key not in self._sheet_imgs:
            with self._pdf_lock:
                jpeg, w, h = render(page, (0, 0, row["width_pt"], row["height_pt"]), zoom)
            self._sheet_imgs[key] = (self.images.add(jpeg), w, h)
            self._img_sheet[self._sheet_imgs[key][0]] = (sheet, zoom)
        return row, page, (0.0, 0.0), self._sheet_imgs[key]

    def _plan_view(self, con, fc, faces=None, extras=True, others=(), pieces=None) -> dict:
        row, page, rect, (img, w, h) = self._sheet_image(con, fc.sheet, ZOOM_PLAN)
        bx0, by0, bx1, by1 = fc.bounds_pt
        m = fc.measure
        ix0, iy0, ix1, iy1 = m.inner
        ox0, oy0, ox1, oy1 = m.outer
        # wall names sit just outside each wall, so the drawing's own tags stay readable
        mid = {"top": ((ix0 + ix1) / 2, oy0 - 11), "bottom": ((ix0 + ix1) / 2, oy1 + 11),
               "left": (ox0 - 21, (iy0 + iy1) / 2), "right": (ox1 + 21, (iy0 + iy1) / 2)}
        z = ZOOM_PLAN
        view = {"img": img, "w": w, "h": h, "zoom": z, "sheet": fc.sheet, "rev": row["revision"],
                "shaft_mm": [round(v) for v in fc.inner_mm],
                "focus": [(bx0 - 60) * z, (by0 - 60) * z, (bx1 - bx0 + 120) * z, (by1 - by0 + 120) * z],
                "others": [{"id": cid, "outline": [_px(r, 0, 0, z) for r in (o.outline_pt or [])]} for cid, o in others],
                "title": row["title"], "lift": fc.lift or "PIT", "mm_per_px": fc.mm_per_pt / ZOOM_PLAN,
                "outline": [_px(r, rect[0], rect[1], ZOOM_PLAN) for r in (fc.outline_pt or [])],
                "inner_mm": [round(v) for v in fc.inner_mm], "labels": []}
        if faces:
            view["labels"] = [{"face": f, "mark": faces.get(f, "?"), "x": (p[0] - rect[0]) * ZOOM_PLAN,
                               "y": (p[1] - rect[1]) * ZOOM_PLAN} for f, p in mid.items()]
        if extras:
            view["extras"] = [{"x": (e.bbox[0] - rect[0]) * ZOOM_PLAN, "y": (e.bbox[1] - rect[1]) * ZOOM_PLAN,
                               "w": (e.bbox[2] - e.bbox[0]) * ZOOM_PLAN, "h": (e.bbox[3] - e.bbox[1]) * ZOOM_PLAN,
                               "mm": round(e.length_pt * fc.mm_per_pt), "face": e.face,
                               **self._piece_of(e.face, fc.lift or "PIT", pieces)} for e in m.extras]
        return view

    def _piece_of(self, face, lift, pieces) -> dict:
        """Which tail or extension value a piece drawn past the core belongs to."""
        if not pieces:
            return {}
        names = dict(next((e.get("faces", {}) for e in self.events if e["step"] == "faces"), {}))
        names.update((self.saved_fixes().get("faces") or {}).get("faces") or {})
        mark = names.get(face)
        p = next((p for p in pieces["pieces"] if p.get("part") and p["mark"] == mark and lift in p.get("lifts", [])), None)
        if not p:
            return {"mark": mark}
        v = pieces["values"].get(p["length"]) or {}
        return {"mark": mark, "part": p["part"], "name": p["length"], "lifts": p["lifts"],
                "kind": v.get("kind"), "text": v.get("text"), "value": v.get("value"), "source": v.get("note", "")}

    def _text_view(self, con, name, v) -> dict | None:
        if v.get("kind") != "text" or not v.get("text"):
            return None
        row, page = self._page(con, v["sheet"])
        hits = page.search_for(v["text"])
        if not hits:
            return None
        r = hits[0] * page.rotation_matrix
        cx, cy = (r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2
        rect = (cx - 110, cy - 60, cx + 110, cy + 60)
        jpeg, w, h = render(page, rect, ZOOM_TEXT)
        return {"img": self.images.add(jpeg), "w": w, "h": h, "sheet": v["sheet"], "rev": row["revision"],
                "hits": len(hits), "box": [(r.x0 - rect[0]) * ZOOM_TEXT, (r.y0 - rect[1]) * ZOOM_TEXT,
                                           r.width * ZOOM_TEXT, r.height * ZOOM_TEXT]}

    def _show(self, step, payload) -> dict:
        out = self._show_step(step, payload)
        if isinstance(payload, dict) and payload.get("core") is not None:
            for v in out.get("views", []):
                v["core"] = payload["core"].id
        return out

    def _show_step(self, step, payload) -> dict:
        con = store.connect(self.db_path)
        if step == "register":
            rows = con.execute("SELECT s.drawing_number, s.title, s.revision, d.role FROM sheets s "
                               "JOIN documents d ON d.id = s.document_id ORDER BY d.role DESC, s.drawing_number").fetchall()
            errs = con.execute("SELECT severity, code, drawing_number AS sheet, message FROM exceptions "
                               "WHERE severity = 'error' AND state = 'open'").fetchall()
            return {"summary": f"{len(rows)} sheets in the register",
                    "sheets": [dict(r) for r in rows], "errors": [dict(e) for e in errs]}
        if step == "cores":
            core = payload["core"]
            return {"summary": f"{len(payload['plans'])} slab plans; lift core {core.id} on {len(core.levels)} of them",
                    "cores": [{"id": c.id, "plans": [l.sheet for l in c.levels],
                               "shaft_mm": [round(v) for v in c.shaft_mm]} for c in payload["cores"]],
                    "chosen": core.id, "views": [self._plan_view(con, fc, extras=False, others=[
                        (c.id, l) for c in payload["cores"] if c is not core for l in c.levels if l.sheet == fc.sheet])
                        for fc in core.levels]}
        if step == "faces":
            faces, core = payload["faces"], payload["core"]
            disagree = {f: v for f, v in payload["votes"].items() if len(v) > 1}
            return {"summary": ", ".join(f"{f} {m}" for f, m in faces.items()), "faces": faces,
                    "disagree": disagree, "views": [self._plan_view(con, fc, faces, extras=False) for fc in core.levels]}
        if step == "values":
            vals = payload["values"]
            return {"summary": f"{sum(1 for v in vals.values() if v['kind'] == 'text')} written values read",
                    "values": [{"name": k, "value": v["value"], "unit": v["unit"], "kind": v["kind"],
                                "text": v.get("text"), "sheet": v["sheet"], "note": v.get("note", ""),
                                "view": self._text_view(con, k, v)} for k, v in vals.items()]}
        if step == "pieces":
            extra = [p for p in payload["pieces"] if p.get("part")]
            faces = {}
            return {"summary": ", ".join(f"{p['mark']} {p['part']} ({', '.join(p['lifts'])})" for p in extra) or "none",
                    "pieces": extra,
                    "values": {p["length"]: payload["values"].get(p["length"]) for p in extra},
                    "views": [self._plan_view(con, fc, faces or None, pieces=payload) for fc in payload["core"].levels
                              if fc.measure.extras]}
        if step == "openings":
            spec, found = payload["spec"], payload["found"]
            mo = spec.get("measure_openings")
            if not mo:
                return {"summary": "no elevation sheet found", "openings": []}
            row, page = self._page(con, mo["sheet"])
            ys = [o.bbox[1] for o in found if o.bbox] + [o.bbox[3] for o in found if o.bbox]
            x0 = min(a for a, _ in mo["walls"].values()) - 10
            x1 = max(b for _, b in mo["walls"].values()) + 10
            y0 = (min(ys) if ys else 0) - 120
            y1 = (max(ys) if ys else row["height_pt"]) + 60
            fx0, fy0, fx1, fy1 = x0, y0, x1, y1
            boxes = [o.bbox for o in found if o.bbox]
            if boxes:        # open on the doors QTM found, with their walls' level lines either side
                fx0, fx1 = min(b[0] for b in boxes) - 60, max(b[2] for b in boxes) + 60
            row, page, (x0, y0), (img, w, h) = self._sheet_image(con, mo["sheet"], ZOOM_ELEV)
            from .scale import parse_scale
            k = (parse_scale(row["scale_text"]).ratio or 100) * 25.4 / 72
            return {"summary": f"{len(found)} doors on {mo['sheet']}", "openings": spec["openings"],
                    "lifts": [l["name"] for l in spec["lifts"]],
                    "view": {"img": img, "w": w, "h": h, "zoom": ZOOM_ELEV, "sheet": mo["sheet"], "rev": row["revision"],
                             "focus": [fx0 * ZOOM_ELEV, fy0 * ZOOM_ELEV, (fx1 - fx0) * ZOOM_ELEV, (fy1 - fy0) * ZOOM_ELEV],
                             "title": row["title"], "mm_per_px": k / ZOOM_ELEV,
                             "walls": [{"mark": m, "x": (a - x0) * ZOOM_ELEV, "w": (b - a) * ZOOM_ELEV}
                                       for m, (a, b) in mo["walls"].items()],
                             "doors": [{"wall": o.wall, "lift": o.lift, "mm": f"{o.width_mm:.0f} x {o.height_mm:.0f}",
                                        "width_mm": round(o.width_mm), "height_mm": round(o.height_mm),
                                        "x": (o.bbox[0] - x0) * ZOOM_ELEV, "y": (o.bbox[1] - y0) * ZOOM_ELEV,
                                        "w": (o.bbox[2] - o.bbox[0]) * ZOOM_ELEV, "h": (o.bbox[3] - o.bbox[1]) * ZOOM_ELEV}
                                       for o in found if o.bbox]}}
        return {}

    # ---------- quantities and answers ----------
    def quantities(self, con=None) -> dict:
        from .trial import questions, run
        con = con or store.connect(self.db_path)
        results, excs = run(self.spec_path, con)
        out = {"conventions": {}}
        for r in results:
            for lm in r.measures:
                self._trial_cal[lm.sheet] = (lm.calibration.value, lm.calibration_checks)
            out["conventions"][r.convention] = {
                "rows": [{"wall": l.wall, "lift": l.lift, "height": l.height_m, "gross": l.gross_m3,
                          "openings": l.openings_m3, "net": l.net_m3, "status": l.status.value,
                          "grade": l.grade, "grade_status": l.grade_status.value, "issues": l.issues,
                          "sources": l.inputs} for l in r.lifts],
                "totals": r.totals,
                "formwork": [{"wall": f.wall, "lift": f.lift, "net": f.net_m2, "status": f.status.value}
                             for f in r.formwork],
                "formwork_totals": r.formwork_totals}
        out["questions"] = [{"name": q.name, "value": q.value, "unit": q.unit, "status": q.status.value,
                             "why": q.source, "see": [f"{h.drawing_number} {h.title}" for h in q.hints[:3]]}
                            for q in questions(self.spec_path, con)]
        out["exceptions"] = [{"sev": e.severity.value, "code": e.code, "sheet": e.sheet or "", "msg": e.message}
                             for e in excs]
        out["summary"] = " · ".join(f"{s} {v:.3f} m³" for s, v in out["conventions"].get("to_soffit", {})
                                    .get("totals", {}).items())
        # what changed since the last time the quantities were worked out (after a correction)
        now = {c: dict(v["totals"]) for c, v in out["conventions"].items()}
        out["before"] = self.last_totals
        self.last_totals = now
        return out

    def _supersede_step_answers(self, name: str):
        """A newer answer wins: drop the same value from corrections saved with a step,
        or a re-run would put the older one back."""
        fixes = self.saved_fixes()
        changed = False
        for step, fix in list(fixes.items()):
            ans = [a for a in fix.get("answers", []) if a["name"] != name]
            if len(ans) != len(fix.get("answers", [])):
                changed = True
                if ans:
                    fix["answers"] = ans
                else:
                    fix.pop("answers")
                if not fix:
                    fixes.pop(step)
        if changed:
            self._fixes_path.write_text(json.dumps(fixes, indent=1))

    def answer(self, name: str, value: float, note: str) -> dict:
        from .trial import record_answer
        con = store.connect(self.db_path)
        record_answer(self.spec_path, con, name, value, note or "answered in the live app")
        self._supersede_step_answers(name)
        if self.state == "done":
            self._event("quantities", **self.quantities(con))
        return {"ok": True}

    def set_openings(self, openings: list[dict]) -> dict:
        """After the run: the operator's door list replaces the program's in the trial file."""
        spec = json.loads(self.spec_path.read_text())
        spec["openings"] = openings
        self.spec_path.write_text(json.dumps(spec, indent=1))
        self._event("quantities", **self.quantities())
        return {"ok": True}



    # ---------- the operator's own measurements ----------
    @property
    def _measurements_path(self) -> Path:
        return self.work_dir / "measurements.json"

    def measurements(self) -> list[dict]:
        try:
            return json.loads(self._measurements_path.read_text())
        except (OSError, ValueError):
            return []

    def sheet_scale(self, con, sheet: str) -> tuple[float | None, str, str]:
        """The scale to measure a sheet with: (mm per point, status, how it was checked).
        The stated scale, checked by the printed ruler and written dimensions: the operator's
        own scale checks (stored), or the written core sizes QTM checked on the last run."""
        row = store.find_sheet(con, sheet)
        cal = store.current_calibration(con, row["id"])
        if cal is None or cal["mm_per_pt"] is None:
            return None, "Unresolved", "the stated scale could not be read or the checks disagree"
        status = cal["status"]
        checks = json.loads(cal["checks_json"] or "[]")
        mine = [c for c in checks if c["name"] == "written_dimension"]
        note = f"stated {cal['stated_text']}"
        if mine:
            note += f"; {sum(c['passed'] for c in mine)} of {len(mine)} written dimensions you checked agree"
        trial = self._trial_cal.get(sheet)
        if status != "Verified" and trial and trial[0] == "Verified":
            status, note = "Verified", note + f"; checked by QTM on the last run ({trial[1]})"
        return cal["mm_per_pt"], status, note

    def _snapper(self, con, sheet: str):
        if sheet not in self._snappers:
            from .pdf_source import extract_paths
            from .shx import glyphs_from_paths, group_words
            from .takeoff_measure import Snapper
            with self._pdf_lock:
                _, page = self._page(con, sheet)
                paths = extract_paths(page)
            words = [w.bbox for w in group_words(glyphs_from_paths(paths)) if len(w.glyphs) >= 2]
            self._snappers[sheet] = Snapper(paths, text_boxes=words)
        return self._snappers[sheet]

    def snap(self, img: str, x: float, y: float, r_px: float) -> dict:
        """Snap a point given in image pixels to the nearest drawn corner or edge."""
        sheet, z = self._img_sheet[img]
        hit = self._snapper(store.connect(self.db_path), sheet).snap(x / z, y / z, r_px / z)
        return {"x": hit[0] * z, "y": hit[1] * z, "kind": hit[2]} if hit else {"kind": None}

    def scale_info(self, img: str) -> dict:
        sheet, _ = self._img_sheet[img]
        k, status, note = self.sheet_scale(store.connect(self.db_path), sheet)
        return {"sheet": sheet, "mm_per_pt": k, "status": status, "note": note}

    def add_measurement(self, m: dict) -> dict:
        """Measure what the operator drew (Python does the measuring), keep it, and if asked
        use it as an answer to a value, or as a check of the sheet's scale."""
        from .takeoff_measure import measure
        sheet, z = self._img_sheet[m["img"]]
        con = store.connect(self.db_path)
        row = store.find_sheet(con, sheet)

        def pts(shape):
            return [{"x": p["x"] / z, "y": p["y"] / z, **({"via": {"x": p["via"]["x"] / z, "y": p["via"]["y"] / z}}
                                                         if p.get("via") else {})} for p in shape]
        points, holes = pts(m["points"]), [pts(h) for h in m.get("holes") or [] if len(h) >= 3]
        result = {}
        if m.get("check_written_mm"):                # the operator's scale check: a written dimension
            from .ingest import check_written_dimension
            from .scale import WrittenDimension
            from .takeoff_measure import length
            d = length(points[:2])
            xs, ys = [p["x"] for p in points[:2]], [p["y"] for p in points[:2]]
            cal, excs = check_written_dimension(con, sheet, WrittenDimension(
                float(m["check_written_mm"]), d, "operator", m.get("note") or "checked in the live app",
                (min(xs), min(ys), max(xs), max(ys))))
            result["scale_check"] = {"status": cal.status.value,
                                     "checks": [{"ok": c.passed, "what": c.detail} for c in cal.checks],
                                     "problems": [e.message for e in excs]}
        k, status, note = self.sheet_scale(con, sheet)
        meas = measure(m["kind"], sheet, row["revision"], points, holes, k, status, note)
        if k is None:
            return {"ok": False, "error": f"{sheet} has no usable scale, so nothing can be measured on it", **result}
        entry = {"id": (max([x["id"] for x in self.measurements()] or [0]) + 1), "at": time.strftime("%Y-%m-%d %H:%M"),
                 "step": m.get("step"), "sheet": sheet, "revision": row["revision"], "kind": meas.kind,
                 "points": meas.points, "holes": meas.holes, "arcs": meas.arcs, "length_m": meas.length_m,
                 "area_m2": meas.area_m2, "perimeter_m": meas.perimeter_m, "mm_per_pt": k,
                 "scale_status": status, "scale_note": note, "what": meas.describe(),
                 "label": m.get("label") or "", "answer_for": None, "check_written_mm": m.get("check_written_mm")}
        replaces = m.get("replaces")
        if m.get("answer"):
            from .trial import record_answer
            name, value = m["answer"], meas.area_m2 if meas.kind == "area" else meas.length_m
            if not self.spec_path.exists():
                return {"ok": False, "error": "QTM has not written the takeoff yet: measure again when the run has finished"}
            spec = json.loads(self.spec_path.read_text())
            if name not in spec["values"]:
                return {"ok": False, "error": f"{name} is not a value in this takeoff"}
            if status != "Verified":
                entry["warning"] = (f"the scale of {sheet} is {status} ({note}); check it with two written dimensions "
                                    f"(Check scale) before relying on this")
            record_answer(self.spec_path, con, name, round(value, 4),
                          f"measured by the operator: {meas.describe()}; measurement #{entry['id']}"
                          + (f"; {m['note']}" if m.get("note") else ""))
            entry["answer_for"] = name
            self._supersede_step_answers(name)
        all_m = self.measurements()
        if replaces:
            for x in all_m:
                if x["id"] == replaces:
                    x["replaced_by"] = entry["id"]
        all_m.append(entry)
        self._measurements_path.write_text(json.dumps(all_m, indent=1))
        if entry["answer_for"] and self.state == "done":
            self._event("quantities", **self.quantities(con))
        return {"ok": True, "measurement": entry, **result}

    def delete_measurement(self, mid: int) -> dict:
        all_m = [x for x in self.measurements() if x["id"] != mid]
        self._measurements_path.write_text(json.dumps(all_m, indent=1))
        return {"ok": True}
