"""Regression tests against the Casula sample sets (client drawings, not in the repo).

Set QTM_SAMPLE_DIR to the folder holding both PDFs. These lock in behaviour the
operator has seen and approved on real drawings.
"""
import os
from pathlib import Path

import pytest

from qtm import store
from qtm.ingest import check_written_dimension, ingest
from qtm.pdf_source import extract_paths, open_readonly
from qtm.scale import WrittenDimension

SAMPLE_DIR = Path(os.environ.get("QTM_SAMPLE_DIR", "/nonexistent"))
STRUCT = SAMPLE_DIR / "SH25553_25 Simone Crescent, Casula_Current Set on 2026-09-30 (1).pdf"
ARCH = SAMPLE_DIR / "Archi.pdf"
TRIAL = Path(__file__).resolve().parents[1] / "trials" / "casula_lift_core.json"


def unanswered(tmp_path):
    """The trial spec without the operator's answers file: the state before review."""
    p = tmp_path / TRIAL.name
    p.write_text(TRIAL.read_text())
    return p

pytestmark = [pytest.mark.sample,
              pytest.mark.skipif(not STRUCT.exists(), reason="set QTM_SAMPLE_DIR to run sample tests")]


@pytest.fixture(scope="module")
def con(tmp_path_factory):
    c = store.connect(tmp_path_factory.mktemp("s") / "casula.sqlite")
    ingest(c, STRUCT, "structural", geometry_for={"S6.02"})
    return c


def test_structural_register(con):
    rows = {r["drawing_number"]: r for r in con.execute("SELECT * FROM sheets")}
    assert len(rows) == 56
    assert rows["S4.01"]["title"] == "WALL ELEVATIONS SHEET 1 (LIFT CORE)"
    assert rows["S4.01"]["scale_text"] == "1:100 @A1"
    assert rows["S2.01"]["revision"] == "3"
    assert rows["S0.01"]["page_index"] == 0


def test_structural_known_drafting_errors_are_flagged(con):
    errs = {(r["code"], r["drawing_number"]) for r in
            con.execute("SELECT * FROM exceptions WHERE severity='error'")}
    assert errs == {
        ("TB_REVISION_CONFLICT", "S2.11"),
        ("TB_DRAWING_NUMBER_CONFLICT", "S3.02"),
        ("TB_DRAWING_NUMBER_CONFLICT", "S3.11"),
        ("TB_DRAWING_NUMBER_CONFLICT", "S3.12"),
        ("TB_DRAWING_NUMBER_CONFLICT", "S5.11"),
    }


def _core_fill_extents():
    """Outer faces of the hatched lift core walls on S6.02 (grey 0.8 fills near grid D/3)."""
    page = open_readonly(STRUCT)[17]
    xs, ys = [], []
    for p in extract_paths(page):
        if p.fill_color == (0.800000011920929,) * 3 and 670 < p.bbox[0] and p.bbox[2] < 755 and 725 < p.bbox[1] and p.bbox[3] < 815:
            xs += [p.bbox[0], p.bbox[2]]
            ys += [p.bbox[1], p.bbox[3]]
    return min(xs), min(ys), max(xs), max(ys)


def test_lift_core_calibration_verified_from_architectural_dims(con):
    x0, y0, x1, y1 = _core_fill_extents()
    assert (round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)) == (678.92, 733.0, 749.72, 810.88)
    sheet = store.find_sheet(con, "S6.02")
    cal = store.current_calibration(con, sheet["id"])
    assert cal["status"] == "Provisional" and '"print_ruler", "passed": true' in cal["checks_json"]
    check_written_dimension(con, "S6.02", WrittenDimension(2500, x1 - x0, "text", "A1001 200+2100+200"))
    cal, excs = check_written_dimension(con, "S6.02", WrittenDimension(2750, y1 - y0, "text", "A1001 200+2350+200"))
    assert cal.status.value == "Verified" and excs == []


@pytest.mark.skipif(not ARCH.exists(), reason="architectural set not available")
def test_architectural_register(tmp_path):
    c = store.connect(tmp_path / "a.sqlite")
    res = ingest(c, ARCH, "architectural")
    assert len(res.sheets) == 101
    r = store.find_sheet(c, "A1001")
    assert (r["title"], r["revision"], r["scale_text"]) == ("GENERAL DETAILS LIFT DETAILS", "03", "A1 1:50, 1:100")
    assert store.current_calibration(c, r["id"])["status"] == "Unresolved"   # several view scales
    assert store.find_sheet(c, "A0301")["scale_text"] == "A1 1:100"


