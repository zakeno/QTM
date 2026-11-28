"""Ingest a drawing package: register every sheet, store text, and store vector
geometry for the sheets in scope. Calibrate every sheet from its stated scale.

Geometry is only extracted for sheets the operator puts in scope, because a
structural package can hold 30,000+ vector paths per sheet.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from . import store
from .exception_register import ExceptionRegister, QtmException, Severity
from .pdf_source import extract_paths, extract_spans, open_readonly, sha256_file, sheet_size_pt, stroked_segments
from .scale import CheckResult, WrittenDimension, calibrate, find_print_ruler
from .status import Status
from .titleblock import SheetRecord, choose_template, extract_sheet, package_checks


@dataclass
class IngestResult:
    document_id: int
    sheets: list[SheetRecord] = field(default_factory=list)
    exceptions: ExceptionRegister = field(default_factory=ExceptionRegister)


def ingest(con: sqlite3.Connection, pdf_path: str | Path, role: str,
           geometry_for: set[str] | None = None) -> IngestResult:
    """geometry_for: drawing numbers whose vector geometry should be stored
    (None = none, {'*'} = all)."""
    pdf_path = Path(pdf_path)
    sha = sha256_file(pdf_path)
    doc = open_readonly(pdf_path)
    geometry_for = geometry_for or set()
    with con:
        prior = _snapshot(con, sha)       # re-ingesting the same file keeps its history
        doc_id = store.upsert_document(con, str(pdf_path), sha, role, doc.page_count)
        result = IngestResult(document_id=doc_id)
        sheet_ids: dict[int, int] = {}
        for i, page in enumerate(doc):
            spans = extract_spans(page)
            size = sheet_size_pt(page)
            template = choose_template(spans, size)
            if template is None:
                rec = SheetRecord(page_index=i, status=Status.UNRESOLVED)
                excs = [QtmException("TB_NO_TEMPLATE", Severity.ERROR,
                                     "no known title block layout matches this page", page_index=i)]
            else:
                rec, excs = extract_sheet(spans, i, template, size)
            sid = store.insert_sheet(con, doc_id, rec, size, page.rotation)
            sheet_ids[i] = sid
            store.insert_spans(con, sid, spans)

            ruler = None
            if "*" in geometry_for or (rec.drawing_number and rec.drawing_number in geometry_for):
                paths = extract_paths(page)
                store.insert_paths(con, sid, paths)
                ruler = find_print_ruler(spans, stroked_segments(paths))

            old_cals = prior["calibrations"].get(i, [])
            for row in old_cals:               # history first, so the new row stays current
                store.copy_calibration(con, sid, row)
            written = written_checks(next((r for r in reversed(old_cals) if r["view"] == "sheet"), None))
            cal, cal_excs = calibrate(rec.scale_text, size, sheet=rec.drawing_number,
                                      page_index=i, ruler=ruler, written=written)
            store.insert_calibration(con, sid, cal)
            excs += cal_excs
            result.sheets.append(rec)
            result.exceptions.extend(excs)

        pkg = package_checks(result.sheets)
        result.exceptions.extend(pkg)
        for rec in result.sheets:  # package checks may downgrade a sheet
            store.update_register_status(con, sheet_ids[rec.page_index], rec.status.value)
        store.insert_exceptions(con, doc_id, list(result.exceptions))
        for e in prior["exceptions"]:        # keep what the operator resolved (or a check superseded)
            con.execute("""UPDATE exceptions SET state = ?, resolution = ?
                           WHERE document_id = ? AND page_index IS ? AND code = ? AND message = ? AND state = 'open'""",
                        (e["state"], e["resolution"], doc_id, e["page_index"], e["code"], e["message"]))
    return result


def _snapshot(con: sqlite3.Connection, sha: str) -> dict:
    """Calibrations (per page) and non-open exception states of an earlier ingest of the same file."""
    out: dict = {"calibrations": {}, "exceptions": []}
    d = con.execute("SELECT id FROM documents WHERE sha256 = ?", (sha,)).fetchone()
    if d is None:
        return out
    for r in con.execute("""SELECT c.*, s.page_index FROM calibrations c JOIN sheets s ON s.id = c.sheet_id
                            WHERE s.document_id = ? ORDER BY c.id""", (d["id"],)):
        out["calibrations"].setdefault(r["page_index"], []).append(dict(r))
    out["exceptions"] = [dict(r) for r in con.execute(
        "SELECT page_index, code, message, state, resolution FROM exceptions WHERE document_id = ? AND state != 'open'",
        (d["id"],))]
    return out


def written_checks(calibration_row) -> list[WrittenDimension]:
    """The written-dimension checks recorded in a stored calibration (e.g. from check-dim)."""
    if calibration_row is None:
        return []
    return [WrittenDimension(c["evidence"]["written_mm"], c["evidence"]["measured_pt"], c["evidence"]["source"],
                             c["evidence"].get("reference", ""))
            for c in json.loads(calibration_row["checks_json"]) if c["name"] == "written_dimension"]


def check_written_dimension(con: sqlite3.Connection, drawing_number: str, dim: WrittenDimension,
                            view: str = "sheet", min_written_checks: int = 2):
    """Add a written-dimension check to a sheet and re-calibrate it.

    All earlier written checks for the same sheet/view are re-applied, so the
    new calibration reflects every piece of evidence, and conflicts surface.
    """
    sheet = store.find_sheet(con, drawing_number)
    previous = store.current_calibration(con, sheet["id"], view)
    written = written_checks(previous)
    ruler = None
    if previous is not None:
        for c in json.loads(previous["checks_json"]):
            if c["name"] == "print_ruler":
                ruler = CheckResult(**c)
    written.append(dim)
    cal, excs = calibrate(sheet["scale_text"], (sheet["width_pt"], sheet["height_pt"]),
                          sheet=drawing_number, view=view, page_index=sheet["page_index"],
                          ruler=ruler, written=written, min_written_checks=min_written_checks)
    with con:
        store.insert_calibration(con, sheet["id"], cal)
        # The new calibration re-evaluates all evidence, so it replaces the open
        # calibration exceptions of the previous one (kept as 'superseded' history).
        con.execute("""UPDATE exceptions SET state = 'superseded'
                       WHERE document_id = ? AND page_index = ? AND code LIKE 'CAL_%' AND state = 'open'""",
                    (sheet["document_id"], sheet["page_index"]))
        store.insert_exceptions(con, sheet["document_id"], excs)
    return cal, excs
