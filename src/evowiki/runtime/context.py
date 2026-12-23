from dataclasses import dataclass
from datetime import datetime

from psycopg_pool import ConnectionPool

from evowiki.belief.theta import ThetaInfer
from evowiki.runtime.policy import SCHEMA_VERSION, PolicyBundle
from evowiki.store.policies import register_policy


@dataclass(frozen=True)
class RuntimeContext:
    policy: PolicyBundle

    @property
    def theta_infer(self) -> ThetaInfer:
        return self.policy.theta_infer


def prepare_runtime(pool: ConnectionPool, policy: PolicyBundle,
                    now: datetime) -> RuntimeContext:
    with pool.connection() as conn:
        register_policy(conn, policy.version_id, policy.document(), SCHEMA_VERSION, now)
    return RuntimeContext(policy)
