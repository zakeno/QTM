"""Quantity / result statuses.

Rule from the project brief: only VERIFIED results may enter verified totals.
PROVISIONAL and UNRESOLVED results are always reported separately.
"""
from __future__ import annotations

from enum import Enum


class Status(str, Enum):
    VERIFIED = "Verified"
    PROVISIONAL = "Provisional"
    UNRESOLVED = "Unresolved"

    @staticmethod
    def weakest(*statuses: "Status") -> "Status":
        """A result is only as strong as its weakest input."""
        order = [Status.UNRESOLVED, Status.PROVISIONAL, Status.VERIFIED]
        if not statuses:
            raise ValueError("at least one status is required")
        return min(statuses, key=order.index)


def counts_in_verified_total(status: Status) -> bool:
    return status is Status.VERIFIED
