"""`qtm workbench`: the phase 1 workbench, served on this computer only (127.0.0.1)."""
from __future__ import annotations

import csv
import io
import json
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from ..app import guess_role
from .core import Workbench
from .export import export


def make_handler(wb: Workbench, dev_page: Path | None = None):
    def page():
        if dev_page and dev_page.exists():
            return dev_page.read_bytes()
        return resources.files("qtm").joinpath("wb/page.html").read_bytes()

    def post_routes():
        e = lambda b: int(b["id"])
        return {
            "/api/pick": lambda b: wb.sheets.pick(int(b["sid"]), float(b["x"]), float(b["y"]), float(b.get("tol", 2)), bool(b.get("single"))),
            "/api/box": lambda b: wb.sheets.box(int(b["sid"]), b["rect"]),
            "/api/similar": lambda b: wb.sheets.similar(int(b["sid"]), b["style"]),
            "/api/snap": lambda b: wb.sheets.snap(int(b["sid"]), float(b["x"]), float(b["y"]), float(b.get("r", 6))),
            "/api/index": lambda b: (wb.sheets.index(int(b["sid"])), {"ok": True})[1],
            "/api/suggest": lambda b: wb.suggest(int(b["sid"]), b.get("bbox") or [0, 0, 0, 0], b.get("at"), b.get("rings")),
            "/api/scale/check": lambda b: wb.sheets.check_scale(int(b["sid"]), float(b["written_mm"]), b["p1"], b["p2"], b.get("note", "")),
            "/api/scale/remove": lambda b: wb.sheets.remove_check(int(b["sid"]), int(b["index"])),
            "/api/trace": lambda b: wb.sheets.trace(int(b["sid"]), float(b["x"]), float(b["y"]), b.get("key") or "solid"),
            "/api/styles": lambda b: {"styles": wb.sheets.line_styles(int(b["sid"]))},
            "/api/similar_shapes": lambda b: wb.sheets.similar_shapes(int(b["sid"]), b["rings"], b.get("key") or "solid"),
            "/api/core/split": lambda b: wb.split_core(int(b["sid"]), float(b["x"]), float(b["y"]), b.get("owners")),
            "/api/core/make": lambda b: wb.make_walls(b),
            "/api/measure/points": lambda b: wb.update_points(int(b["id"]), b["points"], b.get("holes")),
            "/api/element/create": lambda b: wb.create_element(b),
            "/api/element/update": lambda b: wb.update_element(e(b), b),
            "/api/element/field": lambda b: wb.set_field(e(b), b["key"], b.get("value")),
            "/api/element/accept": lambda b: wb.accept_field(e(b), b["key"]),
            "/api/element/confirm": lambda b: wb.confirm(e(b), bool(b.get("yes", True))),
            "/api/element/delete": lambda b: wb.delete_element(e(b)),
            "/api/measure/add": lambda b: wb.add_measurement(e(b), b["measurement"]),
            "/api/measure/delete": lambda b: wb.delete_measurement(e(b)),
            "/api/count": lambda b: wb.add_count_point(e(b), int(b["sid"]), float(b["x"]), float(b["y"])),
            "/api/conflict": lambda b: wb.answer_conflict(e(b), b["use"], b.get("reason", "")),
            "/api/group/add": lambda b: wb.add_group(b["name"], b.get("kind") or "custom"),
            "/api/group/kind": lambda b: wb.set_group_kind(e(b), b["kind"]),
            "/api/pour/split": lambda b: wb.split_pour(e(b), int(b["mid"]), b["points"]),
            "/api/find_sheets": lambda b: wb.find_sheets(b["type"]),
            "/api/grids": lambda b: wb.sheet_grids(int(b["sid"])),
            "/api/grid/goto": lambda b: wb.goto_grid(int(b["sid"]), b["text"]),
            "/api/grid/register": lambda b: wb.grid_register(),
            "/api/element/where": lambda b: wb.element_where(e(b)),
            "/api/element/split": lambda b: wb.split_element(e(b), int(b["mid"]), b["points"]),
            "/api/group/rename": lambda b: wb.rename_group(e(b), b["name"]),
            "/api/group/delete": lambda b: wb.delete_group(e(b)),
            "/api/group/elements": lambda b: wb.group_elements(e(b), [int(x) for x in b["elements"]], bool(b.get("add", True)),
                                                                b.get("move_from")),
            "/api/subtype": lambda b: wb.add_subtype(b["type"], b["name"]),
            "/api/subtype/field": lambda b: wb.add_subtype_field(b["type"], b["subtype"], b["label"], b.get("unit", "")),
            "/api/rule": lambda b: wb.set_rule(b["key"], b["value"], b.get("scope") or "project", str(b.get("scope_key") or "")),
            "/api/rule/confirm": lambda b: wb.confirm_rule(int(b["id"])),
            "/api/rule/confirm_all": lambda b: wb.confirm_rules(b["ids"]),
            "/api/rule/delete": lambda b: wb.delete_rule(int(b["id"])),
            "/api/rules/read": lambda b: wb.read_rules_from_notes(),
            "/api/bars/add": lambda b: wb.add_bars(int(b["id"]), b),
            "/api/bars/delete": lambda b: wb.delete_bars(int(b["id"]), int(b["index"])),
            "/api/undo": lambda b: {"ok": True, "undone": wb.job.undo()},
            "/api/redo": lambda b: {"ok": True, "redone": wb.job.redo()},
        }
    routes = post_routes()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code, body: bytes, ctype: str, extra=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "max-age=86400" if ctype == "image/png" else "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj).encode(), "application/json")

        def do_GET(self):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            try:
                if u.path in ("/", "/index.html"):
                    return self._send(200, page(), "text/html; charset=utf-8")
                if u.path == "/api/state":
                    return self._json(wb.state())
                if u.path == "/api/sheets":
                    return self._json({"loading": wb.loading, "sheets": wb.sheet_list() if not wb.loading else []})
                if u.path.startswith("/api/tile/"):
                    sid, lv, tx, ty = u.path[len("/api/tile/"):].removesuffix(".png").split("/")
                    return self._send(200, wb.sheets.tile(int(sid), int(lv), int(tx), int(ty)), "image/png")
                if u.path == "/api/crop":
                    return self._send(200, wb.sheets.crop(int(q["sid"]), [float(q[k]) for k in ("x0", "y0", "x1", "y1")]), "image/png")
                if u.path == "/api/history":
                    return self._json({"history": wb.job.history(500)})
                if u.path == "/api/export.xlsx":
                    st = wb.state()
                    used = sorted({f"{m['sheet']} rev {m['revision'] or '?'}" for e in st["elements"] for m in e["measurements"] if m["kind"] != "typed"})
                    name = f"QTM takeoff {time.strftime('%Y-%m-%d %H%M')}.xlsx"
                    path = export(st, q.get("title") or "QTM takeoff", wb.work_dir / "exports" / name, used)
                    return self._send(200, path.read_bytes(),
                                      "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                      {"Content-Disposition": f'attachment; filename="{name}"'})
                if u.path == "/api/corrections.csv":
                    buf = io.StringIO()
                    w = csv.writer(buf)
                    w.writerow(["when", "who", "what", "seconds since previous action", "undone", "rows changed (before -> after)"])
                    for h in wb.job.examples():
                        w.writerow([h["at"], h["by"], h["action"], h["seconds"], "yes" if h["undone"] else "", json.dumps(h["changes"])])
                    return self._send(200, buf.getvalue().encode(), "text/csv",
                                      {"Content-Disposition": 'attachment; filename="QTM corrections log.csv"'})
            except Exception as ex:
                return self._json({"error": f"{type(ex).__name__}: {ex}"}, 400)
            self._json({"error": "not found"}, 404)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            fn = routes.get(urlparse(self.path).path)
            if not fn:
                return self._json({"error": "not found"}, 404)
            try:
                return self._json(fn(body) or {"ok": True})
            except Exception as ex:                    # shown on the page, never swallowed
                traceback.print_exc()
                msg = str(ex) if isinstance(ex, (ValueError, LookupError)) else f"{type(ex).__name__}: {ex}"
                return self._json({"error": msg}, 400)

    return Handler


def serve(db: str, drawings: str, work: str, alphabet: str | None, port: int = 8766, open_browser: bool = True,
          dev_page: str | None = None):
    work_dir = Path(work)
    work_dir.mkdir(parents=True, exist_ok=True)
    pdfs = [{"path": str(p), "role": guess_role(p), "name": p.name} for p in sorted(Path(drawings).glob("*.pdf"))]
    alpha = Path(alphabet) if alphabet else Path(__file__).resolve().parents[2] / "alphabets" / "stronghold_romans.json"
    wb = Workbench(work_dir, Path(db), pdfs, alpha)
    threading.Thread(target=wb.start, daemon=True).start()
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(wb, Path(dev_page) if dev_page else None))
    url = f"http://127.0.0.1:{port}/"
    print(f"QTM workbench is running at {url}  (close this window to stop it)")
    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    httpd.serve_forever()
