"""F6 (first part): turn an element's measurements and fields into quantities, with the working in words.

Python does every number. Each quantity line carries its sum written out (for example
"2.100 m x 0.200 m x 3.000 m = 1.2600 m3") and the status of its weakest input.
Phase 1 rules here are the plain measurement rules; the project rule set (F11) decides
the opening deduction threshold and whether formwork deducts openings.
"""
from __future__ import annotations

import math

RANK = {"Verified": 0, "Provisional": 1, "Unresolved": 2}
AREA_TYPES = {"slab", "stair", "lid", "pit", "footing", "pad", "pile cap"}
SOFFIT_TYPES = {"slab", "stair", "lid"}


def weakest(*statuses) -> str:
    s = [x for x in statuses if x]
    return max(s, key=lambda x: RANK[x]) if s else "Verified"


def f3(x: float) -> str:
    return f"{x:,.3f}"


class Calc:
    def __init__(self):
        self.lines: list[dict] = []       # {"package", "what", "unit", "qty", "sum", "status"}
        self.issues: list[str] = []

    def add(self, package, what, unit, qty, sum_text, status):
        self.lines.append({"package": package, "what": what, "unit": unit, "qty": round(qty, 6),
                           "sum": sum_text, "status": status})

    def total(self, package: str, unit: str) -> float:
        return sum(l["qty"] for l in self.lines if l["package"] == package and l["unit"] == unit)


