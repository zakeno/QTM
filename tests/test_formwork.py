import pytest

from qtm.quantities.formwork import Face, FormLift, Rules, totals, wall_formwork
from qtm.quantities.walls import Opening, Value
from qtm.status import Status

V = lambda x, st=Status.VERIFIED: Value(x, "m", st, "test")
YES, NO = V(1.0), V(0.0)


def rules(shaft=YES, deduct=YES, reveals=YES, pit=YES):
    return Rules(shaft, deduct, reveals, pit)


# one wall, 2.0 shaft face and 2.4 outer face; lifts 3.0 floor to floor under a 0.2 slab
FACES = [Face("W", "shaft", V(2.0)), Face("W", "outer", V(2.4))]
LIFTS = [FormLift("PIT", V(1.2), V(1.0)), FormLift("L1", V(3.0), V(2.8))]
DOOR = [Opening("W", "L1", V(1.0), V(2.0), V(1))]


def by_lift(res):
    return {r.lift: r for r in res}


def test_faces_and_heights_per_convention():
    res, excs = wall_formwork(FACES, LIFTS, [], V(0.2), rules(), "to_soffit")
    r = by_lift(res)["L1"]
    assert not excs
    assert r.shaft_m2 == pytest.approx(2.0 * 3.0)        # shaft face floor to floor
    assert r.outer_m2 == pytest.approx(2.4 * 2.8)        # outer face to the soffit
    res, _ = wall_formwork(FACES, LIFTS, [], V(0.2), rules(shaft=NO), "to_soffit")
    assert by_lift(res)["L1"].shaft_m2 == pytest.approx(2.0 * 2.8)
    res, _ = wall_formwork(FACES, LIFTS, [], V(0.2), rules(), "full_height")
    assert by_lift(res)["L1"].outer_m2 == pytest.approx(2.4 * 3.0)


def test_openings_and_reveals():
    res, _ = wall_formwork(FACES, LIFTS, DOOR, V(0.2), rules(), "to_soffit")
    r = by_lift(res)["L1"]
    assert r.openings_m2 == pytest.approx(2 * 1.0 * 2.0)                 # off both faces
    assert r.reveals_m2 == pytest.approx((2 * 2.0 + 1.0) * 0.2)          # jambs + head
    assert r.net_m2 == pytest.approx(2.0 * 3.0 + 2.4 * 2.8 - 4.0 + 1.0)
    res, _ = wall_formwork(FACES, LIFTS, DOOR, V(0.2), rules(deduct=NO, reveals=NO), "to_soffit")
    assert (by_lift(res)["L1"].openings_m2, by_lift(res)["L1"].reveals_m2) == (0.0, 0.0)


def test_pit_outside_poured_against_ground():
    res, _ = wall_formwork(FACES, LIFTS, [], V(0.2), rules(pit=NO), "to_soffit")
    r = by_lift(res)["PIT"]
    assert (r.outer_m2, r.shaft_m2) == (0.0, pytest.approx(2.0 * 1.2))


def test_tail_faces_ends_and_abutment():
    faces = FACES + [Face("T", "outer", V(1.8), frozenset({"L1"}), 2), Face("T", "end", V(0.2), frozenset({"L1"})),
                     Face("W", "outer", V(0.2), frozenset({"L1"}), -1)]
    res, _ = wall_formwork(faces, LIFTS, [], V(0.2), rules(), "to_soffit")
    got = {(r.wall, r.lift): r for r in res}
    assert got[("T", "L1")].outer_m2 == pytest.approx(2 * 1.8 * 2.8)
    assert got[("T", "L1")].ends_m2 == pytest.approx(0.2 * 2.8)
    assert got[("W", "L1")].outer_m2 == pytest.approx((2.4 - 0.2) * 2.8)
    assert ("T", "PIT") not in got


def test_status_takes_the_rules_and_rejects_non_flags():
    res, excs = wall_formwork(FACES, LIFTS, [], V(0.2), rules(pit=V(1.0, Status.PROVISIONAL)), "to_soffit")
    assert {r.status for r in res} == {Status.PROVISIONAL}
    assert totals(res)["Verified"] == 0.0
    _, excs = wall_formwork(FACES, LIFTS, [], V(0.2), rules(reveals=V(2.0)), "to_soffit")
    assert [e.code for e in excs] == ["FW_RULE_NOT_YES_NO"]
