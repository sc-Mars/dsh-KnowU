"""v5.1.2 E2a (T-1866): term_shell stable content-tier ordering before top_k.

KU-PRD-C-6030: substantive cards (layer 0) always rank before vocabulary
shells (layer 1) inside a single query result; the original (-score, node_id)
order is kept inside each layer; the partition runs before top_k truncation,
does not change scores / channel truncation, never excludes shells and does
not add per-candidate DB queries.  M1 mirrors the frozen predicate locally
because M1 must not import M2 (foundation import direction).
"""

from __future__ import annotations

import ast
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import m1_memory_core.retrieval.service as service_module
from m1_memory_core.retrieval.service import (
    _is_term_shell_node,
    _order_substantive_before_shells,
)
from m2_memory_policy.injection import (
    InjectionContext,
    InjectionPolicy,
    select_injection,
)
from m2_memory_policy.parameters import ParameterStore
from m2_memory_policy.terms.shell import is_term_shell
from m4_channels_hosts.engine.retrieval_view import RetrievalView
from tests.m1_memory_core.retrieval_test_support import make_node, make_stack

QUERY = "V512KW01"


class TermShellOrderTests(unittest.TestCase):
    def _mixed(self):
        """3 substantive cards + 3 higher-scoring shells in one scene."""

        stack = make_stack(self, overrides={"search.semantic.enabled": False})
        shell_ids: list[str] = []
        for index in range(3):
            node = make_node(
                stack.engine,
                title=QUERY if index == 0 else f"{QUERY} 词壳{index:02d}",
                body="" if index != 1 else "  \n\t ",
                scene_id=stack.scene_id,
                source_kind="retrieval_event",
                source_refs=[{"kind": "event", "event_id": f"event:shell:{index}"}],
                evidence=[{"kind": "observation", "note": "termshell order fixture"}],
                op_id=f"op:termshell-order:shell:{index}",
            )
            shell_ids.append(node.id)
        card_ids: list[str] = []
        for index, body in enumerate(
            (
                "V512KW01 的实质结论正文甲，用于验证词壳稳定后置。",
                "V512KW01 的实质结论正文乙，包含另一个独立断言。",
                "V512KW01 的实质结论正文丙，作为第三张实质卡。",
            )
        ):
            node = make_node(
                stack.engine,
                title=f"实质知识卡{index}",
                body=body,
                scene_id=stack.scene_id,
                op_id=f"op:termshell-order:card:{index}",
            )
            card_ids.append(node.id)
        return stack, shell_ids, card_ids

    def test_mixed_query_orders_all_substantive_before_all_shells(self) -> None:
        stack, shell_ids, card_ids = self._mixed()
        matches = stack.service.query(stack.scene_id, QUERY, top_k=10)["matches"]
        ids = [item["node_id"] for item in matches]
        self.assertEqual(len(matches), 6)
        self.assertEqual(set(ids[:3]), set(card_ids))
        self.assertEqual(set(ids[3:]), set(shell_ids))

        scores = {item["node_id"]: item["score"] for item in matches}
        # Layer order is not a score rewrite: the exact-title shell keeps a
        # strictly higher score than every substantive card, yet ranks after
        # all of them.  Inside each layer the original (-score, node_id)
        # order is preserved.
        self.assertGreater(
            max(scores[node_id] for node_id in shell_ids),
            max(scores[node_id] for node_id in card_ids),
        )
        expected_cards = sorted(card_ids, key=lambda node_id: (-scores[node_id], node_id))
        expected_shells = sorted(shell_ids, key=lambda node_id: (-scores[node_id], node_id))
        self.assertEqual(ids, expected_cards + expected_shells)

    def test_top_k_truncation_never_displaces_substantive_with_shells(self) -> None:
        stack, shell_ids, card_ids = self._mixed()
        full = stack.service.query(stack.scene_id, QUERY, top_k=10)["matches"]
        expected = [item["node_id"] for item in full]
        default = stack.service.query(stack.scene_id, QUERY)
        self.assertEqual([item["node_id"] for item in default["matches"]], expected)

        one = stack.service.query(stack.scene_id, QUERY, top_k=1)["matches"]
        self.assertEqual([item["node_id"] for item in one], expected[:1])
        self.assertIn(one[0]["node_id"], card_ids)
        self.assertTrue(one[0]["has_body"])

        two = stack.service.query(stack.scene_id, QUERY, top_k=2)["matches"]
        self.assertEqual([item["node_id"] for item in two], expected[:2])
        self.assertTrue({item["node_id"] for item in two} <= set(card_ids))

        # Without the pre-truncation partition the shell's top score would
        # have taken rank 1 and evicted a substantive card at top_k=1.
        shell_best = max(
            item["score"] for item in full if item["node_id"] in shell_ids
        )
        card_best = max(
            item["score"] for item in full if item["node_id"] in card_ids
        )
        self.assertGreater(shell_best, card_best)

    def test_shell_only_query_still_returns_shell_with_title_simple_tier(self) -> None:
        stack = make_stack(self, overrides={"search.semantic.enabled": False})
        shell = make_node(
            stack.engine,
            title="孤词V512",
            body="",
            scene_id=stack.scene_id,
            source_kind="retrieval_event",
            source_refs=[{"kind": "event", "event_id": "event:only-shell"}],
            evidence=[{"kind": "observation", "note": "only shell fixture"}],
            op_id="op:termshell-order:only-shell",
        )
        result = stack.service.query(stack.scene_id, "孤词V512", top_k=5)
        self.assertFalse(result["empty"])
        self.assertEqual([m["node_id"] for m in result["matches"]], [shell.id])
        match = result["matches"][0]
        self.assertEqual(match["simple_tier"]["source_field"], "title")
        self.assertFalse(match["has_body"])
        self.assertEqual(match["hit_sources"], ["title"])

        # Still returned when it is the only hit at top_k=1.
        top1 = stack.service.query(stack.scene_id, "孤词V512", top_k=1)
        self.assertEqual([m["node_id"] for m in top1["matches"]], [shell.id])

        # Same contract through the query_memory view (simple_tier + preview).
        view = RetrievalView(stack.engine, stack.service)
        envelope = view.query(
            {"scene_id": stack.scene_id, "query": "孤词V512", "top_k": 1}
        )
        item = envelope["matches"][0]
        self.assertEqual(item["card_id"], shell.id)
        self.assertEqual(item["simple_tier"]["source_field"], "title")
        self.assertFalse(item["has_body"])
        self.assertFalse(item["has_reference_text"])
        self.assertEqual(item["content"], item["simple_tier"]["preview"])

    def test_simple_tier_include_content_false_preview_and_true_share_order(self) -> None:
        stack, shell_ids, card_ids = self._mixed()
        base = stack.service.query(stack.scene_id, QUERY, top_k=10)["matches"]
        base_ids = [item["node_id"] for item in base]
        base_simple = [item["simple_tier"] for item in base]

        view = RetrievalView(stack.engine, stack.service)
        preview = view.query(
            {"scene_id": stack.scene_id, "query": QUERY, "top_k": 10}
        )
        full = view.query(
            {
                "scene_id": stack.scene_id,
                "query": QUERY,
                "top_k": 10,
                "include_content": True,
            }
        )
        for envelope in (preview, full):
            self.assertEqual(
                [item["node_id"] for item in envelope["matches"]], base_ids
            )
            self.assertEqual(
                [item["simple_tier"] for item in envelope["matches"]], base_simple
            )

        self.assertEqual(
            {item["node_id"] for item in preview["matches"][:3]}, set(card_ids)
        )
        for item in preview["matches"]:
            self.assertNotIn("source_field", item)  # content lives in simple_tier
            self.assertEqual(item["content"], item["simple_tier"]["preview"])
        for item in full["matches"]:
            node = stack.engine.nodes.get(item["node_id"])
            self.assertEqual(item["content"], node.body)

        shell_item = next(
            item for item in preview["matches"] if item["node_id"] in shell_ids
        )
        self.assertEqual(shell_item["simple_tier"]["source_field"], "title")
        self.assertFalse(shell_item["has_body"])
        self.assertEqual(shell_item["content"], shell_item["simple_tier"]["preview"])

        one = view.query(
            {"scene_id": stack.scene_id, "query": QUERY, "top_k": 1}
        )
        self.assertEqual(
            [item["node_id"] for item in one["matches"]], base_ids[:1]
        )
        self.assertIn(one["matches"][0]["node_id"], card_ids)

    def test_python_injection_consumes_tiered_query_result_without_resorting(self) -> None:
        """B8 (Python side): InjectionSelection must not re-sort query matches.

        The shell has a strictly higher score than every substantive card; if
        the consumer re-sorted by score the shell would take max_titles=1.
        """

        stack, shell_ids, card_ids = self._mixed()
        matches = stack.service.query(stack.scene_id, QUERY, top_k=10)["matches"]
        candidates = [
            {
                "node_id": m["node_id"],
                "title": m["title"],
                "source_category": "user_confirmed",
                "score": m["score"],
            }
            for m in matches
        ]
        store = ParameterStore()
        try:
            policy = InjectionPolicy.from_parameters(store)
        finally:
            store.close()

        one = select_injection(
            candidates,
            InjectionContext(rcpt="rcpt:e2a"),
            replace(policy, max_titles=1),
        )
        self.assertEqual(
            [item.id for item in one.items],
            [matches[0]["node_id"].removeprefix("node:")],
        )
        self.assertIn(matches[0]["node_id"], card_ids)

        two = select_injection(
            candidates,
            InjectionContext(rcpt="rcpt:e2a"),
            replace(policy, max_titles=2),
        )
        self.assertEqual(
            [item.id for item in two.items],
            [m["node_id"].removeprefix("node:") for m in matches[:2]],
        )
        self.assertTrue(
            {item.id for item in two.items}
            <= {card_id.removeprefix("node:") for card_id in card_ids}
        )

        shell_best = max(
            m["score"] for m in matches if m["node_id"] in shell_ids
        )
        card_best = max(
            m["score"] for m in matches if m["node_id"] in card_ids
        )
        self.assertGreater(shell_best, card_best)

        # Shell-only result set remains injectable.
        only_stack = make_stack(self, overrides={"search.semantic.enabled": False})
        shell = make_node(
            only_stack.engine,
            title="孤词注入V512",
            body="",
            scene_id=only_stack.scene_id,
            source_kind="retrieval_event",
            source_refs=[{"kind": "event", "event_id": "event:inject-only"}],
            evidence=[{"kind": "observation", "note": "inject only shell"}],
            op_id="op:termshell-order:inject-only",
        )
        only_matches = only_stack.service.query(
            only_stack.scene_id, "孤词注入V512", top_k=5
        )["matches"]
        only_candidates = [
            {
                "node_id": m["node_id"],
                "title": m["title"],
                "source_category": "user_confirmed",
                "score": m["score"],
            }
            for m in only_matches
        ]
        only = select_injection(
            only_candidates,
            InjectionContext(rcpt="rcpt:e2a"),
            replace(policy, max_titles=1),
        )
        self.assertEqual(
            [item.id for item in only.items],
            [shell.id.removeprefix("node:")],
        )

    def test_m1_mirror_matches_canonical_term_shell_predicate(self) -> None:
        base = {
            "id": "node:mirror",
            "status": "active",
            "source_kind": "retrieval_event",
            "body": "",
        }
        cases = [
            base,
            {**base, "body": "  \n\t "},
            {**base, "body": "\u3000"},
            {**base, "body": None},
            {**base, "body": "实质正文"},
            {**base, "body": " 实质正文 "},
            {**base, "source_kind": "agent"},
            {**base, "source_kind": "user"},
            {**base, "source_kind": "RETRIEVAL_EVENT"},
            {**base, "source_kind": " retrieval_event "},
            {**base, "source_kind": None},
            {**base, "status": "superseded"},
            {**base, "status": "archived"},
            {**base, "status": " ACTIVE "},
            {**base, "status": None},
            {**base, "status": 1},
            {**base, "id": "anchor:v1:scene:abc"},
            {**base, "id": "card:mirror"},
            {key: value for key, value in base.items() if key != "id"},
            {
                **{key: value for key, value in base.items() if key != "id"},
                "card_id": "anchor:v1:scene:abc",
            },
            {
                **{key: value for key, value in base.items() if key != "id"},
                "card_id": "card:mirror",
            },
            {key: value for key, value in base.items() if key != "status"},
            {key: value for key, value in base.items() if key != "source_kind"},
        ]
        for case in cases:
            with self.subTest(kind="mapping", case=case):
                self.assertEqual(_is_term_shell_node(case), is_term_shell(case))

        object_cases = [
            SimpleNamespace(
                id="node:obj", status="active", source_kind="retrieval_event", body=""
            ),
            SimpleNamespace(
                id="node:obj", status="active", source_kind="retrieval_event", body="  \n"
            ),
            SimpleNamespace(
                id="node:obj", status="active", source_kind="retrieval_event", body="正文"
            ),
            SimpleNamespace(
                id="node:obj", status="active", source_kind="agent", body=""
            ),
            SimpleNamespace(
                id="node:obj", status="superseded", source_kind="retrieval_event", body=""
            ),
            SimpleNamespace(
                id="anchor:v1:scene:abc",
                status="active",
                source_kind="retrieval_event",
                body="",
            ),
            SimpleNamespace(
                card_id="node:obj",
                status="active",
                source_kind="retrieval_event",
                body=None,
            ),
            SimpleNamespace(
                id="node:obj", status=" ACTIVE ", source_kind=" retrieval_event ", body="\t"
            ),
            SimpleNamespace(id="node:obj", source_kind="retrieval_event", body=""),
        ]
        for case in object_cases:
            with self.subTest(kind="object", case=case):
                self.assertEqual(_is_term_shell_node(case), is_term_shell(case))
        self.assertFalse(_is_term_shell_node(None))
        self.assertFalse(is_term_shell(None))

        # Real engine records (attribute access path) match the canonical one.
        stack, shell_ids, card_ids = self._mixed()
        for node_id in [*shell_ids, *card_ids]:
            node = stack.engine.nodes.get(node_id)
            self.assertEqual(_is_term_shell_node(node), is_term_shell(node), node_id)
        self.assertTrue(all(_is_term_shell_node(stack.engine.nodes.get(i)) for i in shell_ids))
        self.assertFalse(any(_is_term_shell_node(stack.engine.nodes.get(i)) for i in card_ids))

    def test_retrieval_service_does_not_import_m2_at_runtime(self) -> None:
        source = Path(service_module.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported.append(node.module)
        self.assertEqual(
            [name for name in imported if name.split(".")[0] == "m2_memory_policy"],
            [],
        )

    def test_partition_is_stable_and_does_not_mutate_input(self) -> None:
        def entry(node):
            return {"node": node, "score": 1.0}

        shell_a = SimpleNamespace(
            id="node:s0", status="active", source_kind="retrieval_event", body=""
        )
        shell_b = SimpleNamespace(
            id="node:s1", status="active", source_kind="retrieval_event", body=" \n"
        )
        card_x = SimpleNamespace(
            id="node:c0", status="active", source_kind="user", body="实质正文"
        )
        card_y = SimpleNamespace(
            id="node:c1", status="active", source_kind="user", body="另一段正文"
        )
        ordered = [
            ("node:s0", entry(shell_a)),
            ("node:c0", entry(card_x)),
            ("node:s1", entry(shell_b)),
            ("node:c1", entry(card_y)),
        ]
        before = list(ordered)
        result = _order_substantive_before_shells(ordered)
        self.assertEqual(
            [key for key, _ in result],
            ["node:c0", "node:c1", "node:s0", "node:s1"],
        )
        self.assertEqual(ordered, before)
        self.assertIs(result[0], ordered[1])
        self.assertIs(result[1], ordered[3])
        self.assertIs(result[2], ordered[0])
        self.assertIs(result[3], ordered[2])

    def test_partition_runs_once_and_reads_no_database(self) -> None:
        stack, shell_ids, card_ids = self._mixed()
        state = {"inside": False, "partition_calls": 0, "db_reads_inside": 0}
        original_partition = service_module._order_substantive_before_shells

        def wrapped_partition(ordered):
            state["partition_calls"] += 1
            state["inside"] = True
            try:
                return original_partition(ordered)
            finally:
                state["inside"] = False

        store = stack.engine.nodes
        original_get = store.get
        original_list = store.list

        def guarded_get(*args, **kwargs):
            if state["inside"]:
                state["db_reads_inside"] += 1
            return original_get(*args, **kwargs)

        def guarded_list(*args, **kwargs):
            if state["inside"]:
                state["db_reads_inside"] += 1
            return original_list(*args, **kwargs)

        store.get = guarded_get
        store.list = guarded_list
        try:
            with mock.patch.object(
                service_module,
                "_order_substantive_before_shells",
                wrapped_partition,
            ):
                result = stack.service.query(stack.scene_id, QUERY, top_k=10)
        finally:
            store.get = original_get
            store.list = original_list

        self.assertEqual(state["partition_calls"], 1)
        self.assertEqual(state["db_reads_inside"], 0)
        self.assertEqual(len(result["matches"]), 6)
        self.assertEqual(
            {m["node_id"] for m in result["matches"][:3]}, set(card_ids)
        )
        self.assertEqual(
            {m["node_id"] for m in result["matches"][3:]}, set(shell_ids)
        )


if __name__ == "__main__":
    unittest.main()
