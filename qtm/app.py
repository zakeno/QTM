"""`qtm app`: the live app, served on this computer only (127.0.0.1)."""
from __future__ import annotations

import json
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path

from .live import Session


def guess_role(path: Path) -> str:
    name = path.name.upper()
    return "architectural" if name.startswith("A") or "ARCH" in name else "structural"


def make_handler(session: Session):
    page = resources.files("qtm").joinpath("live_page.html").read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj).encode(), "application/json")

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                return self._send(200, page, "text/html; charset=utf-8")
            if self.path == "/api/state":
                return self._json(session.snapshot())
            if self.path.startswith("/img/"):
                data = session.images.get(self.path[5:])
                return self._send(200, data, "image/jpeg") if data else self._json({"error": "no such image"}, 404)
            self._json({"error": "not found"}, 404)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            try:
                if self.path == "/api/start":
                    session.pdfs = body.get("pdfs", session.pdfs)
                    session.start(bool(body.get("pause", True)))
                    return self._json({"ok": True})
                if self.path == "/api/continue":
                    session.proceed(body.get("fix"))
                    return self._json({"ok": True})
                if self.path == "/api/answer":
                    return self._json(session.answer(body["name"], float(body["value"]), body.get("note", "")))
                if self.path == "/api/fix":
                    return self._json({"ok": True, "fixes": session.save_fix(body["step"], body.get("fix"))})
                if self.path == "/api/note":
                    return self._json(session.add_note(body))
                if self.path == "/api/note/close":
                    return self._json(session.close_note(int(body["i"])))
                if self.path == "/api/openings":
                    return self._json(session.set_openings(body["openings"]))
                if self.path == "/api/snap":
                    return self._json(session.snap(body["img"], float(body["x"]), float(body["y"]), float(body.get("r", 14))))
                if self.path == "/api/scale":
                    return self._json(session.scale_info(body["img"]))
                if self.path == "/api/measure":
                    return self._json(session.add_measurement(body))
                if self.path == "/api/measure/delete":
                    return self._json(session.delete_measurement(int(body["id"])))
            except Exception as e:           # report it on the page
                return self._json({"error": f"{type(e).__name__}: {e}"}, 400)
            self._json({"error": "not found"}, 404)

    return Handler


def serve(db: str, drawings: str, work: str, alphabet: str | None, port: int = 8765, open_browser: bool = True):
    work_dir = Path(work)
    work_dir.mkdir(parents=True, exist_ok=True)
    pdfs = [{"path": str(p), "role": guess_role(p), "name": p.name} for p in sorted(Path(drawings).glob("*.pdf"))]
    alpha = Path(alphabet) if alphabet else Path(__file__).resolve().parents[1] / "alphabets" / "stronghold_romans.json"
    session = Session(Path(db), work_dir, alpha, pdfs)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(session))
    url = f"http://127.0.0.1:{port}/"
    print(f"QTM is running at {url}  (close this window to stop it)")
    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    httpd.serve_forever()
