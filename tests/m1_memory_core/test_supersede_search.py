"""v5.1 supersede-chain retrieval (5695/5770/5771/5788)."""

from __future__ import annotations

import dataclasses
import unittest

from m1_memory_core.retrieval import supersede_chain
from m1_memory_core.retrieval.service import RetrievalService
from m1_memory_core.storage import ArchiveAudit
from m3_data_governance.relation_chain import RelationChainView
from tests.m1_memory_core.retrieval_test_support import make_node, make_stack
from tests.m1_memory_core.storage_test_support import (
    context,
    observation_evidence,
    user_actor,
)


def add_supersede(engine, old, new, label):
    return engine.edges.create_supersede(
        old.id if hasattr(old, "id") else old,
        new.id if hasattr(new, "id") else new,
        observation_evidence(label),
        user_actor(),
        context(engine, f"op:supersede:{label}"),
    )


def edge_rows(engine):
    return [
        (edge.id, edge.type, edge.src_id, edge.dst_id, edge.status)
        for edge in engine.edges.list()
    ]


class _FakeNodes:
    def __init__(self, nodes):
        self._nodes = nodes

    def get(self, node_id):
        return self._nodes.get(node_id)

    def effective_status(self, node_id):
        node = self._nodes.get(node_id)
        if node is None:
            return None
        return node.status


class _FakeEdges:
    def __init__(self, edges):
        self._edges = edges

    def list(self, *, edge_type=None, status=None):
        result = []
        for edge in self._edges:
            if edge_type is not None and edge.type != edge_type:
                continue
            if status is not None and edge.status != status:
                continue
            result.append(edge)
        return tuple(result)


class _FakeNode:
    def __init__(self, node_id, status="active"):
        self.id = node_id
        self.title = node_id
        self.status = status


class _FakeEdge:
    def __init__(self, edge_id, src, dst, edge_type="supersede", status="active"):
        self.id = edge_id
        self.type = edge_type
        self.src_id = src
        self.dst_id = dst
        self.status = status
        self.effective_state = "active" if status == "active" else "archived"


class _FakeEngine:
    def __init__(self, nodes, edges):
        self.nodes = _FakeNodes({node.id: node for node in nodes})
        self.edges = _FakeEdges(edges)


