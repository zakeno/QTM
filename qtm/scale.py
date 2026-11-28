"""Scale calibration and validation.

Principle (project brief): written dimensions win over scaled ones, and any
conflict is reported, never silently resolved.

A sheet's calibration is built from independent pieces of evidence:

1. Stated scale       - title block text, e.g. "1:100 @A1".
2. Sheet size         - the PDF page must match the stated paper size, else the
                        PDF is a reduced/enlarged print and the stated scale
                        no longer holds.
3. Print ruler        - the 0-50 mm check ruler printed on many title blocks;
                        confirms 1 PDF point really is 1/72 inch on the sheet.
4. Written dimensions - a written value (e.g. "200 THK") compared against the
                        same distance measured on the vector geometry.

Status rules:
- No usable stated scale (N.T.S., AS SHOWN, unreadable)  -> Unresolved.
- Any check that disagrees                               -> Unresolved + exception.
- Stated scale + sheet/ruler checks only                 -> Provisional.
- ...plus at least `min_written_checks` agreeing written
  dimensions                                             -> Verified.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

from .exception_register import QtmException, Severity
from .pdf_source import PT_TO_MM, Segment, Span
from .status import Status

ISO_A_SIZES_MM: dict[str, tuple[float, float]] = {
    "A0": (1189.0, 841.0),
    "A1": (841.0, 594.0),
    "A2": (594.0, 420.0),
    "A3": (420.0, 297.0),
    "A4": (297.0, 210.0),
}

SHEET_SIZE_TOL_MM = 2.0
RULER_TOL_REL = 0.002          # 0.2 %
WRITTEN_TOL_REL = 0.005        # 0.5 % of the written value ...
WRITTEN_TOL_PAPER_MM = 0.05    # ... or 0.05 mm on paper (CAD export rounding), whichever is larger


@dataclass(frozen=True)
class StatedScale:
    text: str
    ratio: float | None          # 100 for 1:100; None when not to scale
    paper: str | None            # "A1" etc.
    kind: str                    # "ratio" | "nts" | "as_shown" | "multiple" | "missing" | "unreadable"


_RATIO_RE = re.compile(r"1\s*:\s*(\d+(?:\.\d+)?)")
_PAPER_RE = re.compile(r"(?:^|[@\s])(A[0-4])\b", re.I)


def parse_scale(text: str | None) -> StatedScale:
    t = (text or "").strip()
    paper_m = _PAPER_RE.search(t)
    paper = paper_m.group(1).upper() if paper_m else None
    up = t.upper().replace(" ", "")
    if re.search(r"N\.?T\.?S\.?", up):
        return StatedScale(t, None, paper, "nts")
    if "ASSHOWN" in up:
        return StatedScale(t, None, paper, "as_shown")
    ratios = sorted({float(r) for r in _RATIO_RE.findall(t)})
    if len(ratios) == 1:
        return StatedScale(t, ratios[0], paper, "ratio")
    if len(ratios) > 1:  # e.g. "1:50, 1:100": each view must be calibrated separately
        return StatedScale(t, None, paper, "multiple")
    if not _PAPER_RE.sub("", t).strip(" @,"):
        return StatedScale(t, None, paper, "missing")   # only a paper size, no scale at all
    return StatedScale(t, None, paper, "unreadable")


@dataclass
class CheckResult:
    name: str
    passed: bool
    detail: str
    evidence: dict = field(default_factory=dict)


def check_sheet_size(width_pt: float, height_pt: float, paper: str) -> CheckResult:
    if paper not in ISO_A_SIZES_MM:
        return CheckResult("sheet_size", False, f"unknown paper size '{paper}'")
    w, h = sorted((width_pt * PT_TO_MM, height_pt * PT_TO_MM), reverse=True)
    W, H = ISO_A_SIZES_MM[paper]
    ok = abs(w - W) <= SHEET_SIZE_TOL_MM and abs(h - H) <= SHEET_SIZE_TOL_MM
    return CheckResult("sheet_size", ok,
                       f"page is {w:.1f} x {h:.1f} mm, {paper} is {W:.0f} x {H:.0f} mm",
                       {"page_mm": [round(w, 2), round(h, 2)], "paper_mm": [W, H]})


def find_print_ruler(spans: list[Span], segments: list[Segment],
                     labels_mm: tuple[int, ...] = (0, 10, 20, 30, 40, 50),
                     max_label_gap_pt: float = 250.0) -> CheckResult:
    """Locate a printed mm ruler from its numeric labels and nearest tick lines,
    then fit paper-mm against PDF points. Expect 72/25.4 pt per mm."""
    by_val: dict[int, list[Span]] = {v: [s for s in spans if s.text == str(v)] for v in labels_mm}
    first, last = labels_mm[0], labels_mm[-1]
    best = None
    for a in by_val[first]:
        for b in by_val[last]:
            d = math.hypot(b.cx - a.cx, b.cy - a.cy)
            if 0 < d < max_label_gap_pt and (best is None or d < best[2]):
                best = (a, b, d)
    if best is None:
        return CheckResult("print_ruler", False, "no print ruler found")
    a, b, d = best
    ux, uy = (b.cx - a.cx) / d, (b.cy - a.cy) / d

    def proj(x: float, y: float) -> float:
        return (x - a.cx) * ux + (y - a.cy) * uy

    pts: list[tuple[float, float]] = []  # (mm label, tick position along ruler in pt)
    for v in labels_mm:
        # label instance lying on the ruler line between the two end labels
        cands = [s for s in by_val[v]
                 if -5 <= proj(s.cx, s.cy) <= d + 5
                 and abs(-(s.cx - a.cx) * uy + (s.cy - a.cy) * ux) < 5]
        if len(cands) != 1:
            continue
        lab = cands[0]
        lp = proj(lab.cx, lab.cy)
        ticks = []
        for sg in segments:
            if sg.length < 2 or sg.length > 20:
                continue
            dx, dy = (sg.x1 - sg.x0) / sg.length, (sg.y1 - sg.y0) / sg.length
            if abs(dx * ux + dy * uy) > 0.05:      # tick must be perpendicular to the ruler
                continue
            mx, my = sg.mid
            if abs(-(mx - lab.cx) * uy + (my - lab.cy) * ux) > 25:
                continue
            tp = proj(mx, my)
            if abs(tp - lp) <= 4:
                ticks.append((abs(tp - lp), tp))
        if ticks:
            pts.append((float(v), min(ticks)[1]))
    if len(pts) < 3:
        return CheckResult("print_ruler", False, f"ruler labels found but only {len(pts)} ticks matched",
                           {"ticks": pts})
    # least-squares slope, pt per mm
    n = len(pts)
    mx = sum(p[0] for p in pts) / n
    my = sum(p[1] for p in pts) / n
    slope = sum((p[0] - mx) * (p[1] - my) for p in pts) / sum((p[0] - mx) ** 2 for p in pts)
    expected = 1 / PT_TO_MM
    factor = slope / expected
    ok = abs(factor - 1) <= RULER_TOL_REL
    return CheckResult("print_ruler", ok,
                       f"ruler reads {slope:.4f} pt/mm (expected {expected:.4f}); print factor {factor:.5f}",
                       {"ticks": pts, "pt_per_mm": slope, "factor": factor})


@dataclass(frozen=True)
class WrittenDimension:
    """A written value checked against geometry.

    measured_pt is the distance on the sheet in PDF points, taken from vector
    geometry (e.g. between two wall faces). source records who read the
    written value: 'operator', 'ocr', or 'text' (real PDF text).
    """
    written_mm: float
    measured_pt: float
    source: str
    reference: str = ""      # e.g. "S4.01 CW1 '200 THK'"
    bbox: tuple[float, float, float, float] | None = None


def check_written(dim: WrittenDimension, ratio: float) -> CheckResult:
    measured_mm = dim.measured_pt * PT_TO_MM * ratio
    tol = max(WRITTEN_TOL_REL * dim.written_mm, WRITTEN_TOL_PAPER_MM * ratio)
    diff = measured_mm - dim.written_mm
    ok = abs(diff) <= tol
    return CheckResult("written_dimension", ok,
                       f"written {dim.written_mm:g} mm, scaled {measured_mm:.1f} mm at 1:{ratio:g} "
                       f"(diff {diff:+.1f}, tol ±{tol:.1f})",
                       {"written_mm": dim.written_mm, "measured_pt": dim.measured_pt,
                        "scaled_mm": round(measured_mm, 2), "diff_mm": round(diff, 2),
                        "tol_mm": round(tol, 2), "source": dim.source, "reference": dim.reference,
                        "implied_ratio": round(dim.written_mm / (dim.measured_pt * PT_TO_MM), 3)
                        if dim.measured_pt else None})


@dataclass
class Calibration:
    sheet: str | None
    view: str
    stated: StatedScale
    status: Status
    mm_per_pt: float | None          # real-world mm per PDF point; None when unusable
    checks: list[CheckResult] = field(default_factory=list)

    def to_mm(self, pt: float) -> float:
        if self.mm_per_pt is None:
            raise ValueError(f"sheet {self.sheet} view {self.view} has no usable scale ({self.stated.text!r})")
        return pt * self.mm_per_pt


def calibrate(stated_text: str | None, page_size_pt: tuple[float, float], *,
              sheet: str | None = None, view: str = "sheet", page_index: int | None = None,
              ruler: CheckResult | None = None,
              written: list[WrittenDimension] | None = None,
              min_written_checks: int = 2) -> tuple[Calibration, list[QtmException]]:
    stated = parse_scale(stated_text)
    excs: list[QtmException] = []
    checks: list[CheckResult] = []

    def exc(code: str, sev: Severity, msg: str, ev: dict | None = None, bbox=None) -> None:
        excs.append(QtmException(code, sev, msg, sheet=sheet, page_index=page_index,
                                 bbox=bbox, evidence=ev or {}))

    if stated.kind != "ratio":
        msg = {"nts": "sheet is marked not to scale; nothing may be measured from it",
               "as_shown": "scale is 'AS SHOWN'; each view needs its own calibration",
               "multiple": f"sheet states several scales ({stated.text!r}); each view needs its own calibration",
               "missing": "no scale is stated; nothing may be measured from this sheet",
               "unreadable": f"stated scale {stated.text!r} could not be read"}[stated.kind]
        exc(f"CAL_{stated.kind.upper()}", Severity.ERROR if stated.kind == "unreadable" else Severity.WARNING, msg)
        return Calibration(sheet, view, stated, Status.UNRESOLVED, None, checks), excs

    conflict = False
    if stated.paper:
        c = check_sheet_size(*page_size_pt, stated.paper)
        checks.append(c)
        if not c.passed:
            conflict = True
            exc("CAL_SHEET_SIZE", Severity.ERROR,
                f"stated '{stated.text}' but {c.detail}; the PDF is not at full size", c.evidence)
    else:
        exc("CAL_NO_PAPER_SIZE", Severity.WARNING,
            f"stated scale {stated.text!r} has no paper size; sheet size not checked")

    if ruler is not None:
        checks.append(ruler)
        if not ruler.passed and ruler.evidence.get("factor") is not None:
            conflict = True
            exc("CAL_RULER", Severity.ERROR, f"print ruler disagrees: {ruler.detail}", ruler.evidence)
        elif not ruler.passed:
            exc("CAL_RULER_NOT_FOUND", Severity.INFO, ruler.detail)

    agreeing = 0
    for dim in written or []:
        c = check_written(dim, stated.ratio)
        checks.append(c)
        if c.passed:
            agreeing += 1
        else:
            conflict = True
            exc("CAL_WRITTEN_CONFLICT", Severity.ERROR,
                f"{dim.reference or 'written dimension'}: {c.detail}", c.evidence, dim.bbox)

    mm_per_pt = stated.ratio * PT_TO_MM
    if conflict:
        status = Status.UNRESOLVED
    elif agreeing >= min_written_checks:
        status = Status.VERIFIED
    else:
        status = Status.PROVISIONAL
        exc("CAL_NOT_VERIFIED", Severity.WARNING,
            f"scale 1:{stated.ratio:g} rests on the stated scale; {agreeing} of "
            f"{min_written_checks} written-dimension checks done", {"agreeing": agreeing})
    return Calibration(sheet, view, stated, status, mm_per_pt if status is not Status.UNRESOLVED else None,
                       checks), excs
