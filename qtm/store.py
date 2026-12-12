"""SQLite storage. One database per takeoff project.

Every stored fact carries its source: document SHA-256, page index and
sheet-coordinate bbox, so any quantity can be traced back to the drawing.
Calibrations are append-only: a re-calibration adds a row, the newest row is
current, and older rows remain as history.
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from .exception_register import QtmException
from .pdf_source import Span, VectorPath
from .scale import Calibration
from .titleblock import SheetRecord

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL UNIQUE,
    role TEXT NOT NULL,                -- structural | architectural | other
    page_count INTEGER NOT NULL,
    ingested_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sheets (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    page_index INTEGER NOT NULL,
    drawing_number TEXT,
    revision TEXT,
    title TEXT,
    scale_text TEXT,
    project_number TEXT,
    status_text TEXT,
    template TEXT,
    register_status TEXT NOT NULL,
    width_pt REAL NOT NULL,
    height_pt REAL NOT NULL,
    rotation INTEGER NOT NULL,
    geometry_loaded INTEGER NOT NULL DEFAULT 0,
    sources_json TEXT NOT NULL,
    revisions_json TEXT NOT NULL,
    UNIQUE(document_id, page_index)
);
CREATE INDEX IF NOT EXISTS ix_sheets_number ON sheets(drawing_number);

CREATE TABLE IF NOT EXISTS text_spans (
    id INTEGER PRIMARY KEY,
    sheet_id INTEGER NOT NULL REFERENCES sheets(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    x0 REAL, y0 REAL, x1 REAL, y1 REAL,
    size REAL, font TEXT
);
CREATE INDEX IF NOT EXISTS ix_spans_sheet ON text_spans(sheet_id);

CREATE TABLE IF NOT EXISTS paths (
    id INTEGER PRIMARY KEY,
    sheet_id INTEGER NOT NULL REFERENCES sheets(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    kind TEXT,
    stroke_json TEXT, fill_json TEXT,
    width REAL, dashes TEXT,
    x0 REAL, y0 REAL, x1 REAL, y1 REAL,
    items_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_paths_sheet_bbox ON paths(sheet_id, x0, y0);

CREATE TABLE IF NOT EXISTS calibrations (
    id INTEGER PRIMARY KEY,
    sheet_id INTEGER NOT NULL REFERENCES sheets(id) ON DELETE CASCADE,
    view TEXT NOT NULL,
    stated_text TEXT,
    stated_kind TEXT NOT NULL,
    ratio REAL,
    mm_per_pt REAL,
    status TEXT NOT NULL,
    checks_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS exceptions (
    id INTEGER PRIMARY KEY,
    document_id INTEGER REFERENCES documents(id) ON DELETE CASCADE,
    code TEXT NOT NULL,
    severity TEXT NOT NULL,
    message TEXT NOT NULL,
    drawing_number TEXT,
    page_index INTEGER,
    bbox_json TEXT,
    evidence_json TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'open',   -- open | resolved
    resolution TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trial_runs (
    id INTEGER PRIMARY KEY,
    trial TEXT NOT NULL,
    trial_sha256 TEXT,
    answers_sha256 TEXT,
    code TEXT NOT NULL,
    run_at TEXT NOT NULL,
    report_path TEXT NOT NULL,
    totals_json TEXT NOT NULL,
    drawings_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trial_exceptions (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES trial_runs(id) ON DELETE CASCADE,
    code TEXT NOT NULL,
    severity TEXT NOT NULL,
    message TEXT NOT NULL,
    drawing_number TEXT,
    evidence_json TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: str | Path) -> sqlite3.Connection:
    # timeout: the live app reads and writes from more than one thread
    con = sqlite3.connect(str(path), timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript(SCHEMA)
    con.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
    con.commit()       # don't hold a write lock for as long as the connection lives
    return con


def upsert_document(con: sqlite3.Connection, path: str, sha256: str, role: str, page_count: int) -> int:
    """Re-ingesting the same file rebuilds everything derived from it (ingest carries the
    calibration history and resolved exceptions over; see ingest._snapshot)."""
    con.execute("DELETE FROM documents WHERE sha256 = ?", (sha256,))
    cur = con.execute(
        "INSERT INTO documents(path, sha256, role, page_count, ingested_at) VALUES (?,?,?,?,?)",
        (path, sha256, role, page_count, _now()))
    return int(cur.lastrowid)


def insert_sheet(con: sqlite3.Connection, document_id: int, rec: SheetRecord,
                 size_pt: tuple[float, float], rotation: int) -> int:
    cur = con.execute(
        """INSERT INTO sheets(document_id, page_index, drawing_number, revision, title, scale_text,
               project_number, status_text, template, register_status, width_pt, height_pt, rotation,
               sources_json, revisions_json)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (document_id, rec.page_index, rec.drawing_number, rec.revision, rec.title, rec.scale_text,
         rec.project_number, rec.status_text, rec.template, rec.status.value, size_pt[0], size_pt[1],
         rotation, json.dumps(rec.sources), json.dumps([asdict(r) for r in rec.revision_history])))
    return int(cur.lastrowid)