def field(el: dict, key: str):
    f = (el.get("fields") or {}).get(key)
    if not f or f.get("value") in (None, ""):
        return None, "Unresolved"
    return f["value"], ("Verified" if f.get("status") == "Verified" else "Provisional")


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def element_quantities(el: dict, ms: list[dict], rules: dict) -> Calc:
    """el: element with 'fields'; ms: its live measurements; rules: {key: (value, status)}."""
    c = Calc()
    t = el["type"]
    plans = [m for m in ms if m["role"] == "plan" and m["area_m2"] is not None]
    lengths = [m for m in ms if m["role"] == "length" and m["length_m"] is not None]
    counts = [m for m in ms if m["role"] == "count"]
    openings = [m for m in ms if m["role"] == "opening"]
    mstat = weakest(*[m["status"] for m in plans + lengths + counts])

    def get(key, unit_div=1.0):
        v, s = field(el, key)
        v = num(v)
        return (v / unit_div if v is not None else None), s

    area = sum(m["area_m2"] for m in plans)
    perim = sum(m["perimeter_m"] or 0 for m in plans)
    length = sum(m["length_m"] for m in lengths)
    n_count = sum(m["count"] or 0 for m in counts)
    a_txt = " + ".join(f3(m["area_m2"]) for m in plans) or "0"
    l_txt = " + ".join(f3(m["length_m"]) for m in lengths) or "0"

    def number():
        if counts:
            return n_count, "counted on the drawing", weakest(*[m["status"] for m in counts])
        v, s = get("number")
        if v is not None:
            return v, "number typed", s
        return 1, "one", "Verified"

    if t in AREA_TYPES:
        key = "thickness_mm" if t in ("slab", "stair", "lid", "pit") else "depth_mm"
        d, ds = get(key, 1000)
        if not plans:
            c.issues.append("measure its plan area")
        elif d is None:
            c.issues.append(f"enter its {key.split('_')[0]}")
        else:
            n, ntxt, ns = number() if t in ("pad", "pile cap") and counts else (1, "", "Verified")
            c.add("Pour", "concrete", "m3", area * d * n, f"area {a_txt} m2 x {key.split('_')[0]} {d:.3f} m"
                  + (f" x {n:g} no." if n != 1 else "") + f" = {area * d * n:.4f} m3", weakest(mstat, ds, ns))
            if t in SOFFIT_TYPES:
                c.add("Form", "soffit", "m2", area, f"plan area {a_txt} m2", mstat)
            c.add("Form", "edges" if t in SOFFIT_TYPES else "sides", "m2", perim * d * n,
                  f"perimeter {f3(perim)} m x {d:.3f} m" + (f" x {n:g} no." if n != 1 else "") + f" = {perim * d * n:.4f} m2",
                  weakest(mstat, ds, ns))
    elif t == "wall":
        th, ts = get("thickness_mm", 1000)
        h, hs = get("height_m")
        if h is None:
            c.issues.append("enter its height")
        elif plans:
            c.add("Pour", "concrete", "m3", area * h, f"plan area {a_txt} m2 x height {h:.3f} m = {area * h:.4f} m3",
                  weakest(mstat, hs))
            junction = sum(m.get("junction_m") or 0 for m in plans)
            if junction > 0:
                c.add("Form", "faces and ends", "m2", (perim - junction) * h,
                      f"(plan perimeter {f3(perim)} m less {f3(junction)} m where it meets other walls) x height {h:.3f} m"
                      f" = {(perim - junction) * h:.4f} m2", weakest(mstat, hs))
            else:
                c.add("Form", "faces and ends", "m2", perim * h, f"plan perimeter {f3(perim)} m x height {h:.3f} m = {perim * h:.4f} m2",
                      weakest(mstat, hs))
        elif lengths and th is not None:
            c.add("Pour", "concrete", "m3", length * th * h,
                  f"{l_txt} m x {th:.3f} m x {h:.3f} m = {length * th * h:.4f} m3", weakest(mstat, ts, hs))
            c.add("Form", "both faces", "m2", 2 * length * h, f"2 x {f3(length)} m x {h:.3f} m = {2 * length * h:.4f} m2",
                  weakest(mstat, hs))
        else:
            c.issues.append("measure its length (or plan area) and enter its thickness")
        if openings and h is not None:
            _openings(c, el, openings, th, rules)
    elif t == "column":
        h, hs = get("height_m")
        w, ws = get("width_mm", 1000)
        dp, dps = get("depth_mm", 1000)
        dia, dis = get("diameter_mm", 1000)
        n, ntxt, ns = number()
        if h is None:
            c.issues.append("enter its height")
        elif dia is not None:
            a = math.pi * dia * dia / 4
            c.add("Pour", "concrete", "m3", n * a * h, f"{n:g} no. x pi x {dia:.3f}^2/4 x {h:.3f} m = {n * a * h:.4f} m3",
                  weakest(dis, hs, ns))
            c.add("Form", "round column", "m2", n * math.pi * dia * h, f"{n:g} no. x pi x {dia:.3f} m x {h:.3f} m = {n * math.pi * dia * h:.4f} m2",
                  weakest(dis, hs, ns))
        elif w is not None and dp is not None:
            c.add("Pour", "concrete", "m3", n * w * dp * h, f"{n:g} no. x {w:.3f} x {dp:.3f} m x {h:.3f} m = {n * w * dp * h:.4f} m3",
                  weakest(ws, dps, hs, ns))
            c.add("Form", "sides", "m2", n * 2 * (w + dp) * h, f"{n:g} no. x 2 x ({w:.3f} + {dp:.3f}) m x {h:.3f} m = {n * 2 * (w + dp) * h:.4f} m2",
                  weakest(ws, dps, hs, ns))
        elif plans:
            # with a count, the plan outline is one typical column, repeated for each one counted
            nn = n if counts or el["fields"].get("number") else 1
            xn = f" x {nn:g} no." if nn != 1 else ""
            c.add("Pour", "concrete", "m3", area * h * nn, f"plan area {a_txt} m2 x height {h:.3f} m{xn} = {area * h * nn:.4f} m3",
                  weakest(mstat, hs, ns))
            c.add("Form", "sides", "m2", perim * h * nn, f"perimeter {f3(perim)} m x {h:.3f} m{xn} = {perim * h * nn:.4f} m2",
                  weakest(mstat, hs, ns))
        else:
            c.issues.append("enter its size (width and depth, or diameter)")
    elif t in ("beam", "band beam", "strip footing", "upstand", "kerb"):
        w, ws = get("width_mm", 1000)
        if t in ("upstand", "kerb"):
            dp, dps = get("height_m")
        else:
            dp, dps = get("depth_mm", 1000)
        if not lengths:
            c.issues.append("measure its length")
        elif w is None or dp is None:
            c.issues.append("enter its width and depth")
        else:
            s = weakest(mstat, ws, dps)
            c.add("Pour", "concrete", "m3", length * w * dp, f"{l_txt} m x {w:.3f} m x {dp:.3f} m = {length * w * dp:.4f} m3", s)
            if t in ("beam", "band beam"):
                c.add("Form", "soffit and sides", "m2", length * (w + 2 * dp),
                      f"{f3(length)} m x ({w:.3f} + 2 x {dp:.3f}) m = {length * (w + 2 * dp):.4f} m2", s)
            else:
                c.add("Form", "both sides", "m2", 2 * length * dp, f"2 x {f3(length)} m x {dp:.3f} m = {2 * length * dp:.4f} m2", s)
    elif t == "pile":
        dia, dis = get("diameter_mm", 1000)
        L, ls = get("length_m")
        n, ntxt, ns = number()
        if dia is None or L is None:
            c.issues.append("enter its diameter and length")
        else:
            a = math.pi * dia * dia / 4
            c.add("Pour", "concrete", "m3", n * a * L, f"{n:g} no. x pi x {dia:.3f}^2/4 x {L:.3f} m = {n * a * L:.4f} m3",
                  weakest(dis, ls, ns))
    elif t == "opening":
        pass
    return c


def _openings(c: Calc, el, openings, th, rules):
    """Deduct openings from a wall by the project's rule."""
    thr, thr_s = rules.get("deduct_openings_over_m2", (None, "Unresolved"))
    if thr is None:
        c.issues.append("set the opening deduction rule (Rules)")
        return
    thr = float(thr)
    for m in openings:
        a = m["area_m2"] or 0
        n = m["count"] or 1
        if a * 1.0 <= thr:
            c.add("Pour", f"opening {m['label'] or ''} not deducted", "m3", 0.0,
                  f"{a:.3f} m2 is not over the {thr:g} m2 rule", thr_s)
            continue
        if th is not None:
            c.add("Pour", f"less opening {m['label'] or ''}".strip(), "m3", -n * a * th,
                  f"- {n:g} x {m['dims']} x {th:.3f} m = -{n * a * th:.4f} m3", weakest(m["status"], thr_s))
        fw, fws = rules.get("formwork_deducts_openings", (None, "Unresolved"))
        if fw in (True, "yes", "Yes", 1):
            c.add("Form", f"less opening {m['label'] or ''}".strip(), "m2", -2 * n * a,
                  f"- 2 faces x {n:g} x {a:.3f} m2 = -{2 * n * a:.4f} m2", weakest(m["status"], fws))
        elif fw is None:
            c.issues.append("say whether formwork deducts openings (Rules)")
