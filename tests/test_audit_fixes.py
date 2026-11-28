"""Regression tests for the high findings of the 2026-11-29 code audit (H1-H5)."""
import json

import pytest

from helpers import stronghold_spans, write_rotated_sheet
from qtm import store
from qtm.exception_register import QtmException, Severity
from qtm.ingest import ingest
from qtm.pdf_source import DocumentChanged, open_verified, sha256_file
from qtm.quantities.walls import Lift, Opening, Value, WallPiece, apply_errors, totals, wall_concrete
from qtm.status import Status
from qtm.trial import load_values, record_answer, text_matches_value

V = lambda x: Value(x, "m", Status.VERIFIED, "test")


# ---------------------------------------------------------------- H1

def test_h1_negative_height_is_not_verified():
    res, excs = wall_concrete([WallPiece("W", V(2.0), V(0.2))], [Lift("L", V(10.0), V(9.0))], [], V(0.2))
    assert res[0].status is Status.VERIFIED                 # before errors are applied
    apply_errors(res, excs)
    assert res[0].status is Status.UNRESOLVED and res[0].issues == ["QTY_NEGATIVE_HEIGHT"]
    assert totals(res)["Verified"] == 0.0


def test_h1_errors_pick_their_wall_and_lift_only():
    pieces = [WallPiece("A", V(2.0), V(0.2)), WallPiece("B", V(2.0), V(0.2))]
    lifts = [Lift("L1", V(0.0), V(3.0)), Lift("L2", V(3.0), V(6.0))]
    tall = Opening("A", "L1", V(1.0), V(3.5), V(1))
    res, excs = wall_concrete(pieces, lifts, [tall], V(0.2))
    apply_errors(res, excs)
    status = {(r.wall, r.lift): r.status for r in res}
    assert status == {("A", "L1"): Status.UNRESOLVED, ("B", "L1"): Status.VERIFIED,
                      ("A", "L2"): Status.VERIFIED, ("B", "L2"): Status.VERIFIED}


def test_h1_unknown_opening_wall_and_scope_all():
    res, excs = wall_concrete([WallPiece("A", V(2.0), V(0.2))], [Lift("L1", V(0.0), V(3.0))],
                              [Opening("Z", "L1", V(1.0), V(2.0), V(1))], V(0.2))
    apply_errors(res, excs)
    assert res[0].status is Status.UNRESOLVED and "QTY_OPENING_NO_WALL" in res[0].issues
    res, _ = wall_concrete([WallPiece("A", V(2.0), V(0.2))], [Lift("L1", V(0.0), V(3.0))], [], V(0.2))
    apply_errors(res, [QtmException("X", Severity.ERROR, "m", evidence={"scope": "all"})])
    assert res[0].status is Status.UNRESOLVED


def test_h1_warnings_and_unscoped_errors_do_not_downgrade():
    res, _ = wall_concrete([WallPiece("A", V(2.0), V(0.2))], [Lift("L1", V(0.0), V(3.0))], [], V(0.2))
    apply_errors(res, [QtmException("W", Severity.WARNING, "m", evidence={"wall": "A"}),
                       QtmException("E", Severity.ERROR, "input problem, carried by the input's own status")])
    assert res[0].status is Status.VERIFIED


# ---------------------------------------------------------------- H2

@pytest.mark.parametrize("text,value,unit,ok", [
    ("2,100", 2.1, "m", True), ("2,350", 2.35, "m", True), ("200", 0.2, "m", True), ("580", 0.58, "m", True),
    ("+45,155", 45.155, "m", True), ("RL+43,911", 43.911, "m", True),
    ("200", 0.25, "m", False), ("2,100", 2.4, "m", False), ("+45,155", 45.0, "m", False), ("INNER", 2.1, "m", False),
    ("N50", 0, "N50", None),
])
def test_h2_text_must_say_the_value(text, value, unit, ok):
    assert text_matches_value(text, value, unit) is ok


# ---------------------------------------------------------------- H4

def _package(tmp_path, name, rev, schedule):
    p = tmp_path / name
    write_rotated_sheet(p, stronghold_spans(rev=rev, schedule=schedule))
    return p


