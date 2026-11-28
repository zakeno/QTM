from helpers import A1_PT, span, stronghold_spans
from qtm.status import Status
from qtm.titleblock import STRONGHOLD_A1, TEXCO_A1, choose_template, extract_sheet, package_checks


def test_reads_all_fields():
    rec, excs = extract_sheet(stronghold_spans(), 17, STRONGHOLD_A1, A1_PT)
    assert excs == []
    assert rec.drawing_number == "S6.02"
    assert rec.revision == "2"
    assert rec.title == "LEVEL 1 SLAB GENERAL ARRANGEMENT PLAN"
    assert rec.scale_text == "1:100 @A1"
    assert rec.project_number == "SH25553"
    assert [r.rev for r in rec.revision_history] == ["1", "2"]
    assert rec.revision_history[1].date == "02.04.2026"
    assert rec.status is Status.VERIFIED
    assert rec.discipline_prefix == "S"
    assert rec.sources["drawing_number"]  # traceable to a bbox


def test_revision_conflict_with_schedule():
    rec, excs = extract_sheet(stronghold_spans(rev="2", schedule=("1",)), 2, STRONGHOLD_A1, A1_PT)
    assert [e.code for e in excs] == ["TB_REVISION_CONFLICT"]
    assert rec.status is Status.UNRESOLVED


def test_drawing_number_conflict_with_design_record():
    rec, excs = extract_sheet(stronghold_spans(number="S3.02", rdr_number="S3.01"), 4, STRONGHOLD_A1, A1_PT)
    assert [e.code for e in excs] == ["TB_DRAWING_NUMBER_CONFLICT"]
    assert excs[0].evidence == {"title_block": "S3.02", "other": "S3.01"}
    assert rec.status is Status.UNRESOLVED


def test_missing_required_field():
    spans = [s for s in stronghold_spans() if s.text != "Scale"]
    rec, excs = extract_sheet(spans, 0, STRONGHOLD_A1, A1_PT)
    assert "TB_FIELD_MISSING" in [e.code for e in excs]
    assert rec.status is Status.UNRESOLVED


def test_no_crosscheck_gives_provisional():
    spans = [s for s in stronghold_spans() if s.text not in ("Drawing No:", "Revision Schedule")]
    rec, excs = extract_sheet(spans, 0, STRONGHOLD_A1, A1_PT)
    assert rec.drawing_number == "S6.02"
    assert rec.status is Status.PROVISIONAL
    assert {e.code for e in excs} == {"TB_CROSSCHECK_MISSING", "TB_REVISION_SCHEDULE_MISSING"}


def test_label_repeated_outside_title_block_is_ignored():
    spans = stronghold_spans() + [span("Drawing Number", 400, 400)]  # e.g. a drawing list
    assert choose_template(spans, A1_PT) is STRONGHOLD_A1
    rec, excs = extract_sheet(spans, 0, STRONGHOLD_A1, A1_PT)
    assert rec.drawing_number == "S6.02" and excs == []


def test_choose_template_none_for_unknown_layout():
    assert choose_template([span("Sheet No", 2200, 1600)], A1_PT) is None


def test_texco_template():
    spans = [span("DRAWING NO.", 2231, 1587, h=8), span("A1001", 2231, 1600, h=22, size=19),
             span("REVISION NO.", 2231, 1541, h=8), span("03", 2231, 1553, w=22, h=21, size=19),
             span("DRAWING TITLE :", 1916, 1541, h=9), span("GENERAL DETAILS", 1995, 1555, h=9),
             span("LIFT DETAILS", 1984, 1563, h=13),
             span("PAPER", 1872, 1541, h=9), span("A1", 1873, 1587, h=21), span("1:50,", 1876, 1614, h=8),
             span("1:100", 1875, 1623, h=8),
             span("Drawing No:", 184, 91, h=11), span("A1001", 301, 91, w=28, h=11)]
    assert choose_template(spans, A1_PT) is TEXCO_A1
    rec, excs = extract_sheet(spans, 65, TEXCO_A1, A1_PT)
    assert excs == []
    assert (rec.drawing_number, rec.revision, rec.title, rec.scale_text) == \
        ("A1001", "03", "GENERAL DETAILS LIFT DETAILS", "A1 1:50, 1:100")
    assert rec.status is Status.VERIFIED


def test_duplicate_drawing_numbers_in_package():
    a, _ = extract_sheet(stronghold_spans(number="S4.01"), 9, STRONGHOLD_A1, A1_PT)
    b, _ = extract_sheet(stronghold_spans(number="S4.01"), 10, STRONGHOLD_A1, A1_PT)
    excs = package_checks([a, b])
    assert [e.code for e in excs] == ["REG_DUPLICATE_DRAWING"]
    assert a.status is Status.UNRESOLVED and b.status is Status.UNRESOLVED
