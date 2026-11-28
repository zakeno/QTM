"""Wall formwork (contact area), measured per wall per lift.

Python does all arithmetic; every input carries its source and status, and each
result is only as strong as its weakest input. The conventions that a quantity
surveyor would choose (is the shaft face formed floor to floor? are openings
deducted? are reveals added? is the outside of the pit formed?) are inputs too,
so the operator decides them and they show on every result.

Faces of one wall:
- "shaft": the face inside the lift shaft. No slab covers it, so by default it
  is formed for the full lift height (floor to floor).
- "outer": the outside face, formed up to the slab soffit in the to-soffit
  convention (the slab is formed separately).
- "end": a stop-end where a wall finishes (end of a tail or extension).
- "abutment": a strip of an outer face covered by another wall that runs into it
  (entered with a negative count, so it is deducted).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ..exception_register import QtmException, Severity
from ..status import Status
from .walls import Opening, Value


@dataclass(frozen=True)
class Face:
    mark: str
    kind: str                              # shaft | outer | end
    length_m: Value
    lifts: frozenset[str] | None = None
    count: float = 1.0                     # 2 for both sides of a tail; -1 for an abutment

    def applies(self, lift: str) -> bool:
        return self.lifts is None or lift in self.lifts


@dataclass(frozen=True)
class FormLift:
    name: str
    full_m: Value        # base to the next floor
    soffit_m: Value      # base to the underside of the slab above (the same as full_m where there is none)


@dataclass(frozen=True)
class Rules:
    shaft_full_height: Value       # 1 = shaft face formed floor to floor, 0 = to soffit like the outside
    deduct_openings: Value         # 1 = opening areas come off both faces
    reveals: Value                 # 1 = jambs and head of each opening are added
    pit_outer_formed: Value        # 1 = outside of the pit walls formed, 0 = poured against the ground
    pit_lift: str = "PIT"


@dataclass
class FormResult:
    wall: str
    lift: str
    shaft_m2: float
    outer_m2: float
    ends_m2: float
    openings_m2: float          # deducted
    reveals_m2: float           # added
    net_m2: float
    status: Status
    inputs: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)


def _flag(v: Value, name: str, excs: list[QtmException]) -> bool:
    if v.value not in (0.0, 1.0):
        excs.append(QtmException("FW_RULE_NOT_YES_NO", Severity.ERROR,
                                 f"formwork rule {name} is {v.value:g}; it must be 1 (yes) or 0 (no)",
                                 evidence={"scope": "all"}))
    return v.value == 1.0


def wall_formwork(faces: list[Face], lifts: list[FormLift], openings: list[Opening], thickness_m: Value,
                  rules: Rules, convention: str) -> tuple[list[FormResult], list[QtmException]]:
    """One result per wall mark per lift. convention: full_height | to_soffit."""
    excs: list[QtmException] = []
    shaft_full = _flag(rules.shaft_full_height, "shaft_full_height", excs)
    deduct = _flag(rules.deduct_openings, "deduct_openings", excs)
    reveals = _flag(rules.reveals, "reveals", excs)
    pit_outer = _flag(rules.pit_outer_formed, "pit_outer_formed", excs)
    rule_statuses = [rules.shaft_full_height.status, rules.deduct_openings.status, rules.reveals.status,
                     rules.pit_outer_formed.status]
    marks = list(dict.fromkeys(f.mark for f in faces))
    out: list[FormResult] = []
    for l in lifts:
        for mark in marks:
            mine = [f for f in faces if f.mark == mark and f.applies(l.name)]
            if not mine:
                continue
            outer_h = l.full_m if convention == "full_height" else l.soffit_m
            shaft_h = l.full_m if (convention == "full_height" or shaft_full) else l.soffit_m
            outside = 0.0 if (l.name == rules.pit_lift and not pit_outer) else 1.0
            area = {"shaft": 0.0, "outer": 0.0, "end": 0.0}
            for f in mine:
                h = shaft_h.value if f.kind == "shaft" else outer_h.value * outside
                area[f.kind] += f.length_m.value * f.count * h
            ops = [o for o in openings if o.wall == mark and o.lift == l.name]
            op_area = sum(o.width_m.value * o.height_m.value * o.count.value for o in ops)
            # an opening goes through the wall: it comes off the shaft face and the outer face
            openings_m2 = 2 * op_area if deduct else 0.0
            reveals_m2 = (sum((2 * o.height_m.value + o.width_m.value) * o.count.value for o in ops)
                          * thickness_m.value) if reveals else 0.0
            net = area["shaft"] + area["outer"] + area["end"] - openings_m2 + reveals_m2
            statuses = [f.length_m.status for f in mine] + [shaft_h.status, outer_h.status] + rule_statuses
            if ops:
                statuses += [thickness_m.status] + [s for o in ops for s in
                                                    (o.width_m.status, o.height_m.status, o.count.status)]
            srcs = list(dict.fromkeys([f.length_m.source for f in mine] + [shaft_h.source, outer_h.source]))
            out.append(FormResult(mark, l.name, area["shaft"], area["outer"], area["end"], openings_m2, reveals_m2,
                                  net, Status.weakest(*statuses), srcs))
            if net < 0:
                excs.append(QtmException("FW_NEGATIVE_AREA", Severity.ERROR,
                                         f"{mark} {l.name}: formwork comes out negative ({net:.3f} m2)",
                                         evidence={"wall": mark, "lift": l.name}))
    return out, excs


def totals(results: list[FormResult]) -> dict[str, float]:
    out = {s.value: 0.0 for s in Status}
    for r in results:
        out[r.status.value] += r.net_m2
    return out


def by_wall(results: list[FormResult]) -> dict[str, float]:
    out: dict[str, float] = {}
    for r in results:
        out[r.wall] = out.get(r.wall, 0.0) + r.net_m2
    return out
