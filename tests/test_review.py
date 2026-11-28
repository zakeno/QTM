import json

from qtm import store
from qtm.status import Status
from qtm.trial import answers_path, load_answers, load_values, questions, review

SPEC = {"name": "t", "values": {
    "a": {"value": 1.2, "unit": "m", "sheet": "S1", "kind": "vector", "note": "read by eye"},
    "b": {"value": 0.2, "unit": "m", "sheet": "OP", "kind": "operator", "status": "Unresolved", "note": "conflict"},
    "c": {"value": 3.0, "unit": "m", "sheet": "OP", "kind": "operator"}}}


def setup(tmp_path):
    p = tmp_path / "trial.json"
    p.write_text(json.dumps(SPEC))
    return p, store.connect(":memory:")


def test_questions_lists_non_verified_unresolved_first(tmp_path):
    p, con = setup(tmp_path)
    qs = questions(p, con)
    # c was typed into the trial file as an operator value: it still needs the operator's answer
    assert [(q.name, q.status) for q in qs] == [("b", Status.UNRESOLVED), ("a", Status.PROVISIONAL),
                                                ("c", Status.PROVISIONAL)]


def test_review_records_answers_and_they_verify(tmp_path):
    p, con = setup(tmp_path)
    replies = iter(["1.05 # S4.10 detail", "", ""])     # change b, confirm a and c
    out: list[str] = []
    n = review(p, con, ask=lambda _: next(replies), say=out.append)
    assert n == 3
    ans = load_answers(p)
    assert ans["b"]["value"] == 1.05 and ans["b"]["previous"] == 0.2 and ans["b"]["note"] == "S4.10 detail"
    assert ans["a"]["value"] == 1.2
    vals, excs = load_values(SPEC, con, ans)
    assert vals["b"].value == 1.05 and vals["b"].status is Status.VERIFIED
    assert "was 0.2" in vals["b"].source
    assert excs == []
    assert questions(p, con) == []


def test_review_skip_quit_and_bad_input(tmp_path):
    p, con = setup(tmp_path)
    replies = iter(["abc", "q"])
    n = review(p, con, ask=lambda _: next(replies), say=lambda _: None)
    assert n == 0 and not answers_path(p).exists()


def test_hints_named_then_title_then_text(tmp_path):
    from helpers import stronghold_spans, write_rotated_sheet
    from qtm.ingest import ingest
    from qtm.trial import find_hints
    con = store.connect(tmp_path / "h.sqlite")
    a = tmp_path / "a.pdf"
    write_rotated_sheet(a, stronghold_spans(number="S4.01", title=("WALL ELEVATIONS", "(LIFT CORE)")))
    ingest(con, a, "structural")
    hints = find_hints(con, ["S4.10"], ["LIFT CORE"])
    assert [(h.drawing_number, h.reason.split(";")[0]) for h in hints] == [
        ("S4.10", "named for this question"), ("S4.01", "title mentions 'LIFT CORE'")]
    assert "not supplied" in hints[0].reason
