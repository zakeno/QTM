import pytest

from helpers import A1_PT, ruler_geometry
from qtm.pdf_source import PT_TO_MM
from qtm.scale import (WrittenDimension, calibrate, check_sheet_size, check_written, find_print_ruler,
                       parse_scale)
from qtm.status import Status


@pytest.mark.parametrize("text,ratio,paper,kind", [
    ("1:100 @A1", 100, "A1", "ratio"),
    ("1:20 @A1", 20, "A1", "ratio"),
    ("A1 1:100", 100, "A1", "ratio"),          # architectural "PAPER" box
    ("N.T.S. @A1", None, "A1", "nts"),
    ("NTS", None, None, "nts"),
    ("AS SHOWN @A1", None, "A1", "as_shown"),
    ("A1 1:50, 1:100", None, "A1", "multiple"),
    ("A1", None, "A1", "missing"),
    ("", None, None, "missing"),
    ("SCALE BAR", None, None, "unreadable"),
])
def test_parse_scale(text, ratio, paper, kind):
    s = parse_scale(text)
    assert (s.ratio, s.paper, s.kind) == (ratio, paper, kind)


def test_sheet_size_matches_a1_either_orientation():
    assert check_sheet_size(*A1_PT, "A1").passed
    assert check_sheet_size(A1_PT[1], A1_PT[0], "A1").passed


def test_sheet_size_detects_a1_printed_to_a3():
    a3 = (420 / PT_TO_MM, 297 / PT_TO_MM)
    assert not check_sheet_size(*a3, "A1").passed


def pt(mm_real, ratio=100):
    return mm_real / ratio / PT_TO_MM


def test_written_check_passes_within_tolerance():
    assert check_written(WrittenDimension(2500, pt(2497.7), "text"), 100).passed


def test_written_check_fails_beyond_tolerance():
    c = check_written(WrittenDimension(2600, pt(2497.7), "operator"), 100)
    assert not c.passed
    assert c.evidence["diff_mm"] == pytest.approx(-102.3, abs=0.1)
    assert c.evidence["implied_ratio"] == pytest.approx(100 * 2600 / 2497.7, abs=1e-3)


def test_written_check_small_dimension_uses_paper_tolerance():
    # 200 wall drawn 0.03 pt thin is still fine (CAD export rounding)
    assert check_written(WrittenDimension(200, pt(200) - 0.03, "text"), 100).passed


def test_calibration_provisional_without_written_checks():
    cal, excs = calibrate("1:100 @A1", A1_PT)
    assert cal.status is Status.PROVISIONAL
    assert cal.mm_per_pt == pytest.approx(100 * 25.4 / 72)
    assert [e.code for e in excs] == ["CAL_NOT_VERIFIED"]


def test_calibration_verified_with_two_agreeing_written_dims():
    dims = [WrittenDimension(2500, pt(2497.7), "text"), WrittenDimension(2750, pt(2747.4), "text")]
    cal, excs = calibrate("1:100 @A1", A1_PT, written=dims)
    assert cal.status is Status.VERIFIED
    assert excs == []
    assert cal.to_mm(pt(2500)) == pytest.approx(2500)


def test_one_written_dim_is_not_enough():
    cal, _ = calibrate("1:100 @A1", A1_PT, written=[WrittenDimension(2500, pt(2500), "text")])
    assert cal.status is Status.PROVISIONAL


def test_conflict_is_unresolved_and_blocks_measurement():
    dims = [WrittenDimension(2500, pt(2500), "text"), WrittenDimension(2750, pt(2750), "text"),
            WrittenDimension(1000, pt(2000), "operator", "wrong scale view")]
    cal, excs = calibrate("1:100 @A1", A1_PT, written=dims)
    assert cal.status is Status.UNRESOLVED
    assert cal.mm_per_pt is None
    with pytest.raises(ValueError):
        cal.to_mm(10)
    assert [e.code for e in excs] == ["CAL_WRITTEN_CONFLICT"]


def test_wrong_paper_size_is_unresolved():
    a3 = (420 / PT_TO_MM, 297 / PT_TO_MM)
    cal, excs = calibrate("1:100 @A1", a3)
    assert cal.status is Status.UNRESOLVED
    assert "CAL_SHEET_SIZE" in [e.code for e in excs]


@pytest.mark.parametrize("text,code", [("N.T.S. @A1", "CAL_NTS"), ("AS SHOWN @A1", "CAL_AS_SHOWN"),
                                       ("A1 1:50, 1:100", "CAL_MULTIPLE"), ("A1", "CAL_MISSING"),
                                       ("??", "CAL_UNREADABLE")])
def test_unusable_scales_are_unresolved(text, code):
    cal, excs = calibrate(text, A1_PT)
    assert cal.status is Status.UNRESOLVED and cal.mm_per_pt is None
    assert [e.code for e in excs] == [code]


def test_print_ruler_true_size():
    spans, segs = ruler_geometry()
    r = find_print_ruler(spans, segs)
    assert r.passed
    assert r.evidence["factor"] == pytest.approx(1.0, abs=1e-6)


def test_print_ruler_detects_reduced_print():
    spans, segs = ruler_geometry(pt_per_mm=0.5 * 72 / 25.4)
    r = find_print_ruler(spans, segs)
    assert not r.passed
    assert r.evidence["factor"] == pytest.approx(0.5, abs=1e-6)
    cal, excs = calibrate("1:100 @A1", A1_PT, ruler=r)
    assert cal.status is Status.UNRESOLVED
    assert "CAL_RULER" in [e.code for e in excs]


def test_print_ruler_absent():
    r = find_print_ruler([], [])
    assert not r.passed
    cal, excs = calibrate("1:100 @A1", A1_PT, ruler=r)
    assert cal.status is Status.PROVISIONAL      # missing ruler is not a conflict
    assert "CAL_RULER_NOT_FOUND" in [e.code for e in excs]
