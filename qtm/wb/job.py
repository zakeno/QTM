"""Track 0: the element record.

One job = one SQLite file in the work folder. It holds the elements Zahoor takes off, their
measurements (with the sheet, revision and file fingerprint they were measured on), groups,
questions and answers, project rules, and the full history of every change.

Every change goes through Job.change(): it records, for each row it touches, the row before and
after. Undo puts the 'before' rows back, redo the 'after' rows. The same log is the audit trail
(who changed what, when) and the store of labelled examples that QTM learns from.
Nothing here ever writes to a drawing.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS elements (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    type TEXT NOT NULL,
    subtype TEXT,
    level TEXT, zone TEXT,
    fields_json TEXT NOT NULL DEFAULT '{}',      -- {"thickness_mm": {"value": 200, "status": "Provisional", "source": "..."}}
    confirmed_by TEXT, confirmed_at TEXT,         -- set when Zahoor accepts the element
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS measurements (
    id INTEGER PRIMARY KEY,
    element_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                           -- line | polyline | area | count
    role TEXT,                                    -- what it measures for the element: length, plan, opening, height, count
    sheet TEXT NOT NULL, revision TEXT, file_sha256 TEXT, page_index INTEGER,
    points_json TEXT NOT NULL, holes_json TEXT NOT NULL DEFAULT '[]',
    mm_per_pt REAL, scale_status TEXT, scale_note TEXT,
    length_m REAL, area_m2 REAL, perimeter_m REAL, count INTEGER,
    written_mm REAL,                              -- a written dimension it is checked against
    how TEXT,                                     -- drawn | picked | traced
    created_at TEXT NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS groups (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,                           -- package (Form, Reo, Pour) | custom
    colour TEXT NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS element_groups (
    id INTEGER PRIMARY KEY,
    element_id INTEGER NOT NULL, group_id INTEGER NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS answers (
    id INTEGER PRIMARY KEY,
    element_id INTEGER, question TEXT NOT NULL, answer TEXT NOT NULL, reason TEXT,
    by TEXT NOT NULL, at TEXT NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS rules (
    id INTEGER PRIMARY KEY,
    scope TEXT NOT NULL,                          -- project | sheet | group | element
    scope_key TEXT NOT NULL DEFAULT '',
    key TEXT NOT NULL,
    value_json TEXT NOT NULL,
    status TEXT NOT NULL,                         -- Verified (confirmed) | Provisional (pre-filled)
    source TEXT,
    at TEXT NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    action TEXT NOT NULL,                         -- plain words: "rename CW1 to CW1-GF"
    by TEXT NOT NULL,
    changes_json TEXT NOT NULL,                   -- [[table, id, before, after], ...]
    undone INTEGER NOT NULL DEFAULT 0,
    seconds REAL                                  -- time since the previous action (time per element)
);
CREATE TABLE IF NOT EXISTS drawings (             -- every PDF the job has used, by fingerprint
    sha256 TEXT PRIMARY KEY, path TEXT NOT NULL, first_seen TEXT NOT NULL, last_checked TEXT NOT NULL
);
"""

TABLES = ("elements", "measurements", "groups", "element_groups", "answers", "rules")
PACKAGES = [("Form", "#1f77b4"), ("Reo", "#d62728"), ("Pour", "#2ca02c")]
OPERATOR = "Zahoor"


def now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


