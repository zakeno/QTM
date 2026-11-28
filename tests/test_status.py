import pytest

from qtm.status import Status, counts_in_verified_total


def test_weakest_status_wins():
    assert Status.weakest(Status.VERIFIED, Status.PROVISIONAL) is Status.PROVISIONAL
    assert Status.weakest(Status.VERIFIED, Status.UNRESOLVED, Status.PROVISIONAL) is Status.UNRESOLVED
    assert Status.weakest(Status.VERIFIED) is Status.VERIFIED


def test_weakest_needs_input():
    with pytest.raises(ValueError):
        Status.weakest()


def test_only_verified_counts_in_verified_totals():
    assert counts_in_verified_total(Status.VERIFIED)
    assert not counts_in_verified_total(Status.PROVISIONAL)
    assert not counts_in_verified_total(Status.UNRESOLVED)
