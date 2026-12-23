import pytest
from pydantic import ValidationError

from evowiki.belief.theta import ThetaInfer


def test_smax_bounds_and_consistency():
    d = ThetaInfer.default().model_dump()
    d["forgetting"]["S_max"] = 10.0
    with pytest.raises(ValidationError):
        ThetaInfer.model_validate(d)  # below 30
    d["forgetting"]["S_max"] = 40.0
    d["forgetting"]["S0_by_difficulty"][1] = 60.0
    with pytest.raises(ValidationError, match="S_max"):
        ThetaInfer.model_validate(d)  # below an S0
