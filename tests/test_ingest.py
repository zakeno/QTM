import os

import pytest

from helpers import ruler_geometry, stronghold_spans, write_rotated_sheet
from qtm import store
from qtm.ingest import check_written_dimension, ingest
from qtm.pdf_source import PT_TO_MM, sha256_file
from qtm.scale import WrittenDimension

# A "lift core" outline 2500 x 2750 at 1:100, top-left at (680, 730)
CORE = (680.0, 730.0, 680.0 + 25 / PT_TO_MM, 730.0 + 27.5 / PT_TO_MM)


@pytest.fixture
def sheet_pdf(tmp_path):
    rspans, rsegs = ruler_geometry()
    path = tmp_path / "set.pdf"
    write_rotated_sheet(path, stronghold_spans() + rspans, rsegs, rects=[CORE])
    return path


def test_ingest_rotated_sheet(tmp_path, sheet_pdf):
    before = (sha256_file(sheet_pdf), os.path.getmtime(sheet_pdf))
    con = store.connect(tmp_path / "p.sqlite")
    res = ingest(con, sheet_pdf, "structural", geometry_for={"S6.02"})
    assert (sha256_file(sheet_pdf), os.path.getmtime(sheet_pdf)) == before   # source untouched

    row = store.find_sheet(con, "S6.02")
    assert (row["revision"], row["scale_text"], row["rotation"]) == ("2", "1:100 @A1", 270)
    assert row["register_status"] == "Verified"
    assert row["geometry_loaded"] == 1
    assert con.execute("SELECT COUNT(*) FROM paths WHERE sheet_id=?", (row["id"],)).fetchone()[0] > 0

    cal = store.current_calibration(con, row["id"])
    assert cal["status"] == "Provisional"
    assert '"print_ruler", "passed": true' in cal["checks_json"]
    assert [e.code for e in res.exceptions] == ["CAL_NOT_VERIFIED"]


def test_reingest_is_idempotent(tmp_path, sheet_pdf):
    con = store.connect(tmp_path / "p.sqlite")
    ingest(con, sheet_pdf, "structural")
    ingest(con, sheet_pdf, "structural")
    assert con.execute("SELECT COUNT(*) FROM sheets").fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1


def test_written_checks_verify_then_conflict(tmp_path, sheet_pdf):
    con = store.connect(tmp_path / "p.sqlite")
    ingest(con, sheet_pdf, "structural", geometry_for={"S6.02"})
    w, h = CORE[2] - CORE[0], CORE[3] - CORE[1]

    cal, _ = check_written_dimension(con, "S6.02", WrittenDimension(2500, w, "text", "core width"))
    assert cal.status.value == "Provisional"
    cal, excs = check_written_dimension(con, "S6.02", WrittenDimension(2750, h, "text", "core depth"))
    assert cal.status.value == "Verified" and excs == []
    assert [c.name for c in cal.checks] == ["sheet_size", "print_ruler", "written_dimension", "written_dimension"]

    cal, excs = check_written_dimension(con, "S6.02", WrittenDimension(2600, w, "operator", "typo"))
    assert cal.status.value == "Unresolved"
    open_codes = [r["code"] for r in con.execute("SELECT code FROM exceptions WHERE state='open'")]
    assert open_codes == ["CAL_WRITTEN_CONFLICT"]
    history = con.execute("SELECT status FROM calibrations ORDER BY id").fetchall()
    assert [r["status"] for r in history] == ["Provisional", "Provisional", "Verified", "Unresolved"]
