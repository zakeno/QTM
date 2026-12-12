"""Phase 1 workbench: the element record (track 0), quantities, export, and picking on Casula.

Each test is named after the acceptance test (AT) in the signed-off phase 1 spec it protects."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path

import pytest

from qtm.wb.job import Job
from qtm.wb.quantities import element_quantities


def _el(type_, **fields):
    return {"id": 1, "type": type_, "fields": {k: {"value": v, "status": "Verified"} for k, v in fields.items()}}


def _typed(role, w, h=0.0, n=1, label=""):
    return {"role": role, "kind": "typed", "area_m2": w * h if role == "opening" else None, "length_m": w if role == "length" else None,
            "perimeter_m": None, "count": n, "status": "Verified", "label": label, "dims": f"{w:.3f} x {h:.3f} m"}


# ---------- track 0: the element record ----------
def test_at10_2_undo_redo_ten_steps_gives_the_same_list(tmp_path):
    job = Job(tmp_path / "job.sqlite")
    for i in range(6):
        with job.change(f"new wall W{i}") as c:
            eid = c.insert("elements", name=f"W{i}", type="wall", fields_json="{}", created_at="t", updated_at="t")
            c.insert("element_groups", element_id=eid, group_id=1)
    for i in range(4):
        with job.change(f"rename W{i}") as c:
            c.update("elements", i + 1, name=f"W{i}-GF")
    before = (job.rows("elements"), job.rows("element_groups"))
    for _ in range(10):
        assert job.undo()
    assert job.rows("elements") == []
    for _ in range(10):
        assert job.redo()
    assert (job.rows("elements"), job.rows("element_groups")) == before
    assert job.undo() and job.can()["redo"]


def test_at10_1_work_is_on_disk_after_every_change(tmp_path):
    job = Job(tmp_path / "job.sqlite")
    with job.change("new slab S1") as c:
        c.insert("elements", name="S1", type="slab", fields_json="{}", created_at="t", updated_at="t")
    again = Job(tmp_path / "job.sqlite")          # as if the app was quit and opened again
    assert [e["name"] for e in again.rows("elements")] == ["S1"]
    assert [h["action"] for h in again.history()] == ["new slab S1"]


def test_a_new_change_after_undo_drops_the_redo(tmp_path):
    job = Job(tmp_path / "job.sqlite")
    for n in ("A", "B"):
        with job.change(f"new {n}") as c:
            c.insert("elements", name=n, type="wall", fields_json="{}", created_at="t", updated_at="t")
    job.undo()
    with job.change("new C") as c:
        c.insert("elements", name="C", type="wall", fields_json="{}", created_at="t", updated_at="t")
    assert job.can()["redo"] is None
    assert [e["name"] for e in job.rows("elements")] == ["A", "C"]


def test_a_failed_change_leaves_nothing_behind(tmp_path):
    job = Job(tmp_path / "job.sqlite")
    with pytest.raises(KeyError):
        with job.change("bad") as c:
            c.insert("elements", name="X", type="wall", fields_json="{}", created_at="t", updated_at="t")
            c.update("elements", 999, name="nope")
    assert job.rows("elements") == [] and job.history() == []


# ---------- F6 quantities ----------
def test_at6_1_wall_with_a_door_shows_the_sum():
    el = _el("wall", thickness_mm=200, height_m=3.0, grade="N40")
    ms = [_typed("length", 2.10), _typed("opening", 1.20, 2.20, label="door")]
    c = element_quantities(el, ms, {"deduct_openings_over_m2": (0.5, "Verified")})
    pour = [l for l in c.lines if l["package"] == "Pour"]
    assert [round(l["qty"], 4) for l in pour] == [1.26, -0.528]
    assert round(sum(l["qty"] for l in pour), 4) == 0.732


def test_openings_wait_for_the_project_rule():
    el = _el("wall", thickness_mm=200, height_m=3.0, grade="N40")
    c = element_quantities(el, [_typed("length", 2.10), _typed("opening", 1.2, 2.2)], {})
    assert any("opening deduction rule" in i for i in c.issues)


def test_small_openings_are_not_deducted_by_the_rule():
    el = _el("wall", thickness_mm=200, height_m=3.0, grade="N40")
    c = element_quantities(el, [_typed("length", 2.10), _typed("opening", 0.3, 0.3)], {"deduct_openings_over_m2": (0.5, "Verified"),
                                                                                       "formwork_deducts_openings": (False, "Verified")})
    assert round(c.total("Pour", "m3"), 4) == 1.26


def test_slab_area_thickness_soffit_and_edges():
    el = _el("slab", thickness_mm=230, grade="N40")
    m = {"role": "plan", "kind": "area", "area_m2": 10.0, "perimeter_m": 13.0, "length_m": None, "count": None, "status": "Verified"}
    c = element_quantities(el, [m], {})
    assert round(c.total("Pour", "m3"), 4) == 2.3
    assert round(c.total("Form", "m2"), 4) == round(10.0 + 13.0 * 0.23, 4)


def test_counted_columns_multiply_the_typical_outline():
    el = _el("column", height_m=3.0, grade="N40")
    plan = {"role": "plan", "kind": "area", "area_m2": 0.16, "perimeter_m": 1.6, "length_m": None, "count": None, "status": "Verified"}
    cnt = {"role": "count", "kind": "count", "area_m2": None, "perimeter_m": None, "length_m": None, "count": 5, "status": "Verified"}
    c = element_quantities(el, [plan, cnt], {})
    assert round(c.total("Pour", "m3"), 4) == round(0.16 * 3 * 5, 4)


def test_pile_volume():
    c = element_quantities(_el("pile", diameter_mm=600, length_m=7.5, grade="N40", number=71), [], {})
    assert math.isclose(c.total("Pour", "m3"), 71 * math.pi * 0.09 * 7.5, rel_tol=1e-9)


# ---------- the Casula drawings ----------
SAMPLE_DIR = Path(os.environ.get("QTM_SAMPLE_DIR", "/nonexistent"))
STRUCT = next(iter(sorted(SAMPLE_DIR.glob("SH25553*.pdf"))), None) if SAMPLE_DIR.exists() else None
needs_sample = pytest.mark.skipif(STRUCT is None, reason="set QTM_SAMPLE_DIR to run sample tests")


@pytest.fixture(scope="module")
def wb(tmp_path_factory):
    from qtm.wb.core import Workbench
    d = tmp_path_factory.mktemp("wb")
    w = Workbench(d / "work", d / "reg.sqlite", [{"path": str(STRUCT), "role": "structural"}],
                  Path(__file__).resolve().parents[1] / "alphabets" / "stronghold_romans.json")
    w.start()
    assert w.loading == ""
    return w


def _sid(wb, number):
    return next(s["id"] for s in wb.sheet_list() if s["number"] == number)


@pytest.mark.sample
@needs_sample
def test_at1_2_search_s60_finds_the_eight_slab_plans(wb):
    assert [s["number"] for s in wb.sheet_list() if "s6.0" in s["number"].lower()] == [f"S6.0{i}" for i in range(1, 9)]


@pytest.mark.sample
@needs_sample
def test_at2_1_a_click_on_the_core_wall_takes_the_whole_fill(wb):
    sid = _sid(wb, "S6.02")
    hit = wb.sheets.pick(sid, 681, 770, 2)
    assert hit["what"] == "fill" and hit["pieces"] == 8
    assert len(hit["rings"]) == 1 and len(hit["rings"][0]["holes"]) == 1       # a ring round the shaft
    one = wb.sheets.pick(sid, 681, 770, 2, single=True)
    assert len(one["rings"][0]["outer"]) == 4


@pytest.mark.sample
@needs_sample
def test_at2_3_select_similar_leaves_out_the_legend_and_title_block(wb):
    sid = _sid(wb, "S6.02")
    hit = wb.sheets.pick(sid, 681, 770, 2)
    sim = wb.sheets.similar(sid, hit["style"])
    w = wb.sheets.sheet(sid)["width_pt"]
    assert sim["left_out"] == {"title block": 14, "legend": 2}
    assert all(r["bbox"][0] < 0.85 * w for r in sim["regions"])


@pytest.mark.sample
@needs_sample
def test_at3_1_name_type_and_thickness_are_proposed(wb):
    sid = _sid(wb, "S6.02")
    hit = wb.sheets.pick(sid, 681, 770, 2)
    sug = wb.suggest(sid, hit["bbox"], at=(714, 736), rings=hit["rings"])
    assert sug["name"]["value"] == "CW1" and sug["type"]["value"] == "wall"
    assert sug["thickness_mm"]["value"] == 200 and sug["level"]["value"] == "Level 1"


@pytest.mark.sample
@needs_sample
def test_at4_1_and_at8_1_line_against_the_written_dimension(wb):
    sid = _sid(wb, "S6.02")
    a = wb.sheets.snap(sid, 684.8, 739.0, 3)
    b = wb.sheets.snap(sid, 743.9, 739.0, 3)
    r = wb.create_element({"name": "CW1 face", "type": "wall", "fields": {"height_m": 3, "grade": "N40", "thickness_mm": 200},
                           "measurement": {"kind": "line", "sheet_id": sid, "points": [a, b], "written_mm": 2100}})
    e = next(x for x in wb.elements() if x["id"] == r["id"])
    m = e["measurements"][0]
    assert abs(m["length_m"] * 1000 - 2100) <= 2 and m["check"]["ok"]
    r2 = wb.create_element({"name": "CW1 wrong", "type": "wall", "fields": {"height_m": 3, "grade": "N40", "thickness_mm": 200},
                            "measurement": {"kind": "line", "sheet_id": sid, "points": [a, b], "written_mm": 2150}})
    e2 = next(x for x in wb.elements() if x["id"] == r2["id"])
    assert any("conflict" in t for t in e2["todo"])
    wb.answer_conflict(e2["measurements"][0]["id"], "written")
    e2 = next(x for x in wb.elements() if x["id"] == r2["id"])
    assert e2["measurements"][0]["length_m"] == 2.15 and not any("conflict" in t for t in e2["todo"])
    assert wb.job.rows("answers")[-1]["answer"] == "written"


@pytest.mark.sample
@needs_sample
def test_at4_4_a_second_click_on_the_same_column_is_refused(wb):
    sid = _sid(wb, "S6.02")
    r = wb.create_element({"name": "Cols", "type": "column", "fields": {"height_m": 3, "grade": "N40", "width_mm": 400, "depth_mm": 400}})
    wb.add_count_point(r["id"], sid, 747, 510)
    wb.add_count_point(r["id"], sid, 894, 620)
    with pytest.raises(ValueError, match="already counted"):
        wb.add_count_point(r["id"], sid, 747.5, 512)       # same column fill, another spot
    e = next(x for x in wb.elements() if x["id"] == r["id"])
    assert e["measurements"][0]["count"] == 2


@pytest.mark.sample
@needs_sample
def test_at4_4_snapping_skips_the_letters_of_a_tag(wb):
    assert wb.sheets.snap(_sid(wb, "S6.02"), 708, 745, 3)["kind"] is None     # inside the "CW1" tag


@pytest.mark.sample
@needs_sample
def test_at9_1_export_totals_match_the_app(wb, tmp_path):
    from openpyxl import load_workbook
    from qtm.wb.export import export
    st = wb.state()
    path = export(st, "test", tmp_path / "t.xlsx", [])
    xl = load_workbook(path)
    det = xl["Detail"]
    rows = list(det.iter_rows(min_row=2, values_only=True))
    for pkg, unit in (("Pour", "m3"), ("Form", "m2")):
        for status in ("Verified", "Provisional", "Unresolved"):
            s = sum(r[8] for r in rows if r[5] == pkg and r[7] == unit and r[9] == status)
            assert round(s, 4) == round(st["totals"][pkg][status], 4)
    assert "BOQ" in xl.sheetnames and "Reo Detail" in xl.sheetnames and "Questions" in xl.sheetnames


# ---------------- track B: measure it for me (F5) ----------------
@pytest.mark.sample
@needs_sample
def test_at5_3_trace_finds_the_outline_in_under_half_a_second(wb):
    import time
    sid = _sid(wb, "S6.02")
    wb.sheets.index(sid)
    t = time.time()
    r = wb.sheets.trace(sid, 681, 770)
    assert r["ok"] and time.time() - t < 0.5


@pytest.mark.sample
@needs_sample
def test_at5_2_and_at6_0_core_splits_into_four_named_walls_that_add_up(wb):
    sid = _sid(wb, "S6.02")
    d = wb.split_core(sid, 681, 770)
    assert {w["name"] for w in d["walls"]} == {"CW1", "CW2", "CW3", "CW4"}
    assert d["closes"] and abs(d["sum_m2"] - d["region_m2"]) < 1e-3 * d["region_m2"]
    assert all(abs(w["thickness_mm"] - 200) <= 5 for w in d["walls"])
    assert sorted(d["inner_mm"]) == pytest.approx([2100, 2350], abs=5)
    # AT6.0: give a corner to the other wall: the area moves, the total stays
    owners = dict(d["owners"])
    owners["top-left"] = "top" if owners["top-left"] == "left" else "left"
    e = wb.split_core(sid, 681, 770, owners)
    assert e["closes"] and e["sum_m2"] == pytest.approx(d["sum_m2"], rel=1e-6)
    top = lambda x: next(w for w in x["walls"] if w["face"] == "top")["length_mm"]
    assert abs(top(e) - top(d)) == pytest.approx(199, abs=2)


@pytest.mark.sample
@needs_sample
def test_at5_4_traced_walls_stay_provisional_and_junctions_are_not_formed(wb):
    sid = _sid(wb, "S6.02")
    before = {e["id"] for e in wb.elements()}
    r = wb.make_walls({"sid": sid, "x": 681, "y": 770, "level": "Level 1", "fields": {"height_m": "3.2", "grade": "40 MPa"}})
    new = [e for e in wb.elements() if e["id"] in r["ids"] and e["id"] not in before]
    assert len(new) == 4 and all(e["status"] != "Verified" for e in new)
    cw1 = next(e for e in new if e["name"] == "CW1")
    form = next(l for l in cw1["lines"] if l["package"] == "Form")
    assert "where it meets other walls" in form["sum"]
    for i in r["ids"]:
        wb.delete_element(i)


@pytest.mark.sample
@needs_sample
def test_at5_6_similar_shapes_leave_out_tag_bubbles(wb):
    sid = _sid(wb, "S6.02")
    r = wb.sheets.trace(sid, 604, 884)            # inside a tag hexagon
    s = wb.sheets.similar_shapes(sid, r["rings"])
    assert s["left_out"].get("labels (tag circles and hexagons)", 0) >= 1
