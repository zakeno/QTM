"""F9: one click writes an .xlsx in the layout of Zahoor's Casula Bill of Quantities.

Tabs: BOQ (his layout: item, description, unit, quantity, rate in yellow, amount; sections and
subtotals by element and level), Reo Detail (bar by bar, as his Column Reo Detail), Detail (every
quantity line with its sum and source), one tab per group, Questions (the exception register),
Rules. Numbers are values in Detail; every BOQ quantity and total is a live formula on Detail, so
it can be audited in Excel. Only Verified quantities go in the BOQ quantity column; Provisional
and Unresolved are shown beside it, never in the total.
"""
from __future__ import annotations

import re
import time
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

NAVY = PatternFill("solid", fgColor="FF1F3864")
BLUE = PatternFill("solid", fgColor="FFD9E1F2")
YELLOW = PatternFill("solid", fgColor="FFFFFF00")
GREY = PatternFill("solid", fgColor="FFF2F2F2")
WHITE_B = Font(bold=True, color="FFFFFFFF")
BOLD = Font(bold=True)
SECTION_ORDER = ["pile", "pile cap", "pad", "footing", "strip footing", "column", "wall", "pit", "lid",
                 "slab", "beam", "band beam", "stair", "upstand", "kerb", "opening", "other"]
UNIT_SHOW = {"m3": "m³", "m2": "m²", "kg": "t"}
WHAT = {"Pour": "Supply, place, compact and cure {grade} concrete to {things}",
        "Form": "Formwork to {things}",
        "Reo": "Supply, cut, bend and fix {bar} reinforcement to {things}"}


def _safe_sheet_title(name: str, used: set) -> str:
    t = re.sub(r"[\[\]\*\?/\\:]", " ", name)[:28].strip() or "Group"
    base, n = t, 2
    while t.lower() in used:
        t = f"{base[:25]} {n}"
        n += 1
    used.add(t.lower())
    return t


def plural(t: str) -> str:
    return {"pile cap": "pile caps", "strip footing": "strip footings", "band beam": "band beams"}.get(t, t + "s")