class SupersedeSearchDefaultsTests(unittest.TestCase):
    def _fixture(self, **overrides):
        stack = make_stack(
            self,
            overrides={"search.semantic.enabled": False, **overrides},
        )
        a = make_node(stack.engine, title="旧知识共同词", body="旧知识共同词", node_id="chain-a", scene_id=stack.scene_id)
        b = make_node(stack.engine, title="旧知识共同词B", body="旧知识共同词", node_id="chain-b", scene_id=stack.scene_id)
        c = make_node(stack.engine, title="旧知识共同词C", body="新知识独有词", node_id="chain-c", scene_id=stack.scene_id)
        add_supersede(stack.engine, a, b, "a-b")
        add_supersede(stack.engine, b, c, "b-c")
        return stack, a, b, c

    def test_default_disabled_no_chain_and_include_superseded_is_not_chain(self):
        stack, a, b, c = self._fixture()
        self.assertFalse(stack.settings.supersede_search_enabled)
        self.assertEqual(stack.settings.supersede_search_max_hops, 20)
        rows_before = edge_rows(stack.engine)

        common = stack.service.query(stack.scene_id, "旧知识共同词")
        self.assertEqual([item["node_id"] for item in common["matches"]], [c.id])
        self.assertFalse(common["retrieval"]["supersede_search_enabled"])
        self.assertNotIn("truncated", common["retrieval"])
        self.assertNotIn("supersede_hops", common["matches"][0])
        self.assertNotIn("supersede", common["retrieval"]["modes_used"])

        # include_superseded=True stays an ordinary historical comparison: no chain walk.
        new_only = stack.service.query(stack.scene_id, "新知识独有词", include_superseded=True)
        self.assertEqual([item["node_id"] for item in new_only["matches"]], [c.id])
        for item in new_only["matches"]:
            self.assertNotIn("supersede_hops", item)
            self.assertNotIn("supersede_path", item)
        self.assertNotIn("truncated", new_only["retrieval"])
        historical = stack.service.query(stack.scene_id, "旧知识共同词", include_superseded=True)
        self.assertEqual(
            {item["node_id"] for item in historical["matches"]}, {a.id, b.id, c.id}
        )
        for item in historical["matches"]:
            self.assertNotIn("supersede_hops", item)
        self.assertNotIn("supersede", historical["retrieval"]["modes_used"])

        # storage direction remains old -> new only, no reverse edges added by queries
        self.assertEqual(rows_before, edge_rows(stack.engine))
        stored = [(edge.src_id, edge.dst_id) for edge in stack.engine.edges.list(edge_type="supersede")]
        self.assertEqual(stored, [(a.id, b.id), (b.id, c.id)])

    def test_enabled_chain_both_directions_hops_paths_and_no_reverse_edges(self):
        stack, a, b, c = self._fixture(**{"supersede_search.enabled": True})
        rows_before = edge_rows(stack.engine)

        backward = stack.service.query(stack.scene_id, "新知识独有词")
        by_id = {item["node_id"]: item for item in backward["matches"]}
        self.assertEqual(set(by_id), {a.id, b.id, c.id})
        self.assertEqual(by_id[c.id]["supersede_hops"], 0)
        self.assertEqual(by_id[c.id]["supersede_path"], [c.id])
        self.assertEqual(by_id[b.id]["supersede_hops"], 1)
        self.assertEqual(by_id[b.id]["supersede_path"], [c.id, b.id])
        self.assertEqual(by_id[a.id]["supersede_hops"], 2)
        self.assertEqual(by_id[a.id]["supersede_path"], [c.id, b.id, a.id])
        self.assertEqual(by_id[a.id]["hit_channels"], ["supersede"])
        self.assertIn("supersede", backward["retrieval"]["modes_used"])
        self.assertTrue(backward["retrieval"]["supersede_search_enabled"])
        self.assertFalse(backward["retrieval"]["truncated"])
        self.assertEqual(backward["retrieval"]["supersede_max_hops"], 20)
        self.assertGreater(by_id[c.id]["score"], by_id[b.id]["score"])
        self.assertGreater(by_id[b.id]["score"], by_id[a.id]["score"])
        self.assertIn("score_components", by_id[a.id])

        # query matching only A walks forward A -> B -> C
        stack3 = make_stack(
            self,
            overrides={
                "search.semantic.enabled": False,
                "supersede_search.enabled": True,
            },
        )
        fa = make_node(stack3.engine, title="正向独有旧词", body="正向独有旧词", node_id="fwd-a", scene_id=stack3.scene_id)
        fb = make_node(stack3.engine, title="中间B", body="无关正文", node_id="fwd-b", scene_id=stack3.scene_id)
        fc = make_node(stack3.engine, title="末端C", body="无关正文", node_id="fwd-c", scene_id=stack3.scene_id)
        add_supersede(stack3.engine, fa, fb, "fwd-a-b")
        add_supersede(stack3.engine, fb, fc, "fwd-b-c")
        forward = stack3.service.query(stack3.scene_id, "正向独有旧词")
        forward_by_id = {item["node_id"]: item for item in forward["matches"]}
        self.assertEqual(set(forward_by_id), {fa.id, fb.id, fc.id})
        self.assertEqual(forward_by_id[fa.id]["supersede_hops"], 0)
        self.assertEqual(forward_by_id[fb.id]["supersede_hops"], 1)
        self.assertEqual(forward_by_id[fc.id]["supersede_hops"], 2)
        self.assertEqual(forward_by_id[fc.id]["supersede_path"], [fa.id, fb.id, fc.id])

        self.assertEqual(rows_before, edge_rows(stack.engine))

    def test_max_hops_20_truncates_25_edge_chain_and_hot_5(self):
        stack = make_stack(
            self,
            overrides={
                "search.semantic.enabled": False,
                "supersede_search.enabled": True,
            },
        )
        nodes = [
            make_node(
                stack.engine,
                title=f"链节点{index:02d}",
                body="zznode25token" if index == 25 else "普通正文",
                node_id=f"chain{index:02d}",
                scene_id=stack.scene_id,
                op_id=f"op:chain:{index}",
            )
            for index in range(26)
        ]
        for index in range(25):
            add_supersede(stack.engine, nodes[index], nodes[index + 1], f"chain-{index}")
        result = stack.service.query(stack.scene_id, "zznode25token")
        by_id = {item["node_id"]: item for item in result["matches"]}
        self.assertEqual(len(result["matches"]), 21)
        self.assertIn("chain25", by_id)
        self.assertEqual(by_id["chain25"]["supersede_hops"], 0)
        self.assertIn("chain05", by_id)
        self.assertEqual(by_id["chain05"]["supersede_hops"], 20)
        self.assertNotIn("chain04", by_id)
        self.assertTrue(result["retrieval"]["truncated"])
        self.assertEqual(len(by_id["chain05"]["supersede_path"]), 21)

        hot_settings = dataclasses.replace(stack.settings, supersede_search_max_hops=5)
        hot_service = RetrievalService(stack.engine, hot_settings, clock=stack.clock)
        hot = hot_service.query(stack.scene_id, "zznode25token")
        hot_by_id = {item["node_id"]: item for item in hot["matches"]}
        self.assertEqual(len(hot["matches"]), 6)
        self.assertIn("chain20", hot_by_id)
        self.assertEqual(hot_by_id["chain20"]["supersede_hops"], 5)
        self.assertNotIn("chain19", hot_by_id)
        self.assertTrue(hot["retrieval"]["truncated"])

        one_settings = dataclasses.replace(stack.settings, supersede_search_max_hops=1)
        one_service = RetrievalService(stack.engine, one_settings, clock=stack.clock)
        one = one_service.query(stack.scene_id, "zznode25token")
        one_by_id = {item["node_id"]: item for item in one["matches"]}
        self.assertEqual(set(one_by_id), {"chain25", "chain24"})
        self.assertEqual(one_by_id["chain24"]["supersede_hops"], 1)

    def test_branch_archived_intermediate_remains_explainable_and_drillable(self):
        stack = make_stack(
            self,
            overrides={
                "search.semantic.enabled": False,
                "supersede_search.enabled": True,
            },
        )
        a = make_node(stack.engine, title="分支旧词", body="分支旧词", node_id="br-a", scene_id=stack.scene_id)
        b = make_node(stack.engine, title="分支B", body="中间正文", node_id="br-b", scene_id=stack.scene_id)
        c = make_node(stack.engine, title="分支C", body="分支正文", node_id="br-c", scene_id=stack.scene_id)
        d = make_node(stack.engine, title="分支D", body="末端正文", node_id="br-d", scene_id=stack.scene_id)
        add_supersede(stack.engine, a, b, "br-a-b")
        add_supersede(stack.engine, a, c, "br-a-c")
        add_supersede(stack.engine, b, d, "br-b-d")
        stack.engine.nodes.archive(
            b.id,
            context(stack.engine, "op:archive-b"),
            ArchiveAudit(
                batch_id="op:archive-b",
                operation_id="op:archive-b",
                confirmation_ref={
                    "preview_id": "preview-1",
                    "confirmed_by": "user:alice",
                    "confirmed_at": "2026-12-30T00:00:00Z",
                    "token_ref": "token-1",
                },
            ),
        )
        result = stack.service.query(stack.scene_id, "分支旧词")
        by_id = {item["node_id"]: item for item in result["matches"]}
        self.assertEqual(set(by_id), {a.id, b.id, c.id, d.id})
        self.assertEqual(by_id[b.id]["supersede_hops"], 1)
        self.assertEqual(by_id[c.id]["supersede_hops"], 1)
        self.assertEqual(by_id[d.id]["supersede_hops"], 2)
        self.assertEqual(by_id[d.id]["supersede_path"], [a.id, b.id, d.id])

        detail = stack.service.read_node(b.id, query_id=result["query_id"])
        self.assertEqual(detail["title"], "分支B")
        self.assertEqual(detail["supersede_hops"], 1)
        self.assertEqual(detail["supersede_path"], [a.id, b.id])
        self.assertIn("score_components", detail)

    def test_view_semantics_match_relation_chain_view(self):
        stack, a, b, c = self._fixture(**{"supersede_search.enabled": True})
        chain = supersede_chain(stack.engine, c.id, "both", 20)
        self.assertFalse(chain["truncated"])
        # A->B->C, starting at C: A is 2 backward hops, C itself is hop 0.
        self.assertEqual(chain["nodes"][c.id]["hop"], 0)
        self.assertEqual(chain["nodes"][b.id]["hop"], 1)
        self.assertEqual(chain["nodes"][a.id]["hop"], 2)
        self.assertEqual(chain["nodes"][a.id]["sides"], ["backward"])
        view = RelationChainView(stack.engine, parameters=None)
        view_chain = view.chain(c.id, direction="both", max_hops=20)
        self.assertEqual(view_chain["nodes"][a.id]["hop"], chain["nodes"][a.id]["hop"])
        self.assertEqual(view_chain["nodes"][b.id]["hop"], chain["nodes"][b.id]["hop"])
        self.assertEqual(view_chain["truncated"], chain["truncated"])

