"""The live app: the web handler, and (with the Casula sample) a run corrected while it works."""
import json
import os
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from qtm.app import guess_role, make_handler

SAMPLE_DIR = Path(os.environ.get("QTM_SAMPLE_DIR", "/nonexistent"))
STRUCT = SAMPLE_DIR / "SH25553_25 Simone Crescent, Casula_Current Set on 2026-09-30 (1).pdf"
ARCH = SAMPLE_DIR / "Archi.pdf"
ALPHABET = Path(__file__).resolve().parents[1] / "alphabets" / "stronghold_romans.json"


class FakeSession:
    def __init__(self):
        self.started = None
        self.fix = None
        from qtm.live import Images
        self.images = Images()
        self.pdfs = []

    def snapshot(self):
        return {"state": "idle", "events": []}

    def start(self, pause):
        self.started = pause

    def proceed(self, fix):
        self.fix = fix


def _serve(session):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(session))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def _post(url, body):
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req).read())


def test_handler_serves_page_state_images_and_passes_corrections():
    s = FakeSession()
    httpd, base = _serve(s)
    try:
        assert b"QTM live" in urllib.request.urlopen(base + "/").read()
        assert json.loads(urllib.request.urlopen(base + "/api/state").read())["state"] == "idle"
        key = s.images.add(b"\xff\xd8jpeg")
        assert urllib.request.urlopen(f"{base}/img/{key}").read() == b"\xff\xd8jpeg"
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(base + "/img/nope")
        _post(base + "/api/start", {"pause": False})
        assert s.started is False
        _post(base + "/api/continue", {"fix": {"faces": {"top": "CW9"}}})
        assert s.fix == {"faces": {"top": "CW9"}}
    finally:
        httpd.shutdown()


def test_server_listens_on_this_computer_only():
    import inspect
    from qtm import app
    assert '"127.0.0.1"' in inspect.getsource(app.serve)


def test_corrections_and_notes_are_kept_for_the_next_run(tmp_path):
    from qtm.live import Session
    s = Session(tmp_path / "q.sqlite", tmp_path / "work", ALPHABET, [])
    s.save_fix("faces", {"faces": {"left": "CW3"}})
    s.save_fix("cores", {"core": "CORE-1"})
    s.save_fix("cores", None)                                  # removed again
    assert Session(tmp_path / "q.sqlite", tmp_path / "work", ALPHABET, []).saved_fixes() == \
        {"faces": {"faces": {"left": "CW3"}}}
    s.add_note({"step": "faces", "sheet": "S6.01", "x": 10, "y": 20, "text": "CW3 is a column", "junk": 1})
    s.close_note(0)
    n = s.notes()
    assert n[0]["text"] == "CW3 is a column" and n[0]["open"] is False and "junk" not in n[0]
    snap = s.snapshot()
    assert snap["fixes"]["faces"] and snap["notes"][0]["sheet"] == "S6.01"


