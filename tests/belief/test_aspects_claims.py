"""Wrong-answer claims in K: slip sets aside part of a wrong answer, learned adds a weak positive;
a refuted resolution takes the claim back exactly, a confirmed one keeps it."""

from datetime import UTC, datetime, timedelta

import pytest

from evowiki.belief.aspects import (
    AspectK,
    AspectRejected,
    Claim,
    DefineConcept,
    Observe,
    ResolveClaim,
)
from evowiki.goals.contracts import Aspect, Observation, cell_id
from evowiki.teach.contracts import InferParams
from evowiki.teach.infer_paths import set_
from evowiki.teach.predict import predict_outcomes
from evowiki.wikiapp.llm import ASPECT_CONFIG_V1

T0 = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)
A = next(iter(Aspect))
CELL = cell_id("c", A)


def _obs(eid, hours, pol, kind="check"):
    return Observe(event_id=eid, ts=T0 + timedelta(hours=hours), observation=Observation(
        cell=CELL, polarity=pol, strength=1.0, kind=kind, evidence_ref="r",
        quote="会" if kind == "self" else None))


def _claim(eid, claim, source="w1", hours=1):
    return Claim(event_id=eid, ts=T0 + timedelta(hours=hours), claim=claim, cell=CELL,
                 source_event_id=source)


def _resolve(eid, claim_id, outcome, hours=2):
    return ResolveClaim(event_id=eid, ts=T0 + timedelta(hours=hours), claim_event_id=claim_id,
                        outcome=outcome)


def _k(*events, infer=None):
    cfg = ASPECT_CONFIG_V1 if infer is None else ASPECT_CONFIG_V1.with_infer(infer)
    k = AspectK(cfg)
    k.apply(DefineConcept(event_id="dc", ts=T0, concept_id="c", aspects=tuple(Aspect)))
    for ev in events:
        k.apply(ev)
    return k


def _ab(k):
    c = k._cells[CELL]
    return c.a, c.b


def test_slip_sets_aside_its_share_of_the_wrong_answer_and_refuted_takes_it_back():
    before = _ab(_k(_obs("w1", 0, "~")))
    k = _k(_obs("w1", 0, "~"), _claim("cl", "slip"))
    a, b = _ab(k)
    assert a == pytest.approx(before[0] * 0.7) and b == pytest.approx(before[1] * 0.7)
    assert k.open_claims(CELL) == ("cl",)
    refuted = _k(_obs("w1", 0, "~"), _claim("cl", "slip"), _resolve("r", "cl", "refuted"))
    assert _ab(refuted) == pytest.approx(before) and refuted.open_claims(CELL) == ()
    confirmed = _k(_obs("w1", 0, "~"), _claim("cl", "slip"), _resolve("r", "cl", "confirmed"))
    assert _ab(confirmed) == pytest.approx((a, b)) and confirmed.open_claims(CELL) == ()


def test_learned_adds_a_weak_positive_until_refuted():
    base = _ab(_k(_obs("w1", 0, "-")))
    k = _k(_obs("w1", 0, "-"), _claim("cl", "learned"))
    assert _ab(k) == pytest.approx((base[0] + 0.3, base[1]))
    k2 = _k(_obs("w1", 0, "-"), _claim("cl", "learned"), _resolve("r", "cl", "refuted"))
    assert _ab(k2) == pytest.approx(base)


def test_the_trust_levels_come_from_theta_infer():
    inf = set_(set_(InferParams(), "evidence_weight.slip_claim", 1.0),
               "evidence_weight.learned_claim", 0.0)
    before = _ab(_k(_obs("w1", 0, "~"), infer=inf))
    assert _ab(_k(_obs("w1", 0, "~"), _claim("cl", "slip"), infer=inf)) == pytest.approx((0, 0))
    assert _ab(_k(_obs("w1", 0, "~"), _claim("cl", "learned"), infer=inf)) == pytest.approx(before)


@pytest.mark.parametrize("events, why", [
    ((_obs("w1", 0, "+"), _claim("cl", "slip")), "not a wrong test answer"),
    ((_obs("w1", 0, "-", kind="self"), _claim("cl", "slip")), "not a wrong test answer"),
    ((_obs("w1", 0, "~"), _claim("cl", "slip", source="nope")), "not a wrong test answer"),
    ((_obs("w1", 0, "~"), _claim("cl", "slip"), _claim("cl2", "learned")), "already claimed"),
    ((_obs("w1", 0, "~"), _claim("cl", "slip"), _resolve("r", "cl", "confirmed"),
      _resolve("r2", "cl", "refuted")), "no open claim"),
])
def test_claims_fail_closed(events, why):
    with pytest.raises(AspectRejected, match=why):
        _k(*events)


def test_copy_and_fingerprint_carry_open_claims():
    k = _k(_obs("w1", 0, "~"), _claim("cl", "slip"))
    c = k.copy()
    assert c.to_json() == k.to_json() and c.open_claims(CELL) == ("cl",)
    assert '"claimed"' in k.to_json() and '"claimed"' not in _k(_obs("w1", 0, "~")).to_json()


