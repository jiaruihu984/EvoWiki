"""K fixes from the 2026-12-17 audit (§5.2, §5.3): a miss takes 「会」 back, a refuted claim is taken
back from a 「不会」's aside, one answer counts once per cell, right answers never shorten the
schedule, and FSRS sees the stretched time the schedule uses."""

from datetime import UTC, datetime, timedelta

import pytest

from evowiki.belief.aspects import (
    AspectK,
    Claim,
    Declare,
    DefineConcept,
    Observe,
    PageRead,
    ResolveClaim,
)
from evowiki.goals.contracts import Aspect, Band, Observation, cell_id
from evowiki.wikiapp.llm import ASPECT_CONFIG_V1

T0 = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)
P, N, T = (cell_id("c", a) for a in (Aspect.PROCEDURE, Aspect.NOTATION, Aspect.TERM))


def _ob(eid, cell, pol, hours=0.0, kind="check", ref=None):
    return Observe(event_id=eid, ts=T0 + timedelta(hours=hours), observation=Observation(
        cell=cell, polarity=pol, strength=1.0, kind=kind, evidence_ref=ref or f"check:p:{eid}"))


def _k(*events, defs=(("c", ()),), cfg=ASPECT_CONFIG_V1):
    k = AspectK(cfg)
    for c, pre in defs:
        k.apply(DefineConcept(event_id=f"d{c}", ts=T0, concept_id=c, aspects=tuple(Aspect),
                              prereqs=pre))
    for ev in events:
        k.apply(ev)
    return k


def test_a_counted_miss_takes_know_back():
    k = _k(Declare(event_id="dk", ts=T0, cell=P, value="know"),
           *(_ob(f"m{i}", P, "-", hours=1 + i) for i in range(3)))
    b = k.belief(P, T0 + timedelta(hours=4))
    assert b.declared is None and b.band is Band.GAP


def test_a_refuted_claim_leaves_nothing_behind_a_dont():
    k = _k(_ob("w1", P, "-"),
           Claim(event_id="cl", ts=T0, claim="learned", cell=P, source_event_id="w1"),
           Declare(event_id="dd", ts=T0, cell=P, value="dont"),
           ResolveClaim(event_id="rc", ts=T0, claim_event_id="cl", outcome="refuted"),
           Declare(event_id="dn", ts=T0, cell=P, value=None))
    assert k.belief(P, T0).m == pytest.approx(_k(_ob("w1", P, "-")).belief(P, T0).m)


def test_one_review_card_counts_once_on_each_cell():
    ref = "review:p:s:rv1"
    k = _k(*(_ob(f"x{i}", c, "+", kind="recall", ref=ref) for i, c in enumerate((P, N, T))))
    assert k.belief(T, T0).inferred_pos == 0.0 and k.belief(T, T0).direct == pytest.approx(1.0)


def test_a_diamond_keeps_the_strongest_path():
    k = _k(_ob("y", cell_id("C", Aspect.PROCEDURE), "+"),
           defs=(("A", ()), ("B1", ("A",)), ("B2", ("A",)), ("C", ("B1", "B2"))))
    assert k.belief(cell_id("A", Aspect.TERM), T0).inferred_pos == pytest.approx(0.25)


def test_down_propagation_is_weighed_by_recall():
    k = _k(_ob("p0", cell_id("A", Aspect.NOTATION), "+", kind="recall"),
           _ob("p1", cell_id("A", Aspect.NOTATION), "-", hours=24 * 60, kind="recall"),
           defs=(("A", ()), ("D", ("A",))))
    direct_neg = k.belief(cell_id("A", Aspect.NOTATION), T0).direct - 1.0   # the miss alone
    down = k.belief(cell_id("D", Aspect.PROCEDURE), T0).inferred_neg
    assert down == pytest.approx(0.15 * direct_neg)


def test_a_right_choice_answer_never_shortens_the_schedule():
    k = _k(PageRead(event_id="pr", ts=T0, cell=P), _ob("ck", P, "+", hours=0.1))
    assert k.memory(P).stability == pytest.approx(_k(PageRead(event_id="pr", ts=T0, cell=P))
                                                  .memory(P).stability)


def test_answers_on_time_grow_a_short_stability():
    k = _k(_ob("v0", P, "+"), Claim(event_id="vg", ts=T0, claim="vague", cell=P,
                                    source_event_id="v0"))
    s, t = k.memory(P).stability, 0.0
    assert s < 1.0
    for i in range(3):
        t += s * 24
        k.apply(_ob(f"v{i + 1}", P, "+", hours=t))
        s = k.memory(P).stability
    assert s > 2.0


@pytest.mark.parametrize("scale", [0.5, 2.0])
def test_forgetting_scale_stretches_the_time_fsrs_sees(scale):
    cfg = ASPECT_CONFIG_V1.with_infer(
        ASPECT_CONFIG_V1.infer.model_copy(update={"forgetting_scale": scale}))
    plain, scaled = _k(_ob("f0", P, "+", kind="recall")), _k(_ob("f0", P, "+", kind="recall"),
                                                            cfg=cfg)
    plain.apply(_ob("f1", P, "+", hours=plain.memory(P).stability * 24, kind="recall"))
    scaled.apply(_ob("f1", P, "+", hours=scaled.memory(P).stability * 24, kind="recall"))
    assert scaled.memory(P).stability == pytest.approx(plain.memory(P).stability * scale)