def export(state: dict, job_title: str, path: Path, sheets_used: list[str]) -> Path:
    els = state["elements"]
    wb = Workbook()
    boq = wb.active
    boq.title = "BOQ"
    detail = wb.create_sheet("Detail")
    reo = wb.create_sheet("Reo Detail")

    # ---------- Detail: one row per quantity line ----------
    head = ["Element", "Type", "Sub-type", "Level", "Zone", "Package", "Item", "Unit", "Quantity", "Status",
            "Working", "Sheets and revisions", "Drawing files", "How measured", "Confirmed by", "Confirmed at", "Grade", "Rules used (value, status, source)", "Grid location"]
    detail.append(head)
    for c in detail[1]:
        c.fill, c.font = NAVY, WHITE_B
    for e in els:
        srcs = sorted({f"{m['sheet']} rev {m['revision'] or '?'}" for m in e["measurements"] if m["kind"] != "typed"})
        files = sorted({(m["file_sha256"] or "")[:12] for m in e["measurements"] if m["file_sha256"]})
        how = sorted({f"{m['kind']} ({m['how']})" for m in e["measurements"]})
        grade = (e["fields"].get("grade") or {}).get("value") or ""
        ru = "; ".join(f"{k} = {v['value']} ({v['status']}{', ' + v['source'] if v['source'] else ''})"
                       for k, v in (e.get("rules_used") or {}).items() if v["value"] is not None)
        for l in e["lines"]:
            detail.append([e["name"], e["type"], e["subtype"] or "", e["level"] or "", e["zone"] or "", l["package"],
                           l["what"], l["unit"], l["qty"], e["status"], l["sum"], "; ".join(srcs), "; ".join(files),
                           "; ".join(how), e["confirmed_by"] or "", e["confirmed_at"] or "", grade, ru,
                           ((e.get("grid") or {}).get("text") or "") + (f" on {e['grid']['sheet']}" if (e.get("grid") or {}).get("sheet") else "")])
    n_detail = detail.max_row
    for col, w in zip("ABCDEFGHIJKLMNOPQRS", (16, 12, 14, 14, 10, 9, 26, 6, 12, 12, 60, 30, 16, 22, 12, 18, 8, 80, 22)):
        detail.column_dimensions[col].width = w
    detail.freeze_panes = "A2"
    rng = lambda col: f"Detail!${col}$2:${col}${max(n_detail, 2)}"

    # ---------- BOQ in his layout ----------
    boq["A1"] = job_title
    boq["A1"].font = BOLD
    boq["A2"] = "Bill of Quantities – taken off in the QTM workbench"
    boq["A2"].font = BOLD
    boq["A3"] = f"Drawings: {', '.join(sheets_used) if sheets_used else '-'}. Written {time.strftime('%d-%m-%Y %H:%M')}."
    boq["A4"] = ("Net quantities (no wastage, laps beyond those measured, chairs or tie wire) – allow in rates. "
                 "Enter rates in yellow cells. Only Verified quantities are in the Quantity column; Provisional and "
                 "Unresolved are shown to the right and are not in any total.")
    for i, h in enumerate(["Item", "Description", "Unit", "Quantity", "Rate ($)", "Amount ($)", "Provisional", "Unresolved"], 1):
        c = boq.cell(row=6, column=i, value=h)
        c.fill, c.font = NAVY, WHITE_B
    for col, w in zip("ABCDEFGH", (8, 78, 7, 12, 10, 15, 12, 12)):
        boq.column_dimensions[col].width = w
    boq.freeze_panes = "A7"
    r = 7
    subtotal_cells = []
    types_present = [t for t in SECTION_ORDER if any(e["type"] == t and e["lines"] for e in els)]
    for si, t in enumerate(types_present):
        sec = chr(ord("A") + si)
        boq.cell(row=r, column=2, value=f"SECTION {sec} – {plural(t).upper()}")
        for c in range(1, 9):
            boq.cell(row=r, column=c).fill = NAVY
        boq.cell(row=r, column=2).font = WHITE_B
        r += 1
        levels = sorted({e["level"] or "" for e in els if e["type"] == t and e["lines"]}, key=_level_key)
        for li, lv in enumerate(levels, 1):
            these = [e for e in els if e["type"] == t and (e["level"] or "") == lv and e["lines"]]
            boq.cell(row=r, column=1, value=f"{sec}{li}")
            boq.cell(row=r, column=2, value=f"{plural(t).upper()} – {lv.upper() or 'NO LEVEL GIVEN'}  ({len(these)} no.)")
            for c in range(1, 9):
                boq.cell(row=r, column=c).fill = BLUE
                boq.cell(row=r, column=c).font = BOLD
            r += 1
            first = r
            k = 1
            for pkg in ("Pour", "Form", "Reo"):
                units = sorted({l["unit"] for e in these for l in e["lines"] if l["package"] == pkg})
                for unit in units:
                    grades = sorted({(e["fields"].get("grade") or {}).get("value") or "" for e in these}) if pkg == "Pour" else [""]
                    for g in grades:
                        desc = WHAT[pkg].format(grade=g or "", things=plural(t), bar="").replace("  ", " ")
                        crit = [f'{rng("B")},"{t}"', f'{rng("D")},"{lv}"', f'{rng("F")},"{pkg}"', f'{rng("H")},"{unit}"']
                        if pkg == "Pour":
                            crit.append(f'{rng("Q")},"{g}"')     # "" matches elements with no grade yet
                        div = "/1000" if unit == "kg" else ""
                        boq.cell(row=r, column=1, value=f"{sec}{li}.{k}")
                        boq.cell(row=r, column=2, value=desc)
                        boq.cell(row=r, column=3, value=UNIT_SHOW[unit])
                        for col, st in ((4, "Verified"), (7, "Provisional"), (8, "Unresolved")):
                            boq.cell(row=r, column=col, value=f'=SUMIFS({rng("I")},{",".join(crit)},{rng("J")},"{st}"){div}')
                            boq.cell(row=r, column=col).number_format = "#,##0.000"
                        boq.cell(row=r, column=5).fill = YELLOW
                        boq.cell(row=r, column=6, value=f"=D{r}*E{r}")
                        boq.cell(row=r, column=6).number_format = "#,##0.00"
                        for col in (7, 8):
                            boq.cell(row=r, column=col).fill = GREY
                        r += 1
                        k += 1
            boq.cell(row=r, column=2, value=f"Subtotal – {plural(t).title()} {lv}".strip())
            boq.cell(row=r, column=2).font = BOLD
            boq.cell(row=r, column=6, value=f"=SUM(F{first}:F{r - 1})")
            boq.cell(row=r, column=6).font = BOLD
            subtotal_cells.append(f"F{r}")
            r += 2
    boq.cell(row=r, column=2, value="TOTAL (Verified quantities × rates)").font = BOLD
    boq.cell(row=r, column=6, value="=" + "+".join(subtotal_cells) if subtotal_cells else 0).font = BOLD
    r += 2
    boq.cell(row=r, column=2, value="Totals by status (check against the app)").font = BOLD
    r += 1
    for pkg, unit in (("Pour", "m3"), ("Form", "m2"), ("Reo", "kg")):
        boq.cell(row=r, column=2, value=f"{ {'Pour': 'Concrete', 'Form': 'Formwork', 'Reo': 'Reinforcement'}[pkg]} – all elements")
        boq.cell(row=r, column=3, value=UNIT_SHOW[unit])
        div = "/1000" if unit == "kg" else ""
        for col, st in ((4, "Verified"), (7, "Provisional"), (8, "Unresolved")):
            boq.cell(row=r, column=col, value=f'=SUMIFS({rng("I")},{rng("F")},"{pkg}",{rng("H")},"{unit}",{rng("J")},"{st}"){div}')
            boq.cell(row=r, column=col).number_format = "#,##0.000"
        r += 1
    for row in boq.iter_rows(min_row=7, max_row=r, min_col=2, max_col=2):
        row[0].alignment = Alignment(wrap_text=True, vertical="top")

    # ---------- Reo Detail (bar by bar) ----------
    reo.append(["Level", "Element", "Item", "Bar", "No. of bars", "Length (m)", "kg/m", "Weight (kg)", "Status", "Working"])
    for c in reo[1]:
        c.fill, c.font = NAVY, WHITE_B
    for e in els:
        for b in e.get("bars", []):
            reo.append([e["level"] or "", e["name"], b["label"], b["bar"], b["count"], b["length_m"], b["kg_per_m"], None,
                        b["status"], b.get("how", "")])
            n = reo.max_row
            reo.cell(row=n, column=8, value=f"=E{n}*F{n}*G{n}").number_format = "#,##0.00"
    for col, w in zip("ABCDEFGHIJ", (11, 12, 40, 7, 11, 11, 8, 12, 12, 50)):
        reo.column_dimensions[col].width = w
    reo.freeze_panes = "A2"

    # ---------- one tab per group ----------
    used = {"boq", "detail", "reo detail", "questions", "rules"}
    for g in state["groups"]:
        ws = wb.create_sheet(_safe_sheet_title(f"{g['name']}", used))
        ws.append([f"Group: {g['name']}"])
        ws["A1"].font = BOLD
        ws.append(["Element", "Type", "Level", "Status", "Concrete (m3)", "Formwork (m2)", "Reo (kg)"])
        for c in ws[2]:
            c.fill, c.font = NAVY, WHITE_B
        mine = [e for e in els if e["id"] in g["elements"]]
        for e in mine:
            ws.append([e["name"], e["type"], e["level"] or "", e["status"],
                       e["totals"]["Pour"].get("m3", 0), e["totals"]["Form"].get("m2", 0), e["totals"]["Reo"].get("kg", 0)])
        n = ws.max_row
        ws.append(["Total (all statuses)", "", "", "", f"=SUM(E3:E{max(n, 3)})", f"=SUM(F3:F{max(n, 3)})", f"=SUM(G3:G{max(n, 3)})"])
        ws.append(["Verified only", "", "", "", f'=SUMIFS(E3:E{max(n, 3)},D3:D{max(n, 3)},"Verified")',
                   f'=SUMIFS(F3:F{max(n, 3)},D3:D{max(n, 3)},"Verified")', f'=SUMIFS(G3:G{max(n, 3)},D3:D{max(n, 3)},"Verified")'])
        for col, w in zip("ABCDEFG", (18, 14, 14, 12, 14, 14, 12)):
            ws.column_dimensions[col].width = w

    # ---------- Pours: as the concrete will be ordered ----------
    pours = [g for g in state["groups"] if g["kind"] == "pour"]
    if pours:
        po = wb.create_sheet("Pours")
        used.add("pours")
        po.append(["Pour", "Grade", "Level", "Elements", "Verified (m3)", "Provisional (m3)", "Unresolved (m3)", "Problem"])
        for c in po[1]:
            c.fill, c.font = NAVY, WHITE_B
        for g in pours:
            t = g["totals"].get("Pour", {})
            po.append([g["name"], g.get("grade") or "", ", ".join(g.get("levels") or []), len(g["elements"]),
                       t.get("Verified", 0), t.get("Provisional", 0), t.get("Unresolved", 0), g.get("problem") or ""])
        for col, w in zip("ABCDEFGH", (24, 10, 14, 10, 14, 15, 15, 40)):
            po.column_dimensions[col].width = w

    # ---------- Questions (exception register) and Rules ----------
    q = wb.create_sheet("Questions")
    q.append(["Element", "Status", "What QTM needs from you"])
    for c in q[1]:
        c.fill, c.font = NAVY, WHITE_B
    for e in els:
        for t in e["todo"]:
            q.append([e["name"], e["status"], t])
    q.column_dimensions["A"].width, q.column_dimensions["B"].width, q.column_dimensions["C"].width = 18, 12, 100
    ru = wb.create_sheet("Rules")
    ru.append(["Group", "Rule", "Applies to", "Value", "Status", "Where it came from"])
    for c in ru[1]:
        c.fill, c.font = NAVY, WHITE_B
    for v in state["rules"]:
        val = "not set" if v["value"] is None else (("yes" if v["value"] else "no") if v["kind"] == "yesno" else v["value"])
        ru.append([v["group"], v["label"], "whole job" if v["scope"] == "project" else f"{v['scope']} {v['scope_key']}",
                   val, v["status"], v["source"] or ("QTM asks: not on the drawings" if v["value"] is None else "")])
    for col, w in zip("ABCDEF", (12, 60, 16, 30, 12, 90)):
        ru.column_dimensions[col].width = w

    wb.move_sheet("Reo Detail", offset=-0)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def _level_key(lv: str):
    u = lv.upper()
    if not u:
        return (9, 0)
    if "PIT" in u:
        return (0, 0)
    if "GROUND" in u:
        return (1, 0)
    m = re.search(r"(\d+)", u)
    if "LEVEL" in u and m:
        return (2, int(m.group(1)))
    if "TERRACE" in u:
        return (3, 0)
    if "ROOF" in u:
        return (4, 0)
    return (5, 0)
