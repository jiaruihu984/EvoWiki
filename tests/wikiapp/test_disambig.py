"""G6.1 verification: bounded read-only planner agent, O(1) local-subgraph recall at 1,000+ nodes,
compact goal directory (<=40 lines), and zero-LLM blocking + single-batch entity disambiguation."""

from __future__ import annotations

from evowiki.agent.tools import ToolContext
from evowiki.goals.disambig import DISAMBIG_PURPOSE, PendingNode, _DisambigBatchOut, _RawDecision
from evowiki.goals.intake import IntakeScope
from evowiki.goals.regions import GoalMap, MapNode
from evowiki.nodes.model import NodeGraph, NodeRec, Relation
from evowiki.wikiapp.events import ConceptName
from evowiki.wikiapp.goal.disambig import find_blocking_candidates, resolve_new_nodes
from evowiki.wikiapp.goal_nodes import (
    MAX_GOAL_SUMMARY_LINES,
    MAX_SUBGRAPH_NODES,
    compact_goal_directory,
    entered_nodes,
    related_nodes,
)
from evowiki.wikiapp.state import WikiState

NOW = "2026-12-21T00:00:00+00:00"
CTX = ToolContext(user_id="u-alice", session_id="s-plan")


class _KeywordEmbedder:
    """Deterministic multi-axis embedder for scale & disambiguation tests."""

    id, model_version, dim = "fake-g6", "1", 5

    def _vec(self, text: str) -> list[float]:
        low = text.casefold()
        return [
            1.0 if any(k in low for k in ("网络", "图论", "连通", "渗流", "最短路")) else 0.0,
            1.0 if any(k in low for k in ("java", "并发", "线程", "synchronized")) else 0.0,
            1.0 if any(k in low for k in ("数据库", "事务", "sql", "mvcc")) else 0.0,
            1.0 if any(k in low for k in ("斗鱼", "黑壳虾", "繁殖", "水质")) else 0.0,
            0.15,
        ]

    def embed_documents(self, texts):
        return [self._vec(t) for t in texts]

    def embed_query(self, text):
        return self._vec(text)


def _large_state(node_count: int, goal_count: int = 60) -> WikiState:
    nodes: list[NodeRec] = []
    relations: list[Relation] = []
    names: dict[str, ConceptName] = {}
    for i in range(node_count):
        cid = f"c{i}"
        if i % 3 == 0:
            name = f"网络连通概念_{i}"
            defn = f"图论与复杂网络中的核心概念编号 {i}"
        elif i % 3 == 1:
            name = f"数据库索引概念_{i}"
            defn = f"关系型数据库存储与查询概念 {i}"
        else:
            name = f"线性代数概念_{i}"
            defn = f"矩阵与向量空间概念 {i}"
        nodes.append(NodeRec(id=cid, name=name, definition=defn))
        names[cid] = ConceptName(concept_id=cid, name=name)
        if i >= 3:
            relations.append(Relation(kind="prerequisite", src=f"c{i - 3}", dst=cid, source="intake"))
            if i % 6 == 0:
                relations.append(Relation(kind="part_of", src=cid, dst=f"c{i - 3}", source="intake"))

    maps: dict[str, GoalMap] = {}
    order: list[str] = []
    for g in range(goal_count):
        mid = f"m{g}"
        order.append(mid)
        maps[mid] = GoalMap(
            map_id=mid,
            goal=f"学习目标_{g}",
            title=f"目标标题_{g}",
            created_at=NOW,
            nodes=(MapNode(id=f"c{g % node_count}", kind="region", name=f"块_{g}"),),
        )
    return WikiState(
        graph=NodeGraph(nodes=tuple(nodes), relations=tuple(relations)),
        names=names,
        maps=maps,
        map_order=tuple(order),
    )


def test_o1_subgraph_and_goal_directory_caps_hold_from_100_to_1200_nodes():
    """G6.1 scale benchmark: 100 vs 1,200 concepts -> prompt subgraph <= 45 nodes, goal dir <= 40."""
    emb = _KeywordEmbedder()
    s100 = _large_state(100, goal_count=20)
    s1200 = _large_state(1200, goal_count=65)

    r100 = related_nodes(s100, "复杂网络连通性", embedder=emb)
    r1200 = related_nodes(s1200, "复杂网络连通性", embedder=emb)
    assert 0 < len(r100) <= MAX_SUBGRAPH_NODES
    assert 0 < len(r1200) <= MAX_SUBGRAPH_NODES

    # Entered-node expansion also obeys hard ceiling even on a huge map
    huge_map = GoalMap(
        map_id="m-huge", goal="复杂网络大全", created_at=NOW,
        nodes=tuple(MapNode(id=f"c{i}", kind="concept", name=f"网络连通概念_{i}") for i in range(80)),
    )
    scope = IntakeScope(goal="复杂网络 · c0", region_id="c0", region_name="网络连通概念_0",
                        parent_goal="复杂网络大全")
    ent = entered_nodes(s1200, huge_map, "c0", scope, embedder=emb)
    assert "c0" in ent
    assert len(ent) <= MAX_SUBGRAPH_NODES

    # Compact goal directory capped at 40 lines
    dir_lines = compact_goal_directory(s1200)
    assert len(dir_lines) == MAX_GOAL_SUMMARY_LINES


