import math

import pytest

from qtm.takeoff_measure import Snapper, arc_through, area, length, measure


def P(x, y, via=None):
    d = {"x": x, "y": y}
    if via:
        d["via"] = {"x": via[0], "y": via[1]}
    return d


def test_straight_polyline_with_angles():
    pts = [P(0, 0), P(30, 40), P(30, 0), P(100, 0)]
    assert length(pts) == pytest.approx(50 + 40 + 70)


def test_three_point_arc_is_exact_both_ways_round():
    # a semicircle of radius 10 from (-10,0) to (10,0), through the top and through the bottom
    for mid in ((0, -10), (0, 10)):
        assert length([P(-10, 0), P(10, 0, via=mid)]) == pytest.approx(math.pi * 10, rel=1e-12)
    # a quarter arc
    assert length([P(10, 0), P(0, 10, via=(10 / 2 ** .5, 10 / 2 ** .5))]) == pytest.approx(math.pi * 5, rel=1e-12)
    # a minor arc vs the major arc through a point on the other side
    minor = length([P(10, 0), P(0, 10, via=(10 / 2 ** .5, 10 / 2 ** .5))])
    major = length([P(10, 0), P(0, 10, via=(-10, 0))])
    assert major == pytest.approx(3 * minor, rel=1e-12)


def test_collinear_via_is_a_straight_line():
    assert arc_through((0, 0), (5, 0), (10, 0)) is None
    assert length([P(0, 0), P(10, 0, via=(5, 0))]) == pytest.approx(10)


def test_area_of_polygon_circle_and_cut_out():
    sq = [P(0, 0), P(100, 0), P(100, 50), P(0, 50)]
    assert area(sq) == pytest.approx(5000)
    assert area(list(reversed(sq))) == pytest.approx(5000)      # either direction
    circle = [P(-10, 0), P(10, 0, via=(0, -10)), P(-10, 0, via=(0, 10))]
    assert area(circle) == pytest.approx(math.pi * 100, rel=1e-5)
    # a 10 x 4 slab with a half-round end of radius 2, less a 1 x 1 hole
    slab = [P(0, 0), P(10, 0), P(10, 4, via=(12, 2)), P(0, 4)]
    hole = [P(2, 1), P(3, 1), P(3, 2), P(2, 2)]
    assert area(slab, [hole]) == pytest.approx(40 + math.pi * 2 ** 2 / 2 - 1, rel=1e-5)


def test_measure_uses_the_sheet_scale():
    k = 1 / 72 * 25.4 * 100          # 1:100: mm per pt
    one_m = 1000 / k                 # 1 m in points
    m = measure("line", "S6.01", "3", [P(0, 0), P(0, 3 * one_m)], [], k, "Verified")
    assert m.length_m == pytest.approx(3.0)
    a = measure("area", "S6.01", "3", [P(0, 0), P(2 * one_m, 0), P(2 * one_m, one_m), P(0, one_m)],
                [[P(0, 0), P(.5 * one_m, 0), P(.5 * one_m, .5 * one_m), P(0, .5 * one_m)]], k, "Verified")
    assert a.area_m2 == pytest.approx(2 - .25)
    assert a.perimeter_m == pytest.approx(6 + 2)
    assert "less 1 cut-out" in a.describe()
    assert measure("line", "S6.01", "3", [P(0, 0), P(1, 1)], [], None, "Unresolved").length_m is None
    with pytest.raises(ValueError):
        measure("area", "S6.01", "3", [P(0, 0), P(1, 1)], [], k, "Verified")


class _It:
    def __init__(self, op, points):
        self.op, self.points = op, points


class _Path:
    def __init__(self, *items):
        self.items = items


def test_snap_prefers_corners_then_edges():
    s = Snapper([_Path(_It("re", ((10, 10), (50, 10), (50, 30), (10, 30)))), _Path(_It("l", ((0, 100), (400, 100))))])
    assert s.snap(11, 11.5, 3) == (10, 10, "corner")
    assert s.snap(30, 11, 3) == (30, 10, "middle")
    assert s.snap(20, 11, 3) == (20, 10, "edge")
    assert s.snap(250, 98, 3) == (250, 100, "edge")
    assert s.snap(30, 20, 3) is None


def test_snap_ignores_the_letters_of_words():
    class _P(_Path):
        def __init__(self, kind, *items):
            super().__init__(*items)
            self.kind = kind
            xs = [x for it in items for x, _ in it.points]
            ys = [y for it in items for _, y in it.points]
            self.bbox = (min(xs), min(ys), max(xs), max(ys))
    wall = _P("f", _It("re", ((0, 0), (100, 0), (100, 6), (0, 6))))
    letter = _P("s", _It("l", ((40, 8), (40, 12))), _It("l", ((40, 12), (43, 12))))
    s = Snapper([wall, letter], text_boxes=[(39, 7.5, 50, 12.5)])
    assert s.snap(40.5, 8.5, 3) == (40.5, 6, "edge")
    assert Snapper([wall, letter]).snap(40.5, 8.5, 3)[2] == "corner"


def test_snap_to_the_middle_of_a_wall_end():
    s = Snapper([_Path(_It("re", ((0, 0), (51, 0), (51, 5.67), (0, 5.67))))])
    assert s.snap(51.4, 2.9, 3) == (51, 2.835, "middle")


def test_snap_ignores_hatch_dots():
    class _P(_Path):
        def __init__(self, *items):
            super().__init__(*items)
            xs = [x for it in items for x, _ in it.points]
            ys = [y for it in items for _, y in it.points]
            self.bbox = (min(xs), min(ys), max(xs), max(ys))
    wall = _P(_It("re", ((0, 0), (100, 0), (100, 6), (0, 6))))
    dot = _P(_It("re", ((1.0, 1.0), (1.4, 1.0), (1.4, 1.4), (1.0, 1.4))))
    assert Snapper([wall, dot]).snap(1.1, 1.1, 3) == (0, 0, "corner")