def test_h4_changed_file_is_refused(tmp_path):
    p = _package(tmp_path, "a.pdf", "2", ("1", "2"))
    sha = sha256_file(p)
    open_verified(p, sha)
    p.write_bytes(p.read_bytes() + b"\n%changed")
    with pytest.raises(DocumentChanged, match="changed since it was ingested"):
        open_verified(p, sha)
    with pytest.raises(DocumentChanged, match="cannot be read"):
        open_verified(tmp_path / "gone.pdf", sha)


def test_h4_newer_revision_supersedes(tmp_path):
    con = store.connect(tmp_path / "p.sqlite")
    ingest(con, _package(tmp_path, "old.pdf", "2", ("1", "2")), "structural")
    ingest(con, _package(tmp_path, "new.pdf", "3", ("1", "2", "3")), "structural")
    row = store.find_sheet(con, "S6.02")
    assert row["revision"] == "3"
    assert [r["revision"] for r in store.superseded(con, "S6.02")] == ["2"]


def test_h4_older_revision_ingested_later_is_ambiguous(tmp_path):
    con = store.connect(tmp_path / "p.sqlite")
    ingest(con, _package(tmp_path, "new.pdf", "3", ("1", "2", "3")), "structural")
    ingest(con, _package(tmp_path, "old.pdf", "2", ("1", "2")), "structural")
    with pytest.raises(LookupError, match="cannot tell which is current"):
        store.find_sheet(con, "S6.02")


def test_h4_compare_revisions():
    assert store.compare_revisions("3", "2") > 0
    assert store.compare_revisions("P1", "P2") < 0
    assert store.compare_revisions("C", "B") > 0
    assert store.compare_revisions("03", "3") == 0
    assert store.compare_revisions("3", "C") is None
    assert store.compare_revisions("", "2") is None


# ---------------------------------------------------------------- H3 and H5

def _trial(tmp_path, kind="operator", value=0.6):
    spec = {"values": {"slab": {"value": value, "unit": "m", "sheet": "S6.02", "kind": kind, "note": "typed"}}}
    p = tmp_path / "t.json"
    p.write_text(json.dumps(spec))
    return p, spec


def test_h5_typed_values_start_provisional(tmp_path):
    con = store.connect(tmp_path / "p.sqlite")
    ingest(con, _package(tmp_path, "a.pdf", "2", ("1", "2")), "structural")
    for kind in ("operator", "operator_confirmed"):
        _, spec = _trial(tmp_path, kind)
        values, excs = load_values(spec, con, {})
        assert values["slab"].status is Status.PROVISIONAL
        assert [e.code for e in excs] == ["TRIAL_INPUT_PROVISIONAL"]


def test_h3_answer_is_stamped_and_goes_stale_on_a_new_revision(tmp_path):
    from qtm.trial import load_answers
    con = store.connect(tmp_path / "p.sqlite")
    ingest(con, _package(tmp_path, "old.pdf", "2", ("1", "2")), "structural")
    p, spec = _trial(tmp_path)
    a = record_answer(p, con, "slab", 0.5, "per section")
    assert (a["sheet"], a["revision"], a["previous"]) == ("S6.02", "2", 0.6)
    values, excs = load_values(spec, con, load_answers(p))
    assert (values["slab"].value, values["slab"].status) == (0.5, Status.VERIFIED)
    assert not excs

    ingest(con, _package(tmp_path, "new.pdf", "3", ("1", "2", "3")), "structural")
    values, excs = load_values(spec, con, load_answers(p))
    assert (values["slab"].value, values["slab"].status) == (0.6, Status.UNRESOLVED)
    assert [e.code for e in excs] == ["ANSWER_STALE"]
    assert "rev 2 when you answered and is now rev 3" in excs[0].message


def test_h3_answer_goes_stale_when_the_trial_value_changes(tmp_path):
    from qtm.trial import load_answers
    con = store.connect(tmp_path / "p.sqlite")
    ingest(con, _package(tmp_path, "a.pdf", "2", ("1", "2")), "structural")
    p, _ = _trial(tmp_path, value=0.6)
    record_answer(p, con, "slab", 0.5)
    _, spec = _trial(tmp_path, value=0.7)          # someone edits the trial file afterwards
    values, excs = load_values(spec, con, load_answers(p))
    assert values["slab"].status is Status.UNRESOLVED and excs[0].code == "ANSWER_STALE"
    _, spec = _trial(tmp_path, value=0.5)          # ... but adopting the answer is fine
    values, excs = load_values(spec, con, load_answers(p))
    assert values["slab"].status is Status.VERIFIED and not excs


