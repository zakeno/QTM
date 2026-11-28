import pytest

from qtm.quantities.walls import Lift, Opening, Value, WallPiece, plan_area, plan_area_check, totals, wall_concrete
from qtm.status import Status
from qtm.trial import evaluate

V, P, U = Status.VERIFIED, Status.PROVISIONAL, Status.UNRESOLVED


def val(x, st=V, src="test"):
    return Value(x, "m", st, src)


T = val(0.2)
CORE = [WallPiece("CW1", val(2.5), T), WallPiece("CW2", val(2.5), T),
        WallPiece("CW3", val(2.35), T), WallPiece("CW4", val(2.35), T)]


def test_plan_area_counts_corners_once():
    area, st = plan_area(CORE)
    assert area == pytest.approx(2.5 * 2.75 - 2.1 * 2.35)
    assert st is V
    assert plan_area_check(CORE, (2.5, 2.75), (2.1, 2.35)) is None


def test_plan_area_check_catches_double_counted_corners():
    bad = [WallPiece("CW3", val(2.75), T) if p.mark == "CW3" else p for p in CORE]
    assert plan_area_check(bad, (2.5, 2.75), (2.1, 2.35)).code == "QTY_PLAN_AREA_MISMATCH"


def test_lift_volume_and_opening_deduction():
    lifts = [Lift("GF", val(45.155), val(48.355), "N50", P)]
    ops = [Opening("CW2", "GF", val(1.05), val(2.205), Value(2, "No.", V, "t"))]
    res, excs = wall_concrete(CORE, lifts, ops, T)
    assert excs == []
    assert [x.wall for x in res] == ["CW1", "CW2", "CW3", "CW4"]
    r = res[1]
    assert r.height_m == pytest.approx(3.2)
    assert r.gross_m3 == pytest.approx(0.5 * 3.2)
    assert r.openings_m3 == pytest.approx(2 * 1.05 * 2.205 * 0.2)
    assert r.net_m3 == pytest.approx(r.gross_m3 - r.openings_m3)
    assert r.status is V                       # grade status does not weaken the volume
    assert r.grade_status is P


def test_status_is_weakest_input_and_totals_separate():
    lifts = [Lift("A", val(0), val(3)), Lift("B", val(3), val(6, P)), Lift("C", val(6), val(7, U))]
    res, _ = wall_concrete(CORE, lifts, [], T)
    assert [r.status for r in res if r.wall == "CW1"] == [V, P, U]
    t = totals(res)
    assert t["Verified"] == pytest.approx(1.94 * 3)
    assert t["Provisional"] == pytest.approx(1.94 * 3)
    assert t["Unresolved"] == pytest.approx(1.94 * 1)


def test_bad_geometry_is_reported():
    lifts = [Lift("A", val(3), val(3)), Lift("B", val(3), val(4))]
    ops = [Opening("CW2", "B", val(1), val(2.2), Value(1, "No.", V, "t")),
           Opening("CW2", "Z", val(1), val(2), Value(1, "No.", V, "t"))]
    _, excs = wall_concrete(CORE, lifts, ops, T)
    assert {e.code for e in excs} == {"QTY_NEGATIVE_HEIGHT", "QTY_OPENING_TALLER_THAN_LIFT", "QTY_OPENING_NO_LIFT"}


def test_tails_and_extensions_only_in_their_lifts():
    tail = WallPiece("CW2", val(1.78), T, frozenset({"A"}), "tail")
    lifts = [Lift("A", val(0), val(1)), Lift("B", val(1), val(2))]
    res, _ = wall_concrete(CORE + [tail], lifts, [], T)
    cw2 = {r.lift: r.net_m3 for r in res if r.wall == "CW2"}
    assert cw2["A"] == pytest.approx((2.5 + 1.78) * 0.2)
    assert cw2["B"] == pytest.approx(2.5 * 0.2)
    assert plan_area_check(CORE + [tail], (2.5, 2.75), (2.1, 2.35)) is None   # tails are not core


def test_evaluate_expression_status():
    vals = {"a": val(2.1), "b": val(0.2, P)}
    r = evaluate("a + 2*b", vals)
    assert r.value == pytest.approx(2.5) and r.status is P
    with pytest.raises(ValueError):
        evaluate("__import__('os')", vals)
