"""Drawing register extraction from title blocks.

Title blocks differ between consultants, so fields are located with a
*template*: each field is found by its printed label (e.g. "Drawing Number")
and its value is read from a region positioned relative to that label.
Positions are in sheet coordinates (see pdf_source), so rotated CAD exports
work the same as unrotated ones.

Nothing is guessed: a label that cannot be found, or two sources that
disagree, become entries in the exception register.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .exception_register import QtmException, Severity
from .pdf_source import Span
from .status import Status


@dataclass(frozen=True)
class FieldRule:
    label: str
    # value region relative to the label: x from label.x0, y from label.y1
    dx0: float
    dx1: float
    dy0: float
    dy1: float
    joiner: str = " "


@dataclass(frozen=True)
class TitleBlockTemplate:
    name: str
    fields: dict[str, FieldRule]
    required: tuple[str, ...]
    revision_schedule_label: str | None = None
    # A second place on the sheet that repeats the drawing number, used as a cross-check.
    crosscheck_drawing_number: FieldRule | None = None
    drawing_number_pattern: str = r"^[A-Z]{1,3}\d{1,2}\.\d{2}$"
    # Field labels are only searched inside this part of the sheet, as fractions
    # (x0, y0, x1, y1) of sheet width/height. Stops a drawing list or schedule
    # elsewhere on the sheet that repeats a label (e.g. "DRAWING NO.") from
    # being taken for the title block. Cross-check labels are searched sheet-wide.
    label_zone: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)


# Derived from the Stronghold Engineers A1 title block (Casula set, 2026).
STRONGHOLD_A1 = TitleBlockTemplate(
    name="stronghold_a1",
    fields={
        "drawing_number": FieldRule("Drawing Number", -15, 80, 0, 40),
        "revision": FieldRule("Revision", -5, 70, 0, 40),
        "project_number": FieldRule("Project Number", -5, 85, 0, 40),
        "scale": FieldRule("Scale", -5, 110, 0, 22),
        "title": FieldRule("Drawing Title", -10, 260, 0, 118),
        "status": FieldRule("Status", -5, 260, 0, 45),
    },
    required=("drawing_number", "revision", "title", "scale"),
    revision_schedule_label="Revision Schedule",
    label_zone=(0.80, 0.0, 1.0, 1.0),
    crosscheck_drawing_number=FieldRule("Drawing No:", 0, 120, 0, 20),
)


# Derived from the Texco Design A1 title block (Casula architectural set, 2026).
TEXCO_A1 = TitleBlockTemplate(
    name="texco_a1",
    fields={
        "drawing_number": FieldRule("DRAWING NO.", -5, 90, 0, 35),
        "revision": FieldRule("REVISION NO.", -5, 90, 0, 35),
        "title": FieldRule("DRAWING TITLE :", -10, 250, 0, 35),
        "scale": FieldRule("PAPER", -5, 40, 0, 90),
    },
    required=("drawing_number", "revision", "title", "scale"),
    revision_schedule_label=None,
    crosscheck_drawing_number=FieldRule("Drawing No:", 100, 160, -12, 2),
    drawing_number_pattern=r"^[A-Z]{1,3}\d{4}$",
    label_zone=(0.70, 0.85, 1.0, 1.0),
)

TEMPLATES: tuple[TitleBlockTemplate, ...] = (STRONGHOLD_A1, TEXCO_A1)


def choose_template(spans: list[Span], page_size: tuple[float, float] | None = None,
                    templates: tuple[TitleBlockTemplate, ...] = TEMPLATES) -> TitleBlockTemplate | None:
    """The template whose required labels are all present exactly once (inside its label zone).
    None if no template fits, or if more than one does (ambiguous)."""
    fits = [t for t in templates
            if all(len(find_label(spans, t.fields[f].label, _abs_zone(t, page_size))) == 1
                   for f in t.required)]
    return fits[0] if len(fits) == 1 else None


@dataclass
class RevisionEntry:
    rev: str
    description: str
    date: str | None


@dataclass
class SheetRecord:
    page_index: int
    drawing_number: str | None = None
    revision: str | None = None
    title: str | None = None
    scale_text: str | None = None
    project_number: str | None = None
    status_text: str | None = None
    revision_history: list[RevisionEntry] = field(default_factory=list)
    sources: dict[str, list[tuple[float, float, float, float]]] = field(default_factory=dict)
    status: Status = Status.UNRESOLVED
    template: str = ""

    @property
    def discipline_prefix(self) -> str | None:
        if not self.drawing_number:
            return None
        m = re.match(r"^([A-Z]+)", self.drawing_number)
        return m.group(1) if m else None


def _norm(s: str) -> str:
    return " ".join(s.split()).casefold()


Zone = tuple[float, float, float, float]  # absolute sheet coords


def find_label(spans: list[Span], label: str, zone: Zone | None = None) -> list[Span]:
    key = _norm(label)
    return [s for s in spans if _norm(s.text) == key
            and (zone is None or (zone[0] <= s.cx <= zone[2] and zone[1] <= s.cy <= zone[3]))]


def _abs_zone(t: "TitleBlockTemplate", page_size: tuple[float, float] | None) -> Zone | None:
    if page_size is None:
        return None
    w, h = page_size
    z = t.label_zone
    return (z[0] * w, z[1] * h, z[2] * w, z[3] * h)


def _in_region(s: Span, label: Span, rule: FieldRule) -> bool:
    x0, x1 = label.bbox[0] + rule.dx0, label.bbox[0] + rule.dx1
    y0, y1 = label.bbox[3] + rule.dy0, label.bbox[3] + rule.dy1
    return x0 <= s.cx <= x1 and y0 <= s.cy <= y1


def read_field(spans: list[Span], rule: FieldRule,
               zone: Zone | None = None) -> tuple[str | None, list[Span], str | None]:
    """Return (value, value_spans, problem). problem is None when the read is clean."""
    labels = find_label(spans, rule.label, zone)
    if not labels:
        return None, [], f"label '{rule.label}' not found"
    if len(labels) > 1:
        return None, [], f"label '{rule.label}' found {len(labels)} times"
    label = labels[0]
    vals = [s for s in spans if s is not label and _in_region(s, label, rule)]
    if not vals:
        return None, [], f"no value under label '{rule.label}'"
    vals.sort(key=lambda s: (round(s.cy), s.bbox[0]))
    return rule.joiner.join(s.text for s in vals), vals, None


_REV_RE = re.compile(r"^[A-Z0-9]{1,3}$")
_DATE_RE = re.compile(r"^[0-9-]{1,2}\.[0-9-]{1,2}\.\d{2,4}$")


def read_revision_schedule(spans: list[Span], label_text: str,
                           zone: Zone | None = None) -> tuple[list[RevisionEntry], str | None]:
    labels = find_label(spans, label_text, zone)
    if len(labels) != 1:
        return [], f"label '{label_text}' found {len(labels)} times"
    lab = labels[0]
    x_lo, x_hi = lab.bbox[0] - 5, lab.bbox[0] + 260
    rev_cells = [s for s in spans
                 if lab.bbox[0] - 5 <= s.bbox[0] <= lab.bbox[0] + 15
                 and lab.bbox[3] + 10 < s.cy < lab.bbox[3] + 250
                 and _REV_RE.match(s.text)]
    rows: list[RevisionEntry] = []
    for cell in sorted(rev_cells, key=lambda s: s.cy):
        same_row = [s for s in spans if s is not cell and abs(s.cy - cell.cy) < 2.5
                    and x_lo <= s.cx <= x_hi]
        same_row.sort(key=lambda s: s.bbox[0])
        date = next((s.text for s in same_row if _DATE_RE.match(s.text)), None)
        desc = next((s.text for s in same_row if len(s.text) > 3 and not _DATE_RE.match(s.text)), "")
        rows.append(RevisionEntry(rev=cell.text, description=desc, date=date))
    return rows, None


def extract_sheet(spans: list[Span], page_index: int,
                  template: TitleBlockTemplate = STRONGHOLD_A1,
                  page_size: tuple[float, float] | None = None) -> tuple[SheetRecord, list[QtmException]]:
    rec = SheetRecord(page_index=page_index, template=template.name)
    zone = _abs_zone(template, page_size)
    excs: list[QtmException] = []

    def exc(code: str, sev: Severity, msg: str, **ev) -> None:
        excs.append(QtmException(code, sev, msg, sheet=rec.drawing_number,
                                 page_index=page_index, evidence=ev))

    values: dict[str, str | None] = {}
    for name, rule in template.fields.items():
        val, vspans, problem = read_field(spans, rule, zone)
        values[name] = val
        rec.sources[name] = [s.bbox for s in vspans]
        if problem and name in template.required:
            exc("TB_FIELD_MISSING", Severity.ERROR, f"{name}: {problem}", field=name)

    rec.drawing_number = values.get("drawing_number")
    rec.revision = values.get("revision")
    rec.title = values.get("title")
    rec.scale_text = values.get("scale")
    rec.project_number = values.get("project_number")
    rec.status_text = values.get("status")
    # re-tag exceptions now that the drawing number may be known
    for e in excs:
        e.sheet = rec.drawing_number

    crosschecks_done = 0
    if rec.drawing_number and not re.match(template.drawing_number_pattern, rec.drawing_number):
        exc("TB_DRAWING_NUMBER_FORMAT", Severity.WARNING,
            f"drawing number '{rec.drawing_number}' does not match the expected pattern",
            pattern=template.drawing_number_pattern)

    if template.crosscheck_drawing_number and rec.drawing_number:
        other, _, problem = read_field(spans, template.crosscheck_drawing_number)
        if problem:
            exc("TB_CROSSCHECK_MISSING", Severity.WARNING,
                f"could not cross-check drawing number: {problem}")
        elif _norm(other) != _norm(rec.drawing_number):
            exc("TB_DRAWING_NUMBER_CONFLICT", Severity.ERROR,
                f"title block says '{rec.drawing_number}' but '{template.crosscheck_drawing_number.label}' says '{other}'",
                title_block=rec.drawing_number, other=other)
        else:
            crosschecks_done += 1

    if template.revision_schedule_label and rec.revision:
        rows, problem = read_revision_schedule(spans, template.revision_schedule_label, zone)
        rec.revision_history = rows
        if problem or not rows:
            exc("TB_REVISION_SCHEDULE_MISSING", Severity.WARNING,
                f"could not read revision schedule: {problem or 'no rows'}")
        elif _norm(rows[-1].rev) != _norm(rec.revision):
            exc("TB_REVISION_CONFLICT", Severity.ERROR,
                f"title block revision '{rec.revision}' but latest revision schedule entry is '{rows[-1].rev}'",
                title_block=rec.revision, schedule=[r.rev for r in rows])
        else:
            crosschecks_done += 1

    if any(e.severity is Severity.ERROR for e in excs):
        rec.status = Status.UNRESOLVED
    elif crosschecks_done >= 1 and not any(e.severity is Severity.WARNING for e in excs):
        rec.status = Status.VERIFIED
    else:
        rec.status = Status.PROVISIONAL
    return rec, excs


def package_checks(records: list[SheetRecord]) -> list[QtmException]:
    """Checks across the whole drawing package."""
    excs: list[QtmException] = []
    seen: dict[str, SheetRecord] = {}
    for r in records:
        if not r.drawing_number:
            continue
        key = _norm(r.drawing_number)
        if key in seen:
            seen[key].status = Status.UNRESOLVED
            r.status = Status.UNRESOLVED
            excs.append(QtmException(
                "REG_DUPLICATE_DRAWING", Severity.ERROR,
                f"drawing {r.drawing_number} appears on pages {seen[key].page_index + 1} and {r.page_index + 1}",
                sheet=r.drawing_number, page_index=r.page_index,
                evidence={"pages": [seen[key].page_index, r.page_index],
                          "revisions": [seen[key].revision, r.revision]}))
        else:
            seen[key] = r
    return excs