# ================================================================ medium findings

def test_m7_reingest_keeps_written_checks_and_resolutions(tmp_path):
    from qtm.ingest import check_written_dimension
    from qtm.pdf_source import PT_TO_MM
    from qtm.scale import WrittenDimension
    con = store.connect(tmp_path / "p.sqlite")
    pdf = _package(tmp_path, "a.pdf", "2", ("1", "2"))
    ingest(con, pdf, "structural")
    w = 2500 / 100 / PT_TO_MM
    check_written_dimension(con, "S6.02", WrittenDimension(2500, w, "operator", "core width"))
    check_written_dimension(con, "S6.02", WrittenDimension(2500, w, "operator", "core width again"))
    con.execute("UPDATE exceptions SET state='resolved', resolution='checked by hand' WHERE code='TB_CROSSCHECK_MISSING'")
    resolved_before = con.execute("SELECT COUNT(*) FROM exceptions WHERE state='resolved'").fetchone()[0]
    ingest(con, pdf, "structural")                        # same file again
    sheet = store.find_sheet(con, "S6.02")
    cal = store.current_calibration(con, sheet["id"])
    assert cal["status"] == "Verified"                    # the operator's checks survived
    history = [r["status"] for r in con.execute("SELECT status FROM calibrations WHERE sheet_id=? ORDER BY id",
                                                (sheet["id"],))]
    assert history == ["Provisional", "Provisional", "Verified", "Verified"]
    assert con.execute("SELECT COUNT(*) FROM exceptions WHERE state='resolved'").fetchone()[0] == resolved_before


def test_m2_thickness_probed_along_the_face():
    from shapely.geometry import box as sbox
    from qtm.geometry import measure_core
    ring = sbox(0, 0, 100, 100).difference(sbox(10, 10, 90, 90))
    cm = measure_core(ring, (50, 50))
    assert cm.thickness_range("top") == pytest.approx((10, 10)) and not cm.capped and cm.gaps("top") == 0
    nib = ring.union(sbox(20, -5, 30, 0))                 # a nib on the top face, away from the middle
    cm = measure_core(nib, (50, 50))
    assert cm.thickness_pt["top"] == pytest.approx(10)    # median ignores it ...
    assert cm.thickness_range("top") == pytest.approx((10, 15))   # ... but the spread shows it
    pocket = ring.difference(sbox(45, 89, 75, 95))        # a pocket open to the shaft in the bottom wall
    cm = measure_core(pocket, (50, 50))
    assert cm.inner_h == pytest.approx(85)                # shows as a shaft size the written check rejects


def _mini_trial(tmp_path, con, **extra):
    from qtm.trial import record_answer
    vals = {"wall_thk": 0.2, "inner_x": 2.0, "inner_y": 2.0, "door_w": 1.0, "door_h": 2.0, "wide_w": 1.5,
            "rl_a": 0.0, "rl_b": 3.0, "rl_c": 6.0, "grade": 0, "sd_b": 0.05}
    spec = {"name": "mini", "convention": "full_height",
            "values": {k: {"value": v, "unit": "N40" if k == "grade" else "m", "sheet": "OP", "kind": "operator"}
                       for k, v in vals.items()},
            "pieces": [{"mark": "W1", "length": "inner_x", "thk": "wall_thk"}],
            "lifts": [{"name": "L1", "base": "rl_a", "top": "rl_b", "grade": "grade"},
                      {"name": "L2", "base": "rl_b", "top": "rl_c", "grade": "grade"}],
            "openings": [{"wall": "W1", "lift": "L1", "count": 1},
                         {"wall": "W1", "lift": "L2", "count": 1, "width": "wide_w"}], **extra}
    p = tmp_path / "mini.json"
    p.write_text(json.dumps(spec))
    for k, v in vals.items():
        record_answer(p, con, k, v, "test")
    return p