@pytest.mark.skipif(not ARCH.exists(), reason="architectural set not available")
def test_lift_core_trial(tmp_path):
    from qtm.trial import run
    c = store.connect(tmp_path / "t.sqlite")
    ingest(c, STRUCT, "structural")
    ingest(c, ARCH, "architectural")
    results, excs = run(unanswered(tmp_path), c)
    full, soffit = results
    assert full.convention == "full_height" and soffit.convention == "to_soffit"
    # every 'text' input was found as real text on its sheet
    assert not [e for e in excs if e.code in ("TRIAL_TEXT_NOT_FOUND", "TRIAL_SHEET_MISSING")]
    # against Zahoor's manual takeoff, only the pit lifts (open GF slab question) and the
    # RT-TOP lifts (written 580 vs scaled 600 to lid underside) may differ
    diffs = {(e.evidence["wall"], e.evidence["lift"]) for e in excs if e.code == "REF_DIFFERS"}
    # (and GF, which now starts at the structural slab level SSL +45.115 instead of FFL +45.155)
    assert diffs == {("CW1", "PIT"), ("CW2", "PIT"), ("CW1", "GF"), ("CW2", "GF"), ("CW1", "RT-TOP"), ("CW2", "RT-TOP")}
    assert not [e for e in excs if e.code == "REF_MISSING"]
    assert sum(soffit.totals.values()) == pytest.approx(39.894, abs=0.001)


@pytest.mark.skipif(not ARCH.exists(), reason="architectural set not available")
def test_lift_core_measured_from_plans(tmp_path):
    """The code finds the core on every S6 plan itself and measures it."""
    from qtm.trial import prepare
    c = store.connect(tmp_path / "m.sqlite")
    ingest(c, STRUCT, "structural")
    ingest(c, ARCH, "architectural")
    spec, values, excs, (measures, openings) = prepare(unanswered(tmp_path), c)
    assert [m.lift for m in measures] == ["PIT", "GF", "L1", "L2", "L3", "L4", "L5", "RT-TOP"]
    for m in measures:
        assert m.inner_mm == (pytest.approx(2100, abs=3), pytest.approx(2350, abs=3))
        assert all(t == pytest.approx(200, abs=3) for t in m.thickness_mm.values())
        assert m.calibration.value == "Verified"
    extras = {m.lift: sorted((mark, round(length)) for _, mark, length, _ in m.extras) for m in measures}
    assert extras == {"PIT": [("CW2", 1803)], "GF": [("CW2", 1803)], "L1": [], "L2": [],
                      "L3": [("CW1", 639), ("CW2", 639)], "L4": [("CW1", 639), ("CW2", 639)],
                      "L5": [("CW1", 639), ("CW2", 639)], "RT-TOP": []}
    # the drawing disagrees with the manual takeoff's 1.78 tail and 0.65 extensions: both become questions
    assert values["tail_cw2"].status.value == "Unresolved"
    assert values["ext_l3_rt"].status.value == "Unresolved"
    assert not [e for e in excs if e.code in ("MEAS_UNMODELLED_WALL", "MEAS_PIECE_NOT_ON_DRAWING",
                                              "MEAS_WRITTEN_DIFFERS", "MEAS_CORE_NOT_FOUND")]
    # openings found on the S4.01 elevations: CW1 at GF, CW2 on every lift GF to RT-TOP
    assert [(o.wall, o.lift) for o in openings] == [("CW1", "GF")] + [("CW2", l) for l in
                                                     ["GF", "L1", "L2", "L3", "L4", "L5", "RT-TOP"]]
    assert all(o.width_mm == pytest.approx(1180, abs=5) for o in openings)
    assert not [e for e in excs if e.code in ("MEAS_OPENING_COUNT", "MEAS_LEVELS_NOT_MATCHED")]


@pytest.mark.skipif(not ARCH.exists(), reason="architectural set not available")
def test_lift_core_trial_with_operator_answers(tmp_path):
    """Zahoor's choices of 2026-11-28 (answers file in trials/). Floor levels are the SSLs read
    from A0402-A0408; Zahoor confirmed GF at SSL +45.115 (the nearest tag is 6 m away, on a slab
    with falls). Every lift is Verified."""
    from qtm.status import Status
    from qtm.trial import run
    c = store.connect(tmp_path / "t.sqlite")
    ingest(c, STRUCT, "structural")
    ingest(c, ARCH, "architectural")
    results, excs = run(TRIAL, c)
    full, soffit = results
    for r in results:
        for lr in r.lifts:
            assert lr.status is Status.VERIFIED
    # moving GF from FFL +45.155 to SSL +45.115 shifts height between PIT and GF, which share a plan area
    assert sum(full.totals.values()) == pytest.approx(44.346, abs=0.001)
    assert sum(soffit.totals.values()) == pytest.approx(39.875, abs=0.001)
    assert {lr.lift: round(lr.height_m, 3) for lr in soffit.lifts if lr.wall == "CW1"} == {
        "PIT": 1.004, "GF": 2.64, "L1": 2.77, "L2": 2.7, "L3": 2.75, "L4": 2.77, "L5": 2.75, "RT-TOP": 3.58}
    assert {e.code for e in excs} <= {"MEAS_OPENING_SIZE", "REF_DIFFERS", "CAL_NOT_VERIFIED", "QTY_FFL_KEPT",
                                      "TRIAL_INPUT_PROVISIONAL"}
    # the only open inputs are the four formwork rules, which do not touch concrete
    assert all(e.message.startswith("fw_") for e in excs if e.code == "TRIAL_INPUT_PROVISIONAL")
    assert all(m.calibration_checks == "ruler ok, 2 of 2 written" for m in full.measures)


