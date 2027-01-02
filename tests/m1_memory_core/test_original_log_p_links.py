"""T-1833 / KU-PRD-C-5754: original-fragment chain P timing and A-B pairing."""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from m1_memory_core.retrieval import (
    FullTierLinkRequest,
    RetrievalService,
    build_original_index_ref,
    make_log_pointer,
)
from m1_memory_core.storage import Actor
from m2_memory_policy.feedback.p_links import apply_p_links
from m2_memory_policy.parameters import ParameterStore
from m2_memory_policy.retrieval import load_retrieval_settings
from m2_memory_policy.terms import TermWritebackPort
from m2_memory_policy.write import WritePolicyService
from m4_channels_hosts.engine.log_tools import build_original_chain_link_port
from tests.m1_memory_core.retrieval_test_support import FakeEmbedder, FakeHostReader, make_pointer
from tests.m1_memory_core.storage_test_support import (
    MutableClock,
    context,
    make_engine,
    make_node,
)


class CountingLinkPort:
    def __init__(self, inner) -> None:
        self.inner = inner
        self.calls: list = []

    def request_p_link(self, request):
        self.calls.append(request)
        return self.inner.request_p_link(request)


def make_parameter_store(testcase, overrides: dict | None = None) -> ParameterStore:
    root = Path(tempfile.mkdtemp(prefix="knowu-t1833-plink-params-"))
    testcase.addCleanup(shutil.rmtree, root, True)
    merged = {"model.embedding.dim": 2}
    merged.update(overrides or {})
    path = root / "overrides.json"
    path.write_text(
        json.dumps({"schema_version": 1, "overrides": merged}), encoding="utf-8"
    )
    store = ParameterStore(path)
    testcase.addCleanup(store.close)
    return store


def make_link_stack(testcase, *, embedder=None, with_terms=False):
    root = Path(tempfile.mkdtemp(prefix="knowu-t1833-plink-"))
    testcase.addCleanup(shutil.rmtree, root, True)
    clock = MutableClock()
    engine = make_engine(root, clock=clock)
    testcase.addCleanup(engine.close)
    store = make_parameter_store(testcase)
    settings = load_retrieval_settings(store)
    actor = Actor("agent", "test:original-chain")
    write = WritePolicyService(engine, store)
    terms_port = TermWritebackPort(write, actor)
    reader = FakeHostReader()
    inner_port = build_original_chain_link_port(
        engine,
        terms_port=terms_port,
        write_service=write,
        apply_p_links_fn=apply_p_links,
        actor=actor,
    )
    link_port = CountingLinkPort(inner_port)
    retrieval = RetrievalService(
        engine,
        settings,
        embedder=embedder if embedder is not None else FakeEmbedder(dim=2),
        host_reader=reader,
        link_port=link_port,
        # Default keeps T10 writeback out of the pure 5754 P-timing assertions;
        # with_terms=True wires production-equivalent T10 + original-fragment routes.
        terms_port=terms_port if with_terms else None,
        clock=clock,
    )
    scene = engine.scenes.bind_workspace(
        str(root / "ws"), context(engine, "op:scene:plink")
    )
    return SimpleNamespace(
        root=root,
        engine=engine,
        clock=clock,
        store=store,
        settings=settings,
        write=write,
        actor=actor,
        terms_port=terms_port,
        reader=reader,
        link_port=link_port,
        linker=inner_port._linker,
        retrieval=retrieval,
        scene_id=scene.scene_id,
    )


def scalar(engine, sql: str) -> int:
    connection = sqlite3.connect(str(engine.db_path))
    try:
        return int(connection.execute(sql).fetchone()[0])
    finally:
        connection.close()


def counts(stack) -> dict[str, int]:
    return {
        "nodes": scalar(stack.engine, "SELECT COUNT(*) FROM nodes"),
        "edges": scalar(stack.engine, "SELECT COUNT(*) FROM edges"),
        "edge_events": scalar(stack.engine, "SELECT COUNT(*) FROM edge_events"),
        "term_keys": scalar(stack.engine, "SELECT COUNT(*) FROM term_keys"),
    }


