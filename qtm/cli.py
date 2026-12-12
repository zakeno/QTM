"""Command line entry point: python -m qtm <command> ..."""
from __future__ import annotations

import argparse
import json
import sys

from . import store
from .ingest import check_written_dimension, ingest
from .scale import WrittenDimension


def _cmd_ingest(a: argparse.Namespace) -> int:
    con = store.connect(a.db)
    geo = set(a.geometry.split(",")) if a.geometry else set()
    res = ingest(con, a.pdf, a.role, geometry_for=geo)
    by_status: dict[str, int] = {}
    for r in res.sheets:
        by_status[r.status.value] = by_status.get(r.status.value, 0) + 1
    print(f"{len(res.sheets)} sheets registered: {by_status}")
    print(f"{len(res.exceptions)} exceptions ({len(res.exceptions.errors())} errors)")
    return 0


def _cmd_register(a: argparse.Namespace) -> int:
    con = store.connect(a.db)
    rows = con.execute(
        """SELECT d.role, s.page_index, s.drawing_number, s.revision, s.title, s.scale_text,
                  s.register_status, c.status AS cal_status
           FROM sheets s JOIN documents d ON d.id = s.document_id
           LEFT JOIN calibrations c ON c.id = (SELECT MAX(id) FROM calibrations WHERE sheet_id = s.id)
           ORDER BY d.id, s.page_index""").fetchall()
    for r in rows:
        print(f"{r['role'][:4]:4} p{r['page_index'] + 1:<3} {r['drawing_number'] or '?':8} rev {r['revision'] or '?':3} "
              f"{(r['scale_text'] or '?'):14} reg={r['register_status']:11} scale={r['cal_status']:11} {r['title']}")
    return 0


def _cmd_exceptions(a: argparse.Namespace) -> int:
    con = store.connect(a.db)
    q = "SELECT * FROM exceptions WHERE state = 'open'"
    args: list = []
    if a.severity:
        q += " AND severity = ?"
        args.append(a.severity)
    if a.sheet:
        q += " AND drawing_number = ?"
        args.append(a.sheet)
    for r in con.execute(q + " ORDER BY id", args):
        print(f"#{r['id']:<5} {r['severity']:7} {r['code']:28} {r['drawing_number'] or '-':8} {r['message']}")
    return 0


def _cmd_check_dim(a: argparse.Namespace) -> int:
    con = store.connect(a.db)
    x0, y0 = map(float, a.p1.split(","))
    x1, y1 = map(float, a.p2.split(","))
    dist = ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5
    cal, excs = check_written_dimension(con, a.sheet, WrittenDimension(
        a.written, dist, a.source, a.reference, (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))))
    print(f"{a.sheet}: calibration now {cal.status.value}")
    for c in cal.checks:
        print(f"  {'ok ' if c.passed else 'BAD'} {c.name}: {c.detail}")
    for e in excs:
        print("  " + e.describe())
    return 0


def _cmd_trial(a: argparse.Namespace) -> int:
    from .trial import report_trial
    path = report_trial(a.spec, store.connect(a.db), a.out)
    print(path.read_text())
    return 0


def _cmd_questions(a: argparse.Namespace) -> int:
    from .trial import questions
    qs = questions(a.spec, store.connect(a.db))
    if not qs:
        print("Nothing needs your decision. All inputs are Verified.")
    for q in qs:
        print(f"{q.status.value:11} {q.name:26} {q.value:g} {q.unit}\n            why: {q.source}")
        for h in q.hints:
            print(f"            see: {h.drawing_number:7} {h.title}  [{h.reason}]")
    return 0


def _cmd_review(a: argparse.Namespace) -> int:
    from .trial import report_trial, review
    con = store.connect(a.db)
    n = review(a.spec, con)
    if n:
        path = report_trial(a.spec, con, a.out)
        print(f"\n{n} answer(s) saved. Report updated: {path}")
    return 0


