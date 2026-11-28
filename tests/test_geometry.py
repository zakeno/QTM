import pytest

from qtm.geometry import fill_region, measure_core, path_polygons, region_around
from qtm.pdf_source import PathItem, VectorPath

G = (0.8, 0.8, 0.8)


def tri_rect(seq, x0, y0, x1, y1, color=G):
    """A filled rectangle drawn the way the CAD export does it: two triangles in one path."""
    items = [PathItem("l", ((x1, y0), (x0, y0))), PathItem("l", ((x0, y0), (x1, y1))),
             PathItem("l", ((x1, y1), (x1, y0))), PathItem("l", ((x0, y0), (x1, y1))),
             PathItem("l", ((x1, y1), (x0, y1))), PathItem("l", ((x0, y1), (x0, y0)))]
    return VectorPath(seq, "fs", None, color, 0.0, None, (x0, y0, x1, y1), tuple(items))


def core_paths(t=2.0, tail=None, ext=None):
    # shaft 21 x 23.5 pt with walls t thick, split into several fills like the drawings
    p = [tri_rect(0, 0, 0, 25, t), tri_rect(1, 0, t, t, t + 23.5), tri_rect(2, 25 - t, t, 25, t + 23.5),
         tri_rect(3, 0, t + 23.5, 10, 2 * t + 23.5), tri_rect(4, 10, t + 23.5, 25, 2 * t + 23.5)]
    if tail:
        p.append(tri_rect(5, 25, t + 23.5, 25 + tail, 2 * t + 23.5))
    if ext:
        p.append(tri_rect(6, 25, 0, 25 + ext, t))
    return p


def test_triangulated_rectangle_is_rebuilt_whole():
    polys = path_polygons(tri_rect(0, 0, 0, 10, 2))
    assert sum(q.area for q in polys) == pytest.approx(20)


def test_measure_plain_core():
    reg = fill_region(core_paths(), G)
    core = region_around(reg, (12.5, 13.75))
    m = measure_core(core, (12.5, 13.75))
    assert (m.inner_w, m.inner_h) == (pytest.approx(21), pytest.approx(23.5))
    assert (m.outer_w, m.outer_h) == (pytest.approx(25), pytest.approx(27.5))
    assert all(v == pytest.approx(2, abs=1e-3) for v in m.thickness_pt.values())
    assert m.extras == []
    assert m.area_pt2 == pytest.approx(25 * 27.5 - 21 * 23.5, rel=1e-4)


def test_tail_and_extension_are_found_on_their_faces():
    reg = fill_region(core_paths(tail=18, ext=6.5), G)
    m = measure_core(region_around(reg, (12.5, 13.75)), (12.5, 13.75))
    got = sorted((e.face, round(e.length_pt, 3), round(e.thickness_pt, 3)) for e in m.extras)
    assert got == [("bottom", 18.0, 2.0), ("top", 6.5, 2.0)]


def test_other_colours_and_seed_outside_are_ignored():
    paths = core_paths() + [tri_rect(9, 100, 100, 120, 102, color=(0, 0, 0))]
    reg = fill_region(paths, G)
    assert region_around(reg, (500, 500)) is None
    assert reg.bounds[2] == pytest.approx(25)


def test_crossed_boxes_and_level_matching():
    from qtm.geometry import crossed_boxes, level_lines, match_levels
    from qtm.pdf_source import PT_TO_MM, Segment
    k = 100 * PT_TO_MM                       # 1:100, mm per pt
    gf, l1, l2 = 900.0, 900 - 3200 / k, 900 - 6200 / k
    segs = [Segment(0, y, 2000, y) for y in (gf, l1, l2)]
    segs += [Segment(0, 40, 2000, 40)]       # sheet border: must not confuse matching
    w, h = 1200 / k, 2200 / k
    for y in (gf, l1):                       # a door on GF and L1
        segs += [Segment(100, y - h, 100 + w, y), Segment(100, y, 100 + w, y - h)]
    segs += [Segment(300, 500, 310, 510)]    # single diagonal: not a box
    boxes = crossed_boxes(segs)
    assert len(boxes) == 2 and all(b.w * k == pytest.approx(1200) for b in boxes)
    lines = level_lines(segs, 1500)
    at = match_levels(lines, [("gf", 45.155), ("l1", 48.355), ("l2", 51.355)], k)
    assert at == {"gf": pytest.approx(gf, abs=0.01), "l1": pytest.approx(l1, abs=0.01), "l2": pytest.approx(l2, abs=0.01)}
    assert match_levels(lines, [("gf", 45.155), ("l1", 49.0)], k) is None
