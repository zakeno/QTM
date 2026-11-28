"""Concrete volume of reinforced concrete walls, measured in lifts.

Python does all arithmetic; every input carries its source and status, and
each result is only as strong as its weakest input (see status.Status.weakest).

Plan geometry is given as wall pieces (length x thickness) that together cover
the wall plan area once: for a closed core, the operator/trial decides which
walls own the corners (stated in the trial file), so corners are never
counted twice. The check `plan_area_check` compares the pieces against
outer-minus-inner rectangle area when both are known.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ..exception_register import QtmException, Severity
from ..status import Status


@dataclass(frozen=True)
class Value:
    value: float
    unit: str
    status: Status
    source: str               # e.g. "A1001 text '2,100 INNER SHAFT'"


@dataclass(frozen=True)
class WallPiece:
    mark: str
    length_m: Value
    thickness_m: Value
    lifts: frozenset[str] | None = None   # None = every lift; else only these lifts
    part: str = "core"                    # "core" pieces must tile the core plan; others are tails/extensions

    def applies(self, lift: str) -> bool:
        return self.lifts is None or lift in self.lifts


@dataclass(frozen=True)
class Lift:
    name: str
    base_rl: Value
    top_rl: Value
    grade: str | None = None        # e.g. "N50"; reported beside the volume, does not affect its status
    grade_status: Status = Status.UNRESOLVED


@dataclass(frozen=True)
class Opening:
    wall: str
    lift: str
    width_m: Value
    height_m: Value
    count: Value


@dataclass
class LiftResult:
    wall: str
    lift: str
    height_m: float
    gross_m3: float
    openings_m3: float
    net_m3: float
    status: Status
    grade: str | None
    grade_status: Status
    inputs: list[str] = field(default_factory=list)   # sources used
    issues: list[str] = field(default_factory=list)   # errors that made this result Unresolved


def plan_area(pieces: list[WallPiece]) -> tuple[float, Status]:
    area = sum(p.length_m.value * p.thickness_m.value for p in pieces)
    st = Status.weakest(*[s for p in pieces for s in (p.length_m.status, p.thickness_m.status)])
    return area, st


def plan_area_check(pieces: list[WallPiece], outer: tuple[float, float], inner: tuple[float, float],
                    tol_m2: float = 1e-6) -> QtmException | None:
    """The 'core' pieces must cover outer-minus-inner exactly once (no corner counted twice or missed)."""
    expected = outer[0] * outer[1] - inner[0] * inner[1]
    got, _ = plan_area([p for p in pieces if p.part == "core"])
    if abs(got - expected) > tol_m2:
        return QtmException("QTY_PLAN_AREA_MISMATCH", Severity.ERROR,
                            f"wall pieces give {got:.4f} m2 but outer-inner rectangles give {expected:.4f} m2",
                            evidence={"pieces_m2": got, "rectangles_m2": expected, "scope": "all"})
    return None


def wall_concrete(pieces: list[WallPiece], lifts: list[Lift], openings: list[Opening],
                  thickness_m: Value) -> tuple[list[LiftResult], list[QtmException]]:
    """One result per wall mark per lift."""
    excs: list[QtmException] = []
    lift_names = {l.name for l in lifts}
    marks = list(dict.fromkeys(p.mark for p in pieces))
    for o in openings:
        if o.lift not in lift_names:
            excs.append(QtmException("QTY_OPENING_NO_LIFT", Severity.ERROR,
                                     f"opening in {o.wall} refers to unknown lift {o.lift!r}",
                                     evidence={"wall": o.wall}))
        if o.wall not in marks:
            excs.append(QtmException("QTY_OPENING_NO_WALL", Severity.ERROR,
                                     f"opening refers to unknown wall {o.wall!r}",
                                     evidence={"lift": o.lift} if o.lift in lift_names else {"scope": "all"}))
    results: list[LiftResult] = []
    for l in lifts:
        h = l.top_rl.value - l.base_rl.value
        if h <= 0:
            excs.append(QtmException("QTY_NEGATIVE_HEIGHT", Severity.ERROR,
                                     f"lift {l.name}: top RL {l.top_rl.value} not above base RL {l.base_rl.value}",
                                     evidence={"lift": l.name}))
        for mark in marks:
            mine = [p for p in pieces if p.mark == mark and p.applies(l.name)]
            if not mine:
                continue
            area, area_status = plan_area(mine)
            ops = [o for o in openings if o.lift == l.name and o.wall == mark]
            op = sum(o.width_m.value * o.height_m.value * o.count.value for o in ops) * thickness_m.value
            for o in ops:
                if o.height_m.value > h:
                    excs.append(QtmException("QTY_OPENING_TALLER_THAN_LIFT", Severity.ERROR,
                                             f"opening in {mark} ({o.height_m.value} m) taller than lift {l.name} ({h:.3f} m)",
                                             evidence={"wall": mark, "lift": l.name}))
            statuses = [area_status, l.base_rl.status, l.top_rl.status, thickness_m.status]
            statuses += [s for o in ops for s in (o.width_m.status, o.height_m.status, o.count.status)]
            srcs = list(dict.fromkeys([p.length_m.source for p in mine] + [l.base_rl.source, l.top_rl.source]
                                      + [o.width_m.source for o in ops]))
            gross = area * h
            results.append(LiftResult(mark, l.name, h, gross, op, gross - op, Status.weakest(*statuses),
                                      l.grade, l.grade_status, srcs))
    return results, excs


def apply_errors(results: list, excs: list[QtmException], quantity: str = "concrete") -> list:
    """A result is Unresolved when any ERROR names it.

    An exception names results through its evidence: "wall" and/or "lift" pick
    the matching results (a missing key matches any), and "scope": "all" picks
    every result. Errors that name no wall, lift or scope are about inputs,
    whose own status already reaches the results."""
    for e in excs:
        if e.severity is not Severity.ERROR:
            continue
        ev = e.evidence or {}
        if ev.get("only", quantity) != quantity:     # e.g. a formwork-only problem
            continue
        wall, lift = ev.get("wall"), ev.get("lift")
        if ev.get("scope") != "all" and wall is None and lift is None:
            continue
        for r in results:
            if (wall is None or r.wall == wall) and (lift is None or r.lift == lift):
                r.status = Status.UNRESOLVED
                if e.code not in r.issues:
                    r.issues.append(e.code)
    return results


def by_wall(results: list[LiftResult]) -> dict[str, float]:
    out: dict[str, float] = {}
    for r in results:
        out[r.wall] = out.get(r.wall, 0.0) + r.net_m3
    return out


def totals(results: list[LiftResult]) -> dict[str, float]:
    """Verified total only includes Verified lifts; the rest are reported separately."""
    out = {s.value: 0.0 for s in Status}
    for r in results:
        out[r.status.value] += r.net_m3
    return out
