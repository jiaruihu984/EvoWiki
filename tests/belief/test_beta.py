from datetime import datetime, timedelta
from math import exp

import pytest
from pydantic import ValidationError

from evowiki.belief.beta import Belief


def test_mastery():
    b = Belief(alpha=3.0, beta=1.0, stability=10.0, last_recall_ts=None)
    assert b.mastery == pytest.approx(0.75)


def test_recall_without_history_is_one(t0):
    assert Belief(alpha=1, beta=1, stability=5, last_recall_ts=None).recall(t0) == 1.0


def test_recall_decays_exponentially(t0):
    b = Belief(alpha=1, beta=1, stability=10.0, last_recall_ts=t0)
    assert b.recall(t0 + timedelta(days=5)) == pytest.approx(exp(-0.5))


def test_belief_is_immutable():
    b = Belief(alpha=1, beta=1, stability=5, last_recall_ts=None)
    with pytest.raises(ValidationError):
        b.alpha = 2.0


def test_belief_rejects_naive_last_recall_ts():
    with pytest.raises(ValidationError):
        Belief(alpha=1, beta=1, stability=5, last_recall_ts=datetime(2026, 10, 1))  # noqa: DTZ001