def test_a_confirmation_question_is_predicted_under_its_claim_kind():
    events = [DefineConcept(event_id="dc", ts=T0, concept_id="c", aspects=tuple(Aspect))]
    for i in range(8):                                   # 8 slips, each "confirmed" by a new miss
        events += [_obs(f"w{i}", 3 * i, "~"), _claim(f"cl{i}", "slip", f"w{i}", 3 * i + 1),
                   _obs(f"c{i}", 3 * i + 2, "~"), _resolve(f"r{i}", f"cl{i}", "refuted", 3 * i + 2)]
    out = predict_outcomes(events, ASPECT_CONFIG_V1, InferParams(), {"c": "d1"})
    kinds = {o.event_id: o.prior_kind for o in out}
    assert all(kinds[f"c{i}"] == "slip_claim" for i in range(8))
    assert all(kinds[f"w{i}"] != "slip_claim" for i in range(8))


# ---- confidence after a right choice answer (vague / guess amend it in place) ----

def _view(k, cell=CELL, at=T0 + timedelta(hours=3)):
    b, m = k.belief(cell, at), k.memory(cell)
    return (round(b.m, 9), round(b.direct, 9), round(b.inferred_pos, 9), b.band,
            m.stability, m.difficulty, m.last_tested, m.relearning)


def test_vague_keeps_part_of_the_right_answer_and_reviews_it_as_hard():
    from evowiki.belief import memory
    from evowiki.belief.aspects import CHOICE_RIGHT_DISCOUNT, CONFIDENCE_KEEP
    plain = _k(_obs("w0", 0, "-"), _obs("r1", 1, "+"))
    k = _k(_obs("w0", 0, "-"), _obs("r1", 1, "+"), _claim("cv", "vague", "r1", hours=1))
    before = _k(_obs("w0", 0, "-"))
    da = _ab(plain)[0] - _ab(before)[0]
    assert _ab(k) == pytest.approx((_ab(before)[0] + CONFIDENCE_KEEP["vague"] * da, _ab(before)[1]))
    m0 = before.memory(CELL)
    s, d = memory.review(m0.stability, m0.difficulty, m0.last_tested, "~", T0 + timedelta(hours=1),
                         scale=1.0)
    assert k.memory(CELL).stability == pytest.approx(max(m0.stability, s * CHOICE_RIGHT_DISCOUNT))
    assert k.memory(CELL).difficulty == pytest.approx(d)
    assert k.memory(CELL).difficulty > plain.memory(CELL).difficulty   # Hard, not Good
    assert k.memory(CELL).last_tested == T0 + timedelta(hours=1)       # still a test


def _proc(eid, pol="+"):
    return Observe(event_id=eid, ts=T0, observation=Observation(
        cell=cell_id("c", Aspect.PROCEDURE), polarity=pol, strength=1.0, kind="check",
        evidence_ref="r"))


@pytest.mark.parametrize("level, keep", [("vague", 0.7), ("guess", 0.0)])
def test_what_the_right_answer_inferred_is_scaled_too(level, keep):
    proc = cell_id("c", Aspect.PROCEDURE)
    plain = _k(_proc("r1"))
    k = _k(_proc("r1"), Claim(event_id="cl", ts=T0, claim=level, cell=proc, source_event_id="r1"))
    inferred = {c: v.inferred["r1"] for c, v in plain._cells.items() if "r1" in v.inferred}
    assert inferred                                    # procedure infers notation / term
    assert {c: v.inferred.get("r1") for c, v in k._cells.items() if c in inferred} == {
        c: (pytest.approx([x * keep for x in v]) if keep else None) for c, v in inferred.items()}


def test_guess_is_no_test_and_no_evidence():
    before = _k(_obs("w0", 0, "-"))
    k = _k(_obs("w0", 0, "-"), _obs("r1", 1, "+"), _claim("cg", "guess", "r1", hours=1))
    assert all(_view(k, c) == _view(before, c) for c in k._cells)    # as if never answered
    assert k.open_miss(CELL) == before.open_miss(CELL)


def test_guess_cannot_lift_the_band():
    """Right answers build a cell to likely; the one that would make it known is a guess."""
    runs = [_obs(f"r{i}", i, "+") for i in range(6)]
    for n in range(1, 6):
        k_n, k_next = _k(*runs[:n]), _k(*runs[:n + 1])
        if k_n.belief(CELL, T0).band != k_next.belief(CELL, T0).band:
            break
    lifted = k_next.belief(CELL, T0 + timedelta(hours=6)).band
    guessed = _k(*runs[:n + 1], _claim("cg", "guess", f"r{n}", hours=n))
    assert guessed.belief(CELL, T0 + timedelta(hours=6)).band != lifted
    assert _view(guessed) == _view(k_n)


@pytest.mark.parametrize("events, why", [
    ((_obs("w1", 0, "-"), _claim("cv", "vague")), "not the latest right choice answer"),
    ((_obs("r1", 0, "+", kind="recall"), _claim("cv", "vague", "r1")), "not the latest right"),
    ((_obs("r1", 0, "+"), _obs("r2", 1, "-"), _claim("cv", "vague", "r1")), "not the latest right"),
    ((_obs("r1", 0, "+"), _claim("cv", "vague", "r1"), _claim("cg", "guess", "r1")),
     "not the latest right"),
])
def test_confidence_fails_closed(events, why):
    with pytest.raises(AspectRejected, match=why):
        _k(*events)


def test_confidence_survives_copy_and_replay():
    k = _k(_obs("r1", 0, "+"))
    c = k.copy()
    c.apply(_claim("cg", "guess", "r1"))
    assert c.to_json() == _k(_obs("r1", 0, "+"), _claim("cg", "guess", "r1")).to_json()
    assert k.belief(CELL, T0).direct > 0 and c.belief(CELL, T0).direct == 0   # the copy only