def test_saved_correction_is_used_without_stopping(tmp_path):
    """With 'stop after each step' off, a correction saved earlier is applied at its step."""
    from qtm.live import Session
    s = Session(tmp_path / "q.sqlite", tmp_path / "work", ALPHABET, [])
    s.save_fix("faces", {"faces": {"left": "CW9"}})
    s.pause = False
    s._show = lambda step, payload: {"summary": ""}
    assert s._checkpoint("faces", None) == {"faces": {"left": "CW9"}}
    assert s.events[-1]["applied"] is True
    assert s._checkpoint("cores", None) is None


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_overlay_and_picture_line_up_on_rotated_sheets(rotation):
    """What QTM measures (sheet coordinates, rotation applied) must be where the picture shows it."""
    import pymupdf
    from qtm.live import render
    from qtm.pdf_source import extract_paths
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=400)
    page.draw_rect(pymupdf.Rect(400, 50, 500, 120), color=None, fill=(0, 0, 0))   # one black box, top right
    page.set_rotation(rotation)
    box = next(p for p in extract_paths(page) if p.fill_color)
    x0, y0, x1, y1 = box.bbox
    jpeg, w, h = render(page, (x0 - 20, y0 - 20, x1 + 20, y1 + 20), 2.0)
    assert (w, h) == (round((x1 - x0 + 40) * 2), round((y1 - y0 + 40) * 2))
    pix = pymupdf.Pixmap(jpeg)
    assert pix.pixel(w // 2, h // 2)[0] < 60            # the box is in the middle of the crop
    assert pix.pixel(5, 5)[0] > 200                     # and the margin around it is white
    whole, W, H = render(page, (0, 0, page.rect.width, page.rect.height), 1.0)
    full = pymupdf.Pixmap(whole)
    assert (W, H) == (round(page.rect.width), round(page.rect.height))
    assert full.pixel(int((x0 + x1) / 2), int((y0 + y1) / 2))[0] < 60


def test_role_guess():
    assert guess_role(Path("Archi.pdf")) == "architectural"
    assert guess_role(Path("SH25553 Casula.pdf")) == "structural"


@pytest.mark.sample
@pytest.mark.skipif(not STRUCT.exists(), reason="set QTM_SAMPLE_DIR to run sample tests")
def test_live_run_uses_corrections_given_while_it_works(tmp_path):
    """The operator stops the run at each step. A removed door and a corrected
    length given while it runs are used by the rest of the run and in the quantities."""
    from qtm.live import STEPS, Session
    s = Session(tmp_path / "q.sqlite", tmp_path / "work", ALPHABET,
                [{"path": str(STRUCT), "role": "structural"}, {"path": str(ARCH), "role": "architectural"}])
    s.start(pause=True)
    fixes = {"pieces": {"answers": [{"name": "ext_cw1_l3_l5", "value": 0.64, "note": "test"}]},
             "openings": {"openings": None}}
    seen = []
    for _ in range(900):
        if s.state == "waiting":
            seen.append(s.step)
            fix = fixes.get(s.step)
            if s.step == "openings":
                ops = [dict(o) for o in s.events[-1]["openings"]]
                gf = next(o for o in ops if o["wall"] == "CW2" and o["lift"] == "GF")
                gf.update(count=0, operator="test: not a door")
                fix = {"openings": ops}
            s.proceed(fix)
            time.sleep(0.3)
        if s.state in ("done", "error"):
            break
        time.sleep(0.5)
    assert s.state == "done", s.error
    assert seen == [x for x in STEPS if x != "quantities"]
    spec = json.loads(s.spec_path.read_text())
    answers = json.loads(s.spec_path.with_name(s.spec_path.stem + ".answers.json").read_text())
    assert answers["ext_cw1_l3_l5"]["value"] == 0.64
    q = s.events[-1]
    rows = {(r["wall"], r["lift"]): r for r in q["conventions"]["to_soffit"]["rows"]}
    assert rows[("CW2", "GF")]["openings"] == 0                       # the removed door is not deducted
    assert rows[("CW2", "L1")]["openings"] > 0
    codes = {(e["code"], e["sev"]) for e in q["exceptions"]}
    assert ("MEAS_OPENING_COUNT", "warning") in codes                 # reported, as the operator's decision
    assert ("MEAS_OPENING_COUNT", "error") not in codes
    # every step showed the drawing it worked on
    assert all(e.get("views") or e.get("view") or e["step"] in ("register", "values", "quantities")
               for e in s.events)


def _run_with(tmp_path, fixes):
    from qtm.live import Session
    s = Session(tmp_path / "q.sqlite", tmp_path / "work", ALPHABET,
                [{"path": str(STRUCT), "role": "structural"}, {"path": str(ARCH), "role": "architectural"}])
    s.start(pause=True)
    for _ in range(900):
        if s.state == "waiting":
            s.proceed(fixes.get(s.step))
            time.sleep(0.3)
        if s.state in ("done", "error"):
            break
        time.sleep(0.5)
    return s


@pytest.mark.sample
@pytest.mark.skipif(not STRUCT.exists(), reason="set QTM_SAMPLE_DIR to run sample tests")
def test_live_run_wall_rename_reaches_the_later_steps(tmp_path):
    """A wall renamed at the 'faces' step is used for the pieces and for finding the elevations:
    no elevation is titled CW9, so the doors cannot be found and that becomes a question."""
    s = _run_with(tmp_path, {"faces": {"faces": {"left": "CW9"}}})
    assert s.state == "done", s.error
    spec = json.loads(s.spec_path.read_text())
    assert spec["measure"]["faces"]["left"] == "CW9"
    assert any(p["mark"] == "CW9" for p in spec["pieces"])
    assert "measure_openings" not in spec
