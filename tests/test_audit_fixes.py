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
