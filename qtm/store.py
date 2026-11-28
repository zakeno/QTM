"""SQLite storage. One database per takeoff project.

Every stored fact carries its source: document SHA-256, page index and
sheet-coordinate bbox, so any quantity can be traced back to the drawing.
Calibrations are append-only: a re-calibration adds a row, the newest row is
current, and older rows remain as history.
"""
from __future__ import annotations

import json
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
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: str | Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript(SCHEMA)
    con.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
    return con


def upsert_document(con: sqlite3.Connection, path: str, sha256: str, role: str, page_count: int) -> int:
    """Re-ingesting the same file replaces everything derived from it."""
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


def insert_exceptions(con: sqlite3.Connection, document_id: int | None, excs: list[QtmException]) -> None:
    con.executemany(
        """INSERT INTO exceptions(document_id, code, severity, message, drawing_number, page_index,
               bbox_json, evidence_json, created_at) VALUES (?,?,?,?,?,?,?,?,?)""",
        [(document_id, e.code, e.severity.value, e.message, e.sheet, e.page_index,
          json.dumps(e.bbox) if e.bbox else None, json.dumps(e.evidence, default=str), _now())
         for e in excs])


def current_calibration(con: sqlite3.Connection, sheet_id: int, view: str = "sheet") -> sqlite3.Row | None:
    return con.execute(
        "SELECT * FROM calibrations WHERE sheet_id = ? AND view = ? ORDER BY id DESC LIMIT 1",
        (sheet_id, view)).fetchone()


def find_sheet(con: sqlite3.Connection, drawing_number: str) -> sqlite3.Row:
    rows = con.execute("SELECT * FROM sheets WHERE drawing_number = ?", (drawing_number,)).fetchall()
    if len(rows) != 1:
        raise LookupError(f"drawing {drawing_number!r} matches {len(rows)} sheets")
    return rows[0]


def load_spans(con: sqlite3.Connection, sheet_id: int) -> list[Span]:
    return [Span(r["text"], (r["x0"], r["y0"], r["x1"], r["y1"]), r["size"], r["font"])
            for r in con.execute("SELECT * FROM text_spans WHERE sheet_id = ? ORDER BY id", (sheet_id,))]