def update_register_status(con: sqlite3.Connection, sheet_id: int, status: str) -> None:
    con.execute("UPDATE sheets SET register_status = ? WHERE id = ?", (status, sheet_id))


def insert_spans(con: sqlite3.Connection, sheet_id: int, spans: list[Span]) -> None:
    con.executemany(
        "INSERT INTO text_spans(sheet_id, text, x0, y0, x1, y1, size, font) VALUES (?,?,?,?,?,?,?,?)",
        [(sheet_id, s.text, *s.bbox, s.size, s.font) for s in spans])


def insert_paths(con: sqlite3.Connection, sheet_id: int, paths: list[VectorPath]) -> None:
    con.executemany(
        """INSERT INTO paths(sheet_id, seq, kind, stroke_json, fill_json, width, dashes,
               x0, y0, x1, y1, items_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        [(sheet_id, p.seq, p.kind, json.dumps(p.stroke_color), json.dumps(p.fill_color), p.width,
          p.dashes, *p.bbox, json.dumps([[it.op, [list(pt) for pt in it.points]] for it in p.items]))
         for p in paths])
    con.execute("UPDATE sheets SET geometry_loaded = 1 WHERE id = ?", (sheet_id,))


def insert_calibration(con: sqlite3.Connection, sheet_id: int, cal: Calibration) -> int:
    cur = con.execute(
        """INSERT INTO calibrations(sheet_id, view, stated_text, stated_kind, ratio, mm_per_pt, status,
               checks_json, created_at) VALUES (?,?,?,?,?,?,?,?,?)""",
        (sheet_id, cal.view, cal.stated.text, cal.stated.kind, cal.stated.ratio, cal.mm_per_pt,
         cal.status.value, json.dumps([asdict(c) for c in cal.checks]), _now()))
    return int(cur.lastrowid)


def copy_calibration(con: sqlite3.Connection, sheet_id: int, row: dict) -> int:
    """Carry a stored calibration over to a re-ingested sheet, keeping its original time."""
    cur = con.execute(
        """INSERT INTO calibrations(sheet_id, view, stated_text, stated_kind, ratio, mm_per_pt, status,
               checks_json, created_at) VALUES (?,?,?,?,?,?,?,?,?)""",
        (sheet_id, row["view"], row["stated_text"], row["stated_kind"], row["ratio"], row["mm_per_pt"],
         row["status"], row["checks_json"], row["created_at"]))
    return int(cur.lastrowid)


def insert_exceptions(con: sqlite3.Connection, document_id: int | None, excs: list[QtmException]) -> None:
    con.executemany(
        """INSERT INTO exceptions(document_id, code, severity, message, drawing_number, page_index,
               bbox_json, evidence_json, created_at) VALUES (?,?,?,?,?,?,?,?,?)""",
        [(document_id, e.code, e.severity.value, e.message, e.sheet, e.page_index,
          json.dumps(e.bbox) if e.bbox else None, json.dumps(e.evidence, default=str), _now())
         for e in excs])


def insert_trial_run(con: sqlite3.Connection, stamp: dict, report_path: str, totals: dict,
                     excs: list[QtmException]) -> int:
    """Keep a record of every trial run and the exceptions it raised, next to the drawings."""
    with con:
        cur = con.execute(
            """INSERT INTO trial_runs(trial, trial_sha256, answers_sha256, code, run_at, report_path, totals_json,
                   drawings_json) VALUES (?,?,?,?,?,?,?,?)""",
            (stamp["trial"], stamp["trial_sha256"], stamp["answers_sha256"], stamp["code"], stamp["run_at"],
             report_path, json.dumps(totals), json.dumps(stamp["drawings"])))
        run_id = int(cur.lastrowid)
        con.executemany(
            """INSERT INTO trial_exceptions(run_id, code, severity, message, drawing_number, evidence_json)
               VALUES (?,?,?,?,?,?)""",
            [(run_id, e.code, e.severity.value, e.message, e.sheet, json.dumps(e.evidence, default=str)) for e in excs])
    return run_id


def current_calibration(con: sqlite3.Connection, sheet_id: int, view: str = "sheet") -> sqlite3.Row | None:
    return con.execute(
        "SELECT * FROM calibrations WHERE sheet_id = ? AND view = ? ORDER BY id DESC LIMIT 1",
        (sheet_id, view)).fetchone()


def compare_revisions(a: str | None, b: str | None) -> int | None:
    """>0 if revision a is later than b, 0 if equal, <0 if earlier, None if they cannot be compared
    (blank, or different schemes such as '3' against 'C')."""
    a, b = (a or "").strip().upper(), (b or "").strip().upper()
    if not a or not b:
        return None
    if a == b:
        return 0
    ma, mb = re.fullmatch(r"([A-Z]*)(\d*)", a), re.fullmatch(r"([A-Z]*)(\d*)", b)
    if not ma or not mb:
        return None
    (pa, na), (pb, nb) = ma.groups(), mb.groups()
    if na and nb and pa == pb:                   # 1 vs 2, P1 vs P2
        return (int(na) > int(nb)) - (int(na) < int(nb))
    if not na and not nb and len(pa) == len(pb):  # A vs C
        return (pa > pb) - (pa < pb)
    return None


def find_sheet(con: sqlite3.Connection, drawing_number: str) -> sqlite3.Row:
    """The current sheet with this drawing number.

    When several ingested packages hold the drawing, the sheet from the most
    recently ingested package is current, but only if its revision is the same
    or later than every older one. Anything else is ambiguous and refused."""
    rows = con.execute(
        """SELECT s.*, d.ingested_at FROM sheets s JOIN documents d ON d.id = s.document_id
           WHERE s.drawing_number = ? ORDER BY d.ingested_at DESC, d.id DESC""", (drawing_number,)).fetchall()
    if not rows:
        raise LookupError(f"drawing {drawing_number!r} is not in the register")
    if len({r["document_id"] for r in rows}) < len(rows):
        raise LookupError(f"drawing {drawing_number!r} appears more than once in the same package")
    newest = rows[0]
    for old in rows[1:]:
        c = compare_revisions(newest["revision"], old["revision"])
        if c is None or c < 0:
            raise LookupError(f"drawing {drawing_number!r}: the newest package has rev {newest['revision'] or '?'} "
                              f"but an older one has rev {old['revision'] or '?'}; cannot tell which is current")
    return newest


def superseded(con: sqlite3.Connection, drawing_number: str) -> list[sqlite3.Row]:
    """Older copies of a drawing that find_sheet passed over."""
    current = find_sheet(con, drawing_number)
    return [r for r in con.execute("SELECT * FROM sheets WHERE drawing_number = ? AND id != ?",
                                   (drawing_number, current["id"]))]


def document_of(con: sqlite3.Connection, sheet: sqlite3.Row) -> sqlite3.Row:
    return con.execute("SELECT * FROM documents WHERE id = ?", (sheet["document_id"],)).fetchone()


def load_spans(con: sqlite3.Connection, sheet_id: int) -> list[Span]:
    return [Span(r["text"], (r["x0"], r["y0"], r["x1"], r["y1"]), r["size"], r["font"])
            for r in con.execute("SELECT * FROM text_spans WHERE sheet_id = ? ORDER BY id", (sheet_id,))]