class Job:
    """The element record of one job. Thread-safe: the web server calls it from several threads."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.con = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA journal_mode=WAL")      # every change is on disk as soon as it is made
        self.con.executescript(SCHEMA)
        self._cols = {t: [r[1] for r in self.con.execute(f"PRAGMA table_info({t})")] for t in TABLES}
        self._last_action = time.time()
        if not self.con.execute("SELECT 1 FROM groups").fetchone():
            for name, colour in PACKAGES:
                self.con.execute("INSERT INTO groups(name, kind, colour) VALUES (?,?,?)", (name, "package", colour))

    # ---------- reading ----------
    def rows(self, table: str, where: str = "deleted = 0", args=()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self.con.execute(f"SELECT * FROM {table} WHERE {where} ORDER BY id", args)]

    def row(self, table: str, rid: int) -> dict | None:
        with self._lock:
            r = self.con.execute(f"SELECT * FROM {table} WHERE id = ?", (rid,)).fetchone()
            return dict(r) if r else None

    def meta(self, key: str, default=None):
        r = self.con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return json.loads(r[0]) if r else default

    def set_meta(self, key: str, value) -> None:
        with self._lock:
            self.con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)", (key, json.dumps(value)))

    # ---------- changing (every change is undoable and logged) ----------
    @contextmanager
    def change(self, action: str, by: str = OPERATOR):
        """with job.change("rename CW1") as c: c.insert(...); c.update(...); c.delete(...)"""
        with self._lock:
            c = _Change(self)
            self.con.execute("BEGIN")
            try:
                yield c
                if c.changes:
                    t = time.time()
                    self.con.execute("INSERT INTO history(at, action, by, changes_json, seconds) VALUES (?,?,?,?,?)",
                                     (now(), action, by, json.dumps(c.changes), round(t - self._last_action, 1)))
                    self._last_action = t
                    # a new change after undo: the undone steps can no longer be redone
                    self.con.execute("DELETE FROM history WHERE undone = 1")
                self.con.execute("COMMIT")
            except Exception:
                self.con.execute("ROLLBACK")
                raise

    def _put(self, table: str, rid: int, values: dict | None):
        """Put a row back to exactly these values (None = the row did not exist)."""
        if values is None:
            self.con.execute(f"DELETE FROM {table} WHERE id = ?", (rid,))
            return
        cols = list(values)
        self.con.execute(f"INSERT OR REPLACE INTO {table}({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                         [values[c] for c in cols])

    def undo(self) -> str | None:
        with self._lock:
            h = self.con.execute("SELECT * FROM history WHERE undone = 0 ORDER BY id DESC LIMIT 1").fetchone()
            if not h:
                return None
            self.con.execute("BEGIN")
            for table, rid, before, _after in reversed(json.loads(h["changes_json"])):
                self._put(table, rid, before)
            self.con.execute("UPDATE history SET undone = 1 WHERE id = ?", (h["id"],))
            self.con.execute("COMMIT")
            return h["action"]

    def redo(self) -> str | None:
        with self._lock:
            h = self.con.execute("SELECT * FROM history WHERE undone = 1 ORDER BY id LIMIT 1").fetchone()
            if not h:
                return None
            self.con.execute("BEGIN")
            for table, rid, _before, after in json.loads(h["changes_json"]):
                self._put(table, rid, after)
            self.con.execute("UPDATE history SET undone = 0 WHERE id = ?", (h["id"],))
            self.con.execute("COMMIT")
            return h["action"]

    def history(self, limit: int = 200) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self.con.execute(
                "SELECT id, at, action, by, undone, seconds FROM history ORDER BY id DESC LIMIT ?", (limit,))]

    def can(self) -> dict:
        with self._lock:
            u = self.con.execute("SELECT action FROM history WHERE undone = 0 ORDER BY id DESC LIMIT 1").fetchone()
            r = self.con.execute("SELECT action FROM history WHERE undone = 1 ORDER BY id LIMIT 1").fetchone()
            return {"undo": u[0] if u else None, "redo": r[0] if r else None}

    def examples(self) -> list[dict]:
        """Labelled examples for learning: every change with its before/after, in time order."""
        with self._lock:
            return [{**dict(r), "changes": json.loads(r["changes_json"])} for r in
                    self.con.execute("SELECT * FROM history WHERE undone = 0 ORDER BY id")]

    # ---------- drawings ----------
    def note_drawing(self, sha: str, path: str):
        with self._lock:
            self.con.execute("""INSERT INTO drawings(sha256, path, first_seen, last_checked) VALUES (?,?,?,?)
                                ON CONFLICT(sha256) DO UPDATE SET last_checked = excluded.last_checked, path = excluded.path""",
                             (sha, path, now(), now()))


class _Change:
    def __init__(self, job: Job):
        self.job = job
        self.changes: list = []

    def insert(self, table: str, **values) -> int:
        cols = list(values)
        cur = self.job.con.execute(f"INSERT INTO {table}({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                                   [values[c] for c in cols])
        rid = cur.lastrowid
        self.changes.append([table, rid, None, self.job.row(table, rid)])
        return rid

    def update(self, table: str, rid: int, **values) -> None:
        before = self.job.row(table, rid)
        if before is None:
            raise KeyError(f"{table} {rid} does not exist")
        if all(before.get(k) == v for k, v in values.items()):
            return
        sets = ", ".join(f"{k} = ?" for k in values)
        self.job.con.execute(f"UPDATE {table} SET {sets} WHERE id = ?", [*values.values(), rid])
        self.changes.append([table, rid, before, self.job.row(table, rid)])

    def delete(self, table: str, rid: int) -> None:
        """Soft delete: the row stays in the file (and in the audit trail) but is hidden."""
        self.update(table, rid, deleted=1)