def test_zero_llm_blocking_and_homonym_safe_batch_disambiguation():
    """G6.1 blocking + micro-disambiguation:
    - Brand-new nodes with 0 blocking hits -> 0 LLM calls.
    - Cross-domain homonyms (Java 并发锁 vs 数据库事务锁; 斗鱼 繁殖 vs 黑壳虾 繁殖) -> NOT falsely merged.
    - Same-domain synonym -> reused with existing_id.
    - Deleted / hallucinated ID from LLM -> fails closed to `new`."""
    g = NodeGraph(nodes=(
        NodeRec(id="c_db_lock", name="锁", definition="数据库事务隔离中的行锁、表锁与死锁"),
        NodeRec(id="c_shrimp_breed", name="繁殖", definition="黑壳虾抱卵、孵化与幼虾存活条件"),
        NodeRec(id="c_java_thread", name="Java 线程生命周期", definition="新建、就绪、运行、阻塞、终止状态"),
    ))
    m_db = GoalMap(map_id="m_db", goal="数据库事务", title="数据库事务", created_at=NOW,
                   nodes=(MapNode(id="c_db_lock", kind="concept", name="锁"),))
    m_shrimp = GoalMap(map_id="m_shrimp", goal="养黑壳虾", title="黑壳虾", created_at=NOW,
                       nodes=(MapNode(id="c_shrimp_breed", kind="concept", name="繁殖"),))
    m_java = GoalMap(map_id="m_java", goal="Java 并发编程", title="Java 并发编程", created_at=NOW,
                     nodes=(MapNode(id="c_java_thread", kind="concept", name="Java 线程生命周期"),))
    state = WikiState(
        graph=g,
        names={n.id: ConceptName(concept_id=n.id, name=n.name) for n in g.nodes},
        maps={"m_db": m_db, "m_shrimp": m_shrimp, "m_java": m_java},
        map_order=("m_db", "m_shrimp", "m_java"),
    )

    emb = _KeywordEmbedder()
    # 1. Purely novel node -> 0 candidates -> 0 LLM calls!
    llm_calls: list[tuple[str, str, str]] = []

    def never_called_llm(role, purpose, prompt, schema, **kw):
        llm_calls.append((role, purpose, prompt))
        raise AssertionError("LLM should not be called when blocking has 0 candidates")

    novel = [PendingNode(key="p_novel", name="量子纠缠隐形传态", definition="量子态远距离传输")]
    res_novel = resolve_new_nodes(state, novel, llm=never_called_llm, goal="量子信息", embedder=emb)
    assert res_novel["p_novel"].action == "new"
    assert llm_calls == []

    # 2. Mixed batch: 1 novel (0 cands), 2 cross-domain homonyms, 1 same-domain reuse, 1 hallucinated ID
    pending = [
        PendingNode(key="p_java_lock", name="锁", definition="Java synchronized 与 ReentrantLock 并发锁",
                    goal_context="Java 并发编程"),
        PendingNode(key="p_betta_breed", name="繁殖", definition="斗鱼吐泡筑巢与产卵繁殖",
                    goal_context="养斗鱼"),
        PendingNode(key="p_thread_state", name="Java 线程生命周期", definition="线程从创建到销毁的几种状态",
                    goal_context="Java 并发编程"),
        PendingNode(key="p_bad_llm", name="Java 线程状态", definition="Java 并发线程状态切换",
                    goal_context="Java 并发编程"),
        PendingNode(key="p_fresh", name="量子门线路", definition="单比特与双比特量子逻辑门",
                    goal_context="量子计算"),
    ]
    cands = find_blocking_candidates(state, pending, embedder=emb)
    assert len(cands["p_fresh"]) == 0
    assert any(c.id == "c_db_lock" and "数据库事务" in c.goal_context for c in cands["p_java_lock"])
    assert any(c.id == "c_shrimp_breed" and "黑壳虾" in c.goal_context for c in cands["p_betta_breed"])
    assert any(c.id == "c_java_thread" for c in cands["p_thread_state"])

    def batch_llm(role, purpose, prompt, schema, **kw):
        llm_calls.append((role, purpose, prompt))
        assert role == "generator"
        assert purpose == DISAMBIG_PURPOSE
        # Ensure the novel node with 0 candidates was NOT sent to the LLM
        assert "p_fresh" not in prompt
        return _DisambigBatchOut(decisions=[
            _RawDecision(key="p_java_lock", decision="NEW", reason="Java并发锁与数据库事务锁语义域不同"),
            _RawDecision(key="p_betta_breed", decision="NEW", reason="斗鱼繁殖与黑壳虾繁殖对象不同"),
            _RawDecision(key="p_thread_state", decision="c_java_thread", reason="同一Java并发知识点"),
            _RawDecision(key="p_bad_llm", decision="c_deleted_or_hallucinated", reason="bad"),
        ])

    resolved = resolve_new_nodes(state, pending, llm=batch_llm, goal="Java 并发编程", embedder=emb)
    # Exactly ONE batched LLM call for the entire batch!
    assert len(llm_calls) == 1
    assert resolved["p_java_lock"].action == "new" and resolved["p_java_lock"].existing_id is None
    assert resolved["p_betta_breed"].action == "new" and resolved["p_betta_breed"].existing_id is None
    assert resolved["p_thread_state"].action == "reuse" and resolved["p_thread_state"].existing_id == "c_java_thread"
    assert resolved["p_bad_llm"].action == "new" and resolved["p_bad_llm"].existing_id is None
    assert resolved["p_fresh"].action == "new"