def add_deposited_node(
    stack,
    *,
    fragment: str,
    body: str,
    title: str = "沉淀结论节点",
    host_full: str | None = None,
    turn: str = "t1",
    session: str = "dsh",
):
    full_text = host_full if host_full is not None else fragment
    start = full_text.index(fragment)
    pointer = make_pointer(
        full_text,
        start=start,
        end=start + len(fragment),
        session=session,
        turn=turn,
        host="dsh",
    )
    stack.reader.put(session, turn, full_text)
    node = make_node(
        stack.engine,
        title=title,
        body=body,
        scene_id=stack.scene_id,
        reference_text=fragment,
        reference_pointers=[pointer],
        original_index_refs=[build_original_index_ref(pointer)],
    )
    return node, pointer


def related_edges(stack):
    return stack.engine.edges.list(edge_type="related", status="active")


class OriginalChainPTimingTests(unittest.TestCase):
    def test_keyword_first_round_has_no_p_and_drill_links_a_to_keyword_nodes(self) -> None:
        stack = make_link_stack(self)
        fragment = "片段专属词XYZ与量子内容，不得拆成节点"
        node, pointer = add_deposited_node(
            stack,
            fragment=fragment,
            body="量子记忆 的沉淀结论正文",
            host_full="无关前缀UNIQUE_HEAD|" + fragment + "|无关后缀UNIQUE_TAIL",
        )
        self.assertNotEqual(node.body, node.reference_text)
        before = counts(stack)
        env = stack.retrieval.query(stack.scene_id, "量子 记忆")
        self.assertTrue(env["matches"])
        self.assertIn(node.id, [item["node_id"] for item in env["matches"]])
        self.assertEqual(stack.link_port.calls, [])
        self.assertEqual(counts(stack), before)
        self.assertEqual(related_edges(stack), ())

        detail = stack.retrieval.read_node(node.id, query_id=env["query_id"])
        self.assertEqual(detail["node_id"], node.id)
        self.assertEqual(len(stack.link_port.calls), 1)
        self.assertEqual(stack.retrieval.observations()["p_link_failures"], 0)
        edges = related_edges(stack)
        self.assertEqual(len(edges), 2)
        b_titles = set()
        for edge in edges:
            self.assertEqual(edge.type, "related")
            self.assertIn(node.id, (edge.src_id, edge.dst_id))
            other_id = edge.dst_id if edge.src_id == node.id else edge.src_id
            self.assertNotEqual(other_id, node.id)
            other = stack.engine.nodes.get(other_id)
            b_titles.add(other.title)
            self.assertEqual(other.body, "")
            self.assertIsNone(other.type)
            self.assertEqual(other.source_kind, "retrieval_event")
            snapshot = stack.engine.edges.get_snapshot(edge.id, stack.engine.edge_params)
            self.assertIsNotNone(snapshot)
            self.assertGreater(snapshot.p, 0.0)
            self.assertLessEqual(snapshot.p, 0.3 + 1e-12)
            self.assertEqual(snapshot.a, 0.0)
            self.assertEqual(snapshot.u, 0.0)
            events = stack.engine.ledger.read_events(edge.id)
            self.assertTrue(any(ev.kind == "related_delta" for ev in events))
            payload = json.dumps([ev.to_dict() for ev in events], ensure_ascii=False)
            self.assertIn("query_term_extraction_backlink", payload)
        self.assertEqual(b_titles, {"量子", "记忆"})
        # A is the deposited node id, never the fragment text; fragment itself is not split
        self.assertNotIn(fragment, b_titles)
        self.assertNotIn(node.id, b_titles)
        for item in stack.engine.nodes.list(exclude_anchors=True):
            if item.id == node.id:
                continue
            self.assertNotIn("片段专属词", item.title)
            self.assertNotIn("片段专属词", item.body)
            self.assertNotIn("XYZ", item.title)
            self.assertNotIn("XYZ", item.body)
        self.assertEqual(node.reference_text, fragment)
        self.assertEqual(node.body, "量子记忆 的沉淀结论正文")
        # no term/structural/supersede edge types were produced
        self.assertEqual(scalar(stack.engine, "SELECT COUNT(*) FROM edges WHERE type != 'related'"), 0)
        # same query round duplicate request is deduped (no second increment)
        from m1_memory_core.retrieval import FullTierLinkRequest

        request = stack.link_port.calls[0]
        self.assertIsInstance(request, FullTierLinkRequest)
        repeated = stack.link_port.inner.request_p_link(request)
        self.assertEqual(repeated["linked"], False)
        self.assertEqual(repeated["reason"], "no_p_link_applied")

    def test_multiple_drills_cap_p_at_point_three_and_reuse_terms(self) -> None:
        stack = make_link_stack(self)
        fragment = "多轮钻取原文片段"
        node, _pointer = add_deposited_node(
            stack,
            fragment=fragment,
            body="量子记忆 多轮钻取正文",
        )
        env = stack.retrieval.query(stack.scene_id, "量子 记忆")
        self.assertIn(node.id, [item["node_id"] for item in env["matches"]])
        stack.retrieval.read_node(node.id, query_id=env["query_id"])
        edges = related_edges(stack)
        self.assertEqual(len(edges), 2)
        after_first = counts(stack)
        lookup = {edge.id: edge for edge in edges}
        for _ in range(9):
            round_env = stack.retrieval.query(stack.scene_id, "量子 记忆")
            stack.retrieval.read_node(node.id, query_id=round_env["query_id"])
        self.assertEqual(len(related_edges(stack)), 2)
        final_counts = counts(stack)
        self.assertEqual(final_counts["nodes"], after_first["nodes"])
        self.assertEqual(final_counts["edges"], after_first["edges"])
        self.assertEqual(final_counts["term_keys"], after_first["term_keys"])
        for edge_id in lookup:
            snapshot = stack.engine.edges.get_snapshot(edge_id, stack.engine.edge_params)
            self.assertIsNotNone(snapshot)
            self.assertAlmostEqual(snapshot.p, 0.3, places=9)
            self.assertLessEqual(snapshot.p, 0.3 + 1e-12)
        # same query_id twice: second call is deduped inside the round
        again = stack.linker.link_existing_node(
            node.id,
            env["query_id"],
            stack.scene_id,
            query_terms=("量子", "记忆"),
        )
        self.assertFalse(again["linked"])
        self.assertEqual(again["pairs"], 2)
        for edge_id in lookup:
            snapshot = stack.engine.edges.get_snapshot(edge_id, stack.engine.edge_params)
            self.assertAlmostEqual(snapshot.p, 0.3, places=9)
        self.assertEqual(counts(stack), final_counts)

    def test_semantic_query_uses_split_terms_and_reuses_same_scene_words(self) -> None:
        stack = make_link_stack(self, embedder=FakeEmbedder(dim=2))
        fragment = "语义来源原文片段SEMANTIC_ONLY_WORD"
        node, _pointer = add_deposited_node(
            stack,
            fragment=fragment,
            body="量子记忆 语义结论正文",
        )
        semantic_env = stack.retrieval.query(stack.scene_id, "量子，记忆")
        self.assertIn(node.id, [item["node_id"] for item in semantic_env["matches"]])
        stack.retrieval.read_node(node.id, query_id=semantic_env["query_id"])
        self.assertEqual(stack.retrieval.observations()["p_link_failures"], 0)
        edges = related_edges(stack)
        self.assertEqual(len(edges), 2)
        b_ids = set()
        for edge in edges:
            other_id = edge.dst_id if edge.src_id == node.id else edge.src_id
            b_ids.add(other_id)
            other = stack.engine.nodes.get(other_id)
            self.assertIn(other.title, {"量子", "记忆"})
        all_titles = {item.title for item in stack.engine.nodes.list(exclude_anchors=True)}
        self.assertNotIn("量子，记忆", all_titles)  # whole query segment is never a node title
        self.assertFalse(any("SEMANTIC_ONLY_WORD" in title for title in all_titles))
        nodes_after_semantic = counts(stack)
        # keyword round in the same scene reuses the exact same B nodes (no new nodes)
        keyword_env = stack.retrieval.query(stack.scene_id, "量子 记忆")
        self.assertIn(node.id, [item["node_id"] for item in keyword_env["matches"]])
        stack.retrieval.read_node(node.id, query_id=keyword_env["query_id"])
        edges2 = related_edges(stack)
        self.assertEqual(len(edges2), 2)
        b_ids2 = set()
        for edge in edges2:
            other_id = edge.dst_id if edge.src_id == node.id else edge.src_id
            b_ids2.add(other_id)
            snapshot = stack.engine.edges.get_snapshot(edge.id, stack.engine.edge_params)
            self.assertAlmostEqual(snapshot.p, 0.10, places=9)
            self.assertLessEqual(snapshot.p, 0.3)
        self.assertEqual(b_ids2, b_ids)
        after_keyword = counts(stack)
        self.assertEqual(after_keyword["nodes"], nodes_after_semantic["nodes"])
        self.assertEqual(after_keyword["term_keys"], nodes_after_semantic["term_keys"])
        self.assertEqual(after_keyword["edges"], nodes_after_semantic["edges"])

    def test_no_deposited_a_creates_nothing_and_round_guards(self) -> None:
        stack = make_link_stack(self)
        fragment = "未沉淀的原文片段UNIQUE_X"
        pointer = make_log_pointer(fragment, session="dsh", turn="t9")
        before = counts(stack)
        query_id = "qid_test_no_a"
        no_a = stack.linker.link_fragment(
            query_id,
            stack.scene_id,
            pointer,
            query_text="量子 记忆",
            round_kind="full",
        )
        self.assertFalse(no_a["linked"])
        self.assertEqual(no_a["reason"], "no_deposited_node")
        self.assertEqual(no_a["a_ids"], [])
        self.assertEqual(no_a["b_ids"], [])
        self.assertEqual(counts(stack), before)
        plain = make_node(
            stack.engine,
            title="普通节点无参考原文",
            body="量子记忆 正文",
            scene_id=stack.scene_id,
        )
        before_plain = counts(stack)
        plain_result = stack.linker.link_existing_node(
            plain.id, "qid_test_plain", stack.scene_id, query_terms=("量子", "记忆")
        )
        self.assertFalse(plain_result["linked"])
        self.assertEqual(plain_result["reason"], "no_deposited_node")
        self.assertEqual(counts(stack), before_plain)
        # depositing A makes the full/drill round linkable; first/simple round never links
        node, _ = add_deposited_node(
            stack,
            fragment="已沉淀的原文片段Y",
            body="量子记忆 已沉淀正文",
            title="已沉淀节点",
            turn="t10",
        )
        before_a = counts(stack)
        first_round = stack.linker.link_fragment(
            "qid_first",
            stack.scene_id,
            node.reference_pointers[0],
            query_text="量子 记忆",
            round_kind="first",
        )
        self.assertFalse(first_round["linked"])
        self.assertEqual(first_round["reason"], "first_round_simple_no_p")
        simple_round = stack.linker.link_existing_node(
            node.id, "qid_simple", stack.scene_id, query_terms=("量子", "记忆"), round_kind="simple"
        )
        self.assertFalse(simple_round["linked"])
        self.assertEqual(simple_round["reason"], "first_round_simple_no_p")
        self.assertEqual(counts(stack), before_a)
        drill_round = stack.linker.link_fragment(
            "qid_drill",
            stack.scene_id,
            node.reference_pointers[0],
            query_text="量子 记忆",
            round_kind="drill",
        )
        self.assertTrue(drill_round["linked"])
        self.assertEqual(drill_round["a_ids"], [node.id])
        self.assertEqual(drill_round["pairs"], 2)
        self.assertEqual(len(related_edges(stack)), 2)
        self.assertEqual(scalar(stack.engine, "SELECT COUNT(*) FROM edges WHERE type != 'related'"), 0)
        # an ordinary retrieval first round never invokes the link port either
        env = stack.retrieval.query(stack.scene_id, "量子 记忆")
        self.assertEqual(len(stack.link_port.calls), 0)
        self.assertIn(node.id, [item["node_id"] for item in env["matches"]])
        self.assertEqual(len(related_edges(stack)), 2)

    def test_both_ports_first_round_only_term_writeback_and_full_tier_shares_round(self):
        stack = make_link_stack(self, with_terms=True)
        fragment = "片段专属词XYZ与量子内容，不得拆成节点"
        node, _pointer = add_deposited_node(
            stack,
            fragment=fragment,
            body="量子记忆 的沉淀结论正文",
        )
        env = stack.retrieval.query(stack.scene_id, "量子 记忆")
        qid = env["query_id"]
        self.assertIn(node.id, [item["node_id"] for item in env["matches"]])
        # First round: T10 runs, the original-fragment route is never called.
        self.assertEqual(stack.link_port.calls, [])
        wb_first = env["retrieval"]["term_writeback"]
        self.assertFalse(wb_first["skipped"])
        self.assertEqual(wb_first["round_kind"], "first")
        self.assertEqual(wb_first["query_round_id"], f"{qid}:first")
        self.assertEqual(wb_first["pairs"], 2)
        self.assertEqual(wb_first["links_created"], 2)
        self.assertEqual(stack.retrieval.observations()["p_link_failures"], 0)
        self.assertEqual(stack.retrieval.observations()["term_writeback_failures"], 0)
        edges = related_edges(stack)
        self.assertEqual(len(edges), 2)
        term_ids = set(wb_first["node_ids"])
        self.assertEqual(len(term_ids), 2)
        term_nodes = [stack.engine.nodes.get(term_id) for term_id in term_ids]
        self.assertEqual({item.title for item in term_nodes}, {"量子", "记忆"})
        for item in term_nodes:
            self.assertEqual(item.body, "")
            self.assertEqual(item.source_kind, "retrieval_event")
            self.assertIsNone(item.type)
        for edge in edges:
            other_id = edge.dst_id if edge.src_id == node.id else edge.src_id
            self.assertIn(other_id, term_ids)
            snapshot = stack.engine.edges.get_snapshot(edge.id, stack.engine.edge_params)
            self.assertAlmostEqual(snapshot.p, 0.05, places=9)
            self.assertEqual(snapshot.u, 0.0)
            self.assertEqual(snapshot.a, 0.0)
            events = [
                ev
                for ev in stack.engine.ledger.read_events(edge.id, view="all")
                if ev.kind == "related_delta"
            ]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].actor_kind, "P")
            event_item = next(
                item for item in events[0].evidence if item.get("kind") == "event"
            )
            observation = next(
                item
                for item in events[0].evidence
                if item.get("kind") == "observation"
            )
            self.assertEqual(event_item["event_id"], qid)
            self.assertEqual(observation["source"], "query_term_extraction_backlink")
            self.assertEqual(observation["query_id"], qid)
            self.assertEqual(observation["query_round_id"], f"{qid}:first")
            self.assertIn(f"query_round_id={qid}:first", observation["note"])
        all_titles = {
            item.title for item in stack.engine.nodes.list(exclude_anchors=True)
        }
        self.assertFalse(
            any("XYZ" in title or "片段专属词" in title for title in all_titles)
        )

        # Full tier: original route runs, then T10 shares the same (qid, full) round.
        detail = stack.retrieval.read_node(node.id, query_id=qid)
        self.assertEqual(detail["node_id"], node.id)
        self.assertEqual(detail["content"]["reference_text"], fragment)
        self.assertEqual(len(stack.link_port.calls), 1)
        self.assertIsInstance(stack.link_port.calls[0], FullTierLinkRequest)
        self.assertEqual(stack.link_port.calls[0].query_id, qid)
        wb_full = detail["term_writeback"]
        self.assertFalse(wb_full["skipped"])
        self.assertEqual(wb_full["round_kind"], "full")
        self.assertEqual(wb_full["query_round_id"], f"{qid}:full")
        self.assertEqual(wb_full["deduped"], 2)
        self.assertEqual(wb_full["links_created"], 0)
        self.assertEqual(wb_full["links_strengthened"], 0)
        self.assertEqual(stack.retrieval.observations()["p_link_failures"], 0)
        self.assertEqual(len(related_edges(stack)), 2)
        for edge in related_edges(stack):
            snapshot = stack.engine.edges.get_snapshot(edge.id, stack.engine.edge_params)
            self.assertAlmostEqual(snapshot.p, 0.10, places=9)  # 0.10, not 0.15
            self.assertEqual(snapshot.u, 0.0)
            self.assertEqual(snapshot.a, 0.0)
            events = [
                ev
                for ev in stack.engine.ledger.read_events(edge.id, view="all")
                if ev.kind == "related_delta"
            ]
            self.assertEqual(len(events), 2)  # one per round: first + full
            full_events = [
                ev
                for ev in events
                if any(
                    item.get("kind") == "observation"
                    and item.get("query_round_id") == f"{qid}:full"
                    for item in ev.evidence
                )
            ]
            self.assertEqual(len(full_events), 1)
            full_observation = next(
                item
                for item in full_events[0].evidence
                if item.get("kind") == "observation"
            )
            self.assertEqual(
                full_observation["source"], "query_term_extraction_backlink"
            )
            self.assertEqual(full_observation["query_id"], qid)
            self.assertEqual(full_observation["query_round_id"], f"{qid}:full")
            self.assertIn(f"query_round_id={qid}:full", full_observation["note"])

        # Repeating the same read_node/query_id keeps P and event counts unchanged.
        after_full = counts(stack)
        again = stack.retrieval.read_node(node.id, query_id=qid)
        self.assertEqual(len(stack.link_port.calls), 1)
        self.assertEqual(again["term_writeback"]["deduped"], 2)
        self.assertEqual(again["term_writeback"]["links_created"], 0)
        self.assertEqual(again["term_writeback"]["links_strengthened"], 0)
        for edge in related_edges(stack):
            snapshot = stack.engine.edges.get_snapshot(edge.id, stack.engine.edge_params)
            self.assertAlmostEqual(snapshot.p, 0.10, places=9)
        self.assertEqual(counts(stack), after_full)

    def test_cross_route_cumulative_p_never_exceeds_0_3_with_both_ports(self):
        stack = make_link_stack(self, with_terms=True)
        fragment = "跨路累计原文片段"
        node, _pointer = add_deposited_node(
            stack,
            fragment=fragment,
            body="量子记忆 跨路累计正文",
        )
        first_env = stack.retrieval.query(stack.scene_id, "量子 记忆")
        stack.retrieval.read_node(node.id, query_id=first_env["query_id"])
        baseline_counts = counts(stack)
        self.assertEqual(baseline_counts["edges"], 2)
        term_ids = {
            (edge.dst_id if edge.src_id == node.id else edge.src_id)
            for edge in related_edges(stack)
        }
        self.assertEqual(len(term_ids), 2)
        for _ in range(11):
            env = stack.retrieval.query(stack.scene_id, "量子 记忆")
            stack.retrieval.read_node(node.id, query_id=env["query_id"])
            edges = related_edges(stack)
            self.assertEqual(len(edges), 2)
            for edge in edges:
                snapshot = stack.engine.edges.get_snapshot(
                    edge.id, stack.engine.edge_params
                )
                self.assertGreaterEqual(snapshot.p, 0.0)
                self.assertLessEqual(snapshot.p, 0.3 + 1e-12)
                self.assertEqual(snapshot.u, 0.0)
                self.assertEqual(snapshot.a, 0.0)
        final_counts = counts(stack)
        self.assertEqual(final_counts["edges"], baseline_counts["edges"])
        self.assertEqual(final_counts["nodes"], baseline_counts["nodes"])
        self.assertEqual(final_counts["term_keys"], baseline_counts["term_keys"])
        for edge in related_edges(stack):
            snapshot = stack.engine.edges.get_snapshot(edge.id, stack.engine.edge_params)
            self.assertAlmostEqual(snapshot.p, 0.3, places=9)
        self.assertEqual(
            scalar(stack.engine, "SELECT COUNT(*) FROM edges WHERE type != 'related'"), 0
        )
        self.assertEqual(len(stack.engine.edges.list(edge_type="related")), 2)
        self.assertEqual(stack.retrieval.observations()["p_link_failures"], 0)
        self.assertEqual(stack.retrieval.observations()["term_writeback_failures"], 0)

    def test_restarted_service_degrades_p_link_and_writeback_explicitly(self) -> None:
        stack = make_link_stack(self, with_terms=True)
        fragment = "重启降级P链路参考原文片段"
        node, _pointer = add_deposited_node(
            stack,
            fragment=fragment,
            body="量子记忆 跨会话重启降级正文",
        )
        env = stack.retrieval.query(stack.scene_id, "量子 记忆")
        qid = env["query_id"]
        self.assertIn(node.id, [item["node_id"] for item in env["matches"]])
        self.assertEqual(stack.link_port.calls, [])
        restarted_link = CountingLinkPort(stack.link_port.inner)
        restarted = RetrievalService(
            stack.engine,
            stack.settings,
            embedder=FakeEmbedder(dim=2),
            host_reader=stack.reader,
            link_port=restarted_link,
            terms_port=stack.terms_port,
            clock=stack.clock,
        )
        before = counts(stack)
        detail = restarted.read_node(node.id, query_id=qid)
        self.assertEqual(detail["retrieval_tier"], "full")
        self.assertEqual(detail["content"]["reference_text"], fragment)
        self.assertEqual(
            detail["p_link"],
            {"enabled": True, "skipped": True, "reason": "query_context_unavailable"},
        )
        self.assertEqual(
            detail["term_writeback"],
            {"enabled": True, "skipped": True, "reason": "query_context_unavailable"},
        )
        self.assertEqual(restarted_link.calls, [])
        self.assertEqual(len(related_edges(stack)), 2)
        self.assertEqual(counts(stack), before)
        self.assertEqual(restarted.observations()["p_link_context_unavailable"], 1)
        self.assertEqual(
            restarted.observations()["term_writeback_context_unavailable"], 1
        )


if __name__ == "__main__":
    unittest.main()