@pytest.mark.skipif(not ARCH.exists(), reason="architectural set not available")
def test_lift_core_formwork(tmp_path):
    """Formwork faces add up to the outlines measured on every plan; totals are locked in.
    Until Zahoor answers the four formwork rules, every formwork result is Provisional."""
    from qtm.status import Status
    from qtm.trial import run
    c = store.connect(tmp_path / "t.sqlite")
    ingest(c, STRUCT, "structural")
    ingest(c, ARCH, "architectural")
    results, excs = run(TRIAL, c)
    assert not [e for e in excs if e.code.startswith("FW_")]
    full, soffit = results
    assert sum(full.formwork_totals.values()) == pytest.approx(452.424, abs=0.001)
    assert sum(soffit.formwork_totals.values()) == pytest.approx(426.045, abs=0.001)
    cw2_pit = next(f for f in soffit.formwork if (f.wall, f.lift) == ("CW2", "PIT"))
    assert (round(cw2_pit.outer_m2, 3), round(cw2_pit.ends_m2, 3)) == (6.124, 0.201)   # 2.5 + 2 x 1.8 tail sides


def test_program_finds_the_lift_core_and_names_its_walls_by_itself(con):
    """No trial file: plans and levels from titles, the core from the wall fill, faces from the tags."""
    from qtm.discover import core_face_names, find_cores
    from qtm.shx import Alphabet
    plans, cores = find_cores(con)
    assert [(p.sheet, p.lift) for p in plans] == [("S6.01", "PIT"), ("S6.02", "GF"), ("S6.03", "L1"),
                                                   ("S6.04", "L2"), ("S6.05", "L3"), ("S6.06", "L4"),
                                                   ("S6.07", "L5"), ("S6.08", "RT")]
    lift = next(c for c in cores if len(c.levels) == 8)
    w, h = lift.shaft_mm
    assert abs(w - 2100) < 15 and abs(h - 2350) < 15
    alphabet = Alphabet.load(Path(__file__).resolve().parents[1] / "alphabets" / "stronghold_romans.json")
    faces = core_face_names(con, lift, alphabet)
    for sheet, f in faces.items():
        assert f.names == {"top": "CW1", "bottom": "CW2", "left": "CW3", "right": "CW4"}, sheet


@pytest.mark.skipif(not ARCH.exists(), reason="architectural set not available")
def test_generated_trial_file_gives_the_same_quantities_as_the_hand_written_one(tmp_path):
    """The program writes the lift core trial file from the drawings. With the operator's
    earlier answers to the same questions, every wall and lift matches the hand-written file."""
    import json
    from qtm.autotrial import generate, write
    from qtm.shx import Alphabet
    from qtm.trial import run
    con = store.connect(tmp_path / "g.sqlite")
    ingest(con, STRUCT, "structural")
    ingest(con, ARCH, "architectural")
    gen = generate(con, Alphabet.load(Path(__file__).resolve().parents[1] / "alphabets" / "stronghold_romans.json"))
    v = gen.spec["values"]
    assert {k: v[k]["text"] for k in ("inner_x", "inner_y", "wall_thk", "rl_gf", "rl_roof", "rl_pit",
                                      "lid_underside_above_roof")} == \
        {"inner_x": "2,100", "inner_y": "2,350", "wall_thk": "200", "rl_gf": "+45,155", "rl_roof": "+66,355",
         "rl_pit": "RL+43,911", "lid_underside_above_roof": "580"}
    assert gen.spec["measure"]["faces"] == {"top": "CW1", "bottom": "CW2", "left": "CW3", "right": "CW4"}
    assert gen.spec["measure_openings"]["sheet"] == "S4.01"
    assert {(o["wall"], o["lift"]) for o in gen.spec["openings"]} == \
        {(o["wall"], o["lift"]) for o in json.loads(TRIAL.read_text())["openings"]}
    assert [v[f"slab_{s}"]["value"] for s in ("l2", "l3", "l4", "l5", "rt")] == [0.23, 0.3, 0.25, 0.23, 0.25]
    spec = tmp_path / "auto.json"
    write(gen, spec)
    hand_answers = json.loads(TRIAL.with_name(TRIAL.stem + ".answers.json").read_text())
    rename = {"tail_cw2": ["ext_cw2_pit_gf"], "ext_l3_rt": ["ext_cw1_l3_l5", "ext_cw2_l3_l5"]}
    answers = {}
    for k, a in hand_answers.items():
        for n in rename.get(k, [k]):
            if n in v:
                answers[n] = dict(a, previous=v[n]["value"])
    (tmp_path / "auto.answers.json").write_text(json.dumps(answers))
    hand, _ = run(TRIAL, con)
    auto, _ = run(spec, con)
    for h, a in zip(hand, auto):
        assert {(l.wall, l.lift): round(l.net_m3, 4) for l in a.lifts} == \
            {(l.wall, l.lift): round(l.net_m3, 4) for l in h.lifts}
        assert a.totals == pytest.approx(h.totals)
        assert a.formwork_totals == pytest.approx(h.formwork_totals)