def test_ranked_order_is_by_relevance():
    """C6: relevance ranking order is preserved (highest score first) rather than lost by sorting
    purely by concept ID."""
    from evowiki.wikiapp.goal_nodes import related_nodes_ranked

    class _ScoredEmbedder:
        id, model_version, dim = "fake-rank", "1", 2

        def embed_query(self, text: str) -> list[float]:
            return [1.0, 0.0]

        def embed_documents(self, texts):
            out = []
            for t in texts:
                if "最高分" in t:
                    out.append([1.0, 0.0])       # cosine = 1.0
                elif "中等分" in t:
                    out.append([0.85, 0.52])     # cosine ~ 0.85
                else:
                    out.append([0.55, 0.83])     # cosine ~ 0.55
            return out

    # Intentionally assign HIGHER numeric IDs to HIGHER relevance concepts
    nodes = (
        NodeRec(id="c01", name="基础概念", definition="普通相关"),
        NodeRec(id="c50", name="中等分概念", definition="中等分相关"),
        NodeRec(id="c90", name="最高分概念", definition="最高分相关"),
    )
    state = WikiState(
        graph=NodeGraph(nodes=nodes),
        names={n.id: ConceptName(concept_id=n.id, name=n.name) for n in nodes},
    )
    emb = _ScoredEmbedder()

    ranked = related_nodes_ranked(state, "最高分", embedder=emb, recall_max=3, max_nodes=3)
    assert ranked == ("c90", "c50", "c01")


def test_archived_goals_excluded_from_directory_and_blocking_context():
    """Goals archived via GoalSettingsSet(archived=True) are omitted from goal directory & blocking."""
    from evowiki.wikiapp.events import GoalSettings

    g = NodeGraph(nodes=(NodeRec(id="c1", name="锁", definition="数据库锁"),))
    m_live = GoalMap(map_id="m_live", goal="活跃目标", title="活跃目标", created_at=NOW,
                     nodes=(MapNode(id="c1", kind="concept", name="锁"),))
    m_arch = GoalMap(map_id="m_arch", goal="已归档目标", title="已归档目标", created_at=NOW,
                     nodes=(MapNode(id="c1", kind="concept", name="锁"),))
    state = WikiState(
        graph=g,
        names={"c1": ConceptName(concept_id="c1", name="锁")},
        maps={"m_live": m_live, "m_arch": m_arch},
        map_order=("m_arch", "m_live"),
        goal_settings={"m_arch": GoalSettings(goal_id="m_arch", archived=True)},
    )
    dir_lines = compact_goal_directory(state)
    assert any("活跃目标" in line for line in dir_lines)
    assert all("已归档目标" not in line for line in dir_lines)

    cands = find_blocking_candidates(state, [PendingNode(key="p1", name="锁")], embedder=_KeywordEmbedder())
    assert len(cands["p1"]) == 1
    assert "活跃目标" in cands["p1"][0].goal_context
    assert "已归档目标" not in cands["p1"][0].goal_context