def test_m5_m6_opening_sizes_and_setdowns(tmp_path):
    from qtm.trial import run
    con = store.connect(":memory:")
    results, excs = run(_mini_trial(tmp_path, con), con)
    by = {x.lift: x for x in results[0].lifts}
    assert by["L1"].openings_m3 == pytest.approx(1.0 * 2.0 * 0.2)      # default door_w x door_h
    assert by["L2"].openings_m3 == pytest.approx(1.5 * 2.0 * 0.2)      # its own width
    assert any(e.code == "QTY_FFL_AS_SSL" and e.message.startswith("rl_a, rl_b, rl_c:") for e in excs)
    results, excs = run(_mini_trial(tmp_path, con, setdowns={"rl_b": "sd_b"}), con)
    by = {x.lift: x for x in results[0].lifts}
    assert (by["L1"].height_m, by["L2"].height_m) == (pytest.approx(2.95), pytest.approx(3.05))
    assert any(e.code == "QTY_FFL_AS_SSL" and e.message.startswith("rl_a, rl_c:") for e in excs)


def test_m8_report_is_stamped_and_run_saved(tmp_path):
    from qtm.trial import report_trial
    con = store.connect(tmp_path / "p.sqlite")
    path = report_trial(_mini_trial(tmp_path, con), con, tmp_path / "out")
    text = path.read_text()
    assert "Run 20" in text and "with QTM code" in text and "mini.answers.json (" in text
    run_row = con.execute("SELECT * FROM trial_runs").fetchone()
    assert run_row["trial"] == "mini.json" and run_row["trial_sha256"]
    codes = [r["code"] for r in con.execute("SELECT code FROM trial_exceptions WHERE run_id=?", (run_row["id"],))]
    assert "QTY_FFL_AS_SSL" in codes


# ================================================================ structural slab levels

def _ssl_sheet(tmp_path, tags):
    from helpers import span
    con = store.connect(tmp_path / "p.sqlite")
    p = tmp_path / "setout.pdf"
    write_rotated_sheet(p, stronghold_spans(number="A0403", scale="1:100 @A1")
                       + [span(t, x, y, size=10) for t, x, y in tags])
    ingest(con, p, "architectural")
    return con


SSL_V = {"value": 48.355, "unit": "m", "sheet": "A0403", "kind": "ssl", "level": "rl_l1"}
SSL_SEARCH = {"near": [1000, 700], "radius_mm": 6500, "near_mm": 4000}
SSL_VALUES = {"rl_l1": {"value": 48.355}}


def test_ssl_nearest_tag_is_read(tmp_path):
    from qtm.trial import read_ssl
    con = _ssl_sheet(tmp_path, [("SSL +48,315", 1050, 700), ("SSL +48,355", 1150, 700), ("SSL +43,911", 1000, 700)])
    val, st, src, e = read_ssl(con, "ssl_l1", SSL_V, SSL_SEARCH, SSL_VALUES)
    assert (val, st, e) == (48.315, Status.VERIFIED, None)        # the pit tag (4 m off the FFL) is ignored
    assert "A0403 SSL +48.315" in src


def test_ssl_far_tag_is_provisional_and_rival_is_ambiguous(tmp_path):
    from qtm.trial import read_ssl
    con = _ssl_sheet(tmp_path, [("SSL +48,315", 1150, 700)])          # 150 pt = 5.3 m away
    val, st, _, e = read_ssl(con, "ssl_l1", SSL_V, SSL_SEARCH, SSL_VALUES)
    assert (val, st, e.code) == (48.315, Status.PROVISIONAL, "SSL_FAR")
    (tmp_path / "b").mkdir()
    con = _ssl_sheet(tmp_path / "b", [("SSL +48,315", 1050, 700), ("SSL +48,355", 1000, 760)])
    val, st, _, e = read_ssl(con, "ssl_l1", SSL_V, SSL_SEARCH, SSL_VALUES)
    assert (st, e.code) == (Status.UNRESOLVED, "SSL_AMBIGUOUS")


def test_ssl_missing_falls_back_to_ffl_and_asks(tmp_path):
    from qtm.trial import read_ssl
    con = _ssl_sheet(tmp_path, [("SSL +43,911", 1000, 700)])
    val, st, _, e = read_ssl(con, "ssl_l1", SSL_V, SSL_SEARCH, SSL_VALUES)
    assert (val, st, e.code) == (48.355, Status.UNRESOLVED, "SSL_NOT_FOUND")
