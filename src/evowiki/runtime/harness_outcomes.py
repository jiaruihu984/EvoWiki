"""Harness observation points as the change list shows them: the h_ rows and the code patch
rows (`forgep:`) both read their outcome series through here."""

from typing import Any

from evowiki.store import harness_rsi
from evowiki.teach.contracts import AnchorDelta, OutcomeOut
from evowiki.teach.layer2.outcomes import NOTE_ROLLBACK_BLOCKED, UNIT_B, effect_line

ROLLBACK_REFUSED = "rollback_refused"     # observation note: confirmed harmful, its undo was refused
MAX_SHOWN_POINTS = 20


def points(obs: list[harness_rsi.ObsRow], prefix: str) -> list[OutcomeOut]:
    """The observation points as outcome points, oldest first; a refused rollback reads as one a
    newer change held back (`effect_line`'s NOTE_ROLLBACK_BLOCKED). `prefix`: the row id's."""
    return [OutcomeOut(change_id=prefix + o.change_id, at=o.at, verdict=o.verdict,
                       deltas=tuple(AnchorDelta.model_validate(d) for d in o.deltas),
                       note=NOTE_ROLLBACK_BLOCKED if o.note == ROLLBACK_REFUSED else o.note)
            for o in obs]


def outcome_fields(obs: list[harness_rsi.ObsRow], *, prefix: str, rolled_back: bool
                   ) -> dict[str, Any]:
    """ChangeOut's outcome / effect / effect_line from observation points (none: {}), as the h_
    rows carry them; a code patch row (`forgep:`) uses it for its harness observation points."""
    pts = points(obs, prefix)
    if not pts:
        return {}
    return {"outcome": pts[-1].verdict, "effect": tuple(pts[-MAX_SHOWN_POINTS:]),
            "effect_line": effect_line(pts[-1], rolled_back=rolled_back, unit=UNIT_B)}