class SupersedeChainPureTests(unittest.TestCase):
    def test_cycle_visited_no_duplicate_and_tail(self):
        nodes = [_FakeNode(f"n{i}") for i in range(4)]
        edges = [
            _FakeEdge("e0", "n0", "n1"),
            _FakeEdge("e1", "n1", "n2"),
            _FakeEdge("e2", "n2", "n0"),
            _FakeEdge("e3", "n2", "n3"),
        ]
        engine = _FakeEngine(nodes, edges)
        result = supersede_chain(engine, "n0", "forward", 10)
        self.assertTrue(result["cycles_detected"])
        self.assertEqual(result["ordered"], ["n1", "n2", "n3"])
        self.assertEqual(result["nodes"]["n0"]["hop"], 0)
        self.assertEqual(result["nodes"]["n3"]["hop"], 3)
        self.assertEqual(len([nid for nid in result["nodes"] if nid == "n1"]), 1)

    def test_cycle_both_directions_and_archived_status(self):
        nodes = [
            _FakeNode("x"),
            _FakeNode("y", status="archived"),
            _FakeNode("z"),
        ]
        edges = [
            _FakeEdge("e0", "x", "y"),
            _FakeEdge("e1", "y", "z"),
            _FakeEdge("e2", "z", "x"),  # artificial cycle for traversal robustness
        ]
        result = supersede_chain(_FakeEngine(nodes, edges), "x", "both", 5)
        self.assertTrue(result["cycles_detected"])
        self.assertEqual(set(result["ordered"]), {"y", "z"})
        self.assertEqual(result["nodes"]["y"]["effective_status"], "archived")
        self.assertTrue(result["nodes"]["y"]["exists"])

    def test_twenty_five_hops_truncated_at_twenty_and_max_hops_one(self):
        nodes = [_FakeNode(f"t{i}") for i in range(26)]
        edges = [_FakeEdge(f"e{i}", f"t{i}", f"t{i + 1}") for i in range(25)]
        engine = _FakeEngine(nodes, edges)
        result = supersede_chain(engine, "t0", "forward", 20)
        self.assertTrue(result["truncated"])
        self.assertEqual(len(result["ordered"]), 20)
        self.assertEqual(result["ordered"][-1], "t20")
        self.assertEqual(result["nodes"]["t20"]["hop"], 20)
        self.assertFalse(any(node_id == "t21" for node_id in result["ordered"]))
        one = supersede_chain(engine, "t0", "forward", 1)
        self.assertEqual(one["ordered"], ["t1"])
        self.assertTrue(one["truncated"])

    def test_four_node_four_cycle_visits_each_once(self):
        nodes = [_FakeNode(f"c{i}") for i in range(4)]
        edges = [_FakeEdge("e0", "c0", "c1"), _FakeEdge("e1", "c1", "c2")]
        engine = _FakeEngine(nodes, edges)
        result = supersede_chain(engine, "c2", "backward", 20)
        self.assertEqual(result["ordered"], ["c1", "c0"])
        self.assertEqual(result["nodes"]["c0"]["hop"], 2)
        self.assertFalse(result["truncated"])


if __name__ == "__main__":
    unittest.main()
