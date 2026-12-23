import hashlib
import json
from dataclasses import dataclass
from typing import Any

from evowiki.belief.theta import ThetaInfer

SCHEMA_VERSION = "theta-v1"


@dataclass(frozen=True)
class PolicyBundle:
    """θ_infer parameters, identified by a content hash (plan decision 4)."""

    theta_infer: ThetaInfer
    version_id: str

    @staticmethod
    def _doc(ti: ThetaInfer) -> dict[str, Any]:
        return {"theta_infer": ti.model_dump(mode="json")}

    @classmethod
    def of(cls, ti: ThetaInfer) -> "PolicyBundle":
        blob = json.dumps(cls._doc(ti), sort_keys=True, separators=(",", ":"))
        return cls(ti, "pv_" + hashlib.sha256(blob.encode()).hexdigest()[:12])

    @classmethod
    def default(cls) -> "PolicyBundle":
        return cls.of(ThetaInfer.default())

    def document(self) -> dict[str, Any]:
        return self._doc(self.theta_infer)
