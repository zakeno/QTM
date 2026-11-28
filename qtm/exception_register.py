"""Exception register: every problem the system finds is recorded, never silently resolved."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Severity(str, Enum):
    INFO = "info"          # worth knowing, no action needed
    WARNING = "warning"    # result can stand but is weakened (e.g. Provisional)
    ERROR = "error"        # result cannot be used until the operator resolves it


@dataclass
class QtmException:
    code: str
    severity: Severity
    message: str
    sheet: str | None = None          # drawing number, when known
    page_index: int | None = None     # 0-based page in the source PDF
    bbox: tuple[float, float, float, float] | None = None  # sheet coords (pt)
    evidence: dict[str, Any] = field(default_factory=dict)

    def describe(self) -> str:
        where = self.sheet or (f"page {self.page_index + 1}" if self.page_index is not None else "package")
        return f"[{self.severity.value.upper()}] {self.code} @ {where}: {self.message}"


class ExceptionRegister:
    def __init__(self) -> None:
        self.items: list[QtmException] = []

    def add(self, exc: QtmException) -> QtmException:
        self.items.append(exc)
        return exc

    def extend(self, excs: list[QtmException]) -> None:
        self.items.extend(excs)

    def by_code(self, code: str) -> list[QtmException]:
        return [e for e in self.items if e.code == code]

    def errors(self) -> list[QtmException]:
        return [e for e in self.items if e.severity is Severity.ERROR]

    def __len__(self) -> int:
        return len(self.items)

    def __iter__(self):
        return iter(self.items)