def _cmd_read_drawings(a: argparse.Namespace) -> int:
    """Read the drawings and write the lift core trial file, with no typing from the operator."""
    from pathlib import Path
    from .autotrial import generate, write
    from .discover import learn_alphabet
    from .shx import Alphabet
    con = store.connect(a.db)
    alpha_path = Path(a.alphabet)
    if not alpha_path.exists():
        print(f"Learning the letter shapes of this drawing set (first time only, a few minutes)...")
        from .discover import slab_plans
        learn_alphabet(con, [p.sheet for p in slab_plans(con)], alpha_path)
    gen = generate(con, Alphabet.load(alpha_path))
    write(gen, Path(a.out))
    print(f"Trial file written: {a.out}\n\nWhat the program read:")
    for f in gen.findings:
        print(f"  [{f.status:8}] {f.what}: {f.value}   ({f.where})")
    print("\nWhat it needs from you (answer with: qtm review " + a.out + "):")
    for q in gen.questions:
        print("  - " + q)
    return 0


def _cmd_app(a) -> int:
    from .app import serve
    serve(a.db, a.drawings, a.work, a.alphabet, a.port, not a.no_browser)
    return 0


def _cmd_workbench(a) -> int:
    from .wb.server import serve
    serve(a.db, a.drawings, a.work, a.alphabet, a.port, not a.no_browser)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="qtm")
    p.add_argument("--db", default="qtm.sqlite", help="project database (default qtm.sqlite)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("ingest", help="register a PDF package and store text/geometry")
    s.add_argument("pdf")
    s.add_argument("--role", default="structural", choices=["structural", "architectural", "other"])
    s.add_argument("--geometry", help="comma-separated drawing numbers to store geometry for, or *")
    s.set_defaults(fn=_cmd_ingest)

    s = sub.add_parser("register", help="print the drawing register")
    s.set_defaults(fn=_cmd_register)

    s = sub.add_parser("exceptions", help="print open exceptions")
    s.add_argument("--severity", choices=["info", "warning", "error"])
    s.add_argument("--sheet")
    s.set_defaults(fn=_cmd_exceptions)

    s = sub.add_parser("check-dim", help="check a written dimension against two points on a sheet")
    s.add_argument("--sheet", required=True)
    s.add_argument("--written", type=float, required=True, help="written value in mm")
    s.add_argument("--p1", required=True, help="x,y in sheet points")
    s.add_argument("--p2", required=True, help="x,y in sheet points")
    s.add_argument("--source", default="operator", choices=["operator", "ocr", "text"])
    s.add_argument("--reference", default="")
    s.set_defaults(fn=_cmd_check_dim)

    s = sub.add_parser("trial", help="run a takeoff trial file and write reports")
    s.add_argument("spec")
    s.add_argument("--out", default="reports")
    s.set_defaults(fn=_cmd_trial)

    s = sub.add_parser("questions", help="list what the trial needs from you")
    s.add_argument("spec")
    s.set_defaults(fn=_cmd_questions)

    s = sub.add_parser("review", help="answer the trial's open questions one by one")
    s.add_argument("spec")
    s.add_argument("--out", default="reports")
    s.set_defaults(fn=_cmd_review)

    s = sub.add_parser("read-drawings", help="read the drawings and write the lift core trial file")
    s.add_argument("--out", default="trials/lift_core.generated.json")
    s.add_argument("--alphabet", default="alphabets/stronghold_romans.json",
                   help="learned letter shapes for the structural stroke text")
    s.set_defaults(fn=_cmd_read_drawings)

    s = sub.add_parser("app", help="open the live app: watch QTM read the drawings and correct it as it goes")
    s.add_argument("--drawings", default=".", help="folder with the PDF drawing sets")
    s.add_argument("--work", default="trials", help="folder for the generated trial file and your answers")
    s.add_argument("--alphabet", default=None, help="learned letter shapes (default: the one shipped with QTM)")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--no-browser", action="store_true")
    s.set_defaults(fn=_cmd_app)

    s = sub.add_parser("workbench", help="open the phase 1 workbench: take off any element on any sheet")
    s.add_argument("--drawings", default=".", help="folder with the PDF drawing sets")
    s.add_argument("--work", default="work", help="folder for the job, its history and exports")
    s.add_argument("--alphabet", default=None, help="learned letter shapes (default: the one shipped with QTM)")
    s.add_argument("--port", type=int, default=8766)
    s.add_argument("--no-browser", action="store_true")
    s.set_defaults(fn=_cmd_workbench)

    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
