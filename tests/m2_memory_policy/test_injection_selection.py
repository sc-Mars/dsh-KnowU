import json
import unittest
from dataclasses import replace

from m2_memory_policy.injection import (
    InjectionCandidate,
    InjectionContext,
    InjectionError,
    InjectionPolicy,
    SessionCounts,
    active_query_no_result,
    filter_knowledge_node_ids,
    render_injection_text,
    select_injection,
)
from m2_memory_policy.parameters import ParameterStore


def default_policy():
    store = ParameterStore()
    try:
        return InjectionPolicy.from_parameters(store)
    finally:
        store.close()


def make_policy(**changes):
    return replace(default_policy(), **changes)


def make_candidates(count, category="user_direct", base=1000):
    return [
        {
            "id": f"node:{index:04d}",
            "title": f"候选标题{index}",
            "source_category": category,
            "score": base - index,
        }
        for index in range(1, count + 1)
    ]


def entry_keys(result):
    return [entry.id for entry in result.items]


class BudgetAndDedupeTests(unittest.TestCase):
    def test_default_budget_is_twenty_and_remains_in_a_block(self):
        result = select_injection(make_candidates(30), InjectionContext(rcpt="rcpt:abc"), default_policy())
        self.assertEqual(len(result.items), 20)
        self.assertEqual(result.stats.candidates, 30)
        self.assertEqual(result.stats.source_filtered, 0)
        self.assertEqual(result.stats.truncated_by_budget, 10)
        self.assertEqual(result.stats.deduped, 0)
        self.assertEqual(result.stats.injected, 20)
        self.assertEqual(len(result.block.entries), 20)
        self.assertEqual(result.block.rcpt, "rcpt:abc")
        self.assertTrue(result.enabled)
        self.assertFalse(result.empty)
        self.assertIsNone(result.suppressed_reason)
        self.assertIsNone(result.identity_line)
        self.assertIsNone(result.session_summary)
        self.assertIn("rcpt:abc", render_injection_text(result))
        self.assertIn("id", result.block.drill_hint)

    def test_budget_is_the_only_title_count_budget_and_is_configurable(self):
        result = select_injection(
            make_candidates(30), InjectionContext(rcpt="rcpt:abc"), make_policy(max_titles=5)
        )
        self.assertEqual(len(result.items), 5)
        self.assertEqual(result.stats.truncated_by_budget, 25)
        self.assertEqual(result.items[0].id, "0001")
        self.assertEqual(result.items[-1].id, "0005")

    def test_long_title_is_never_truncated(self):
        title = "长" * 35
        candidate = {"id": "node:L", "title": title, "source_category": "user_direct", "score": 1}
        result = select_injection([candidate], InjectionContext(rcpt="rcpt:abc"), default_policy())
        self.assertEqual(result.items[0].title, title)
        self.assertEqual(len(result.items[0].title), 35)
        self.assertEqual(result.block.entries[0].title, title)
        self.assertIn(title, render_injection_text(result))

    def test_no_backfill_when_top_twenty_lose_twelve_to_seen_ids(self):
        candidates = make_candidates(30)
        context = InjectionContext(
            rcpt="rcpt:abc",
            injected_ids=tuple(candidate["id"] for candidate in candidates[:12]),
        )
        result = select_injection(candidates, context, default_policy())
        self.assertEqual(len(result.items), 8)
        self.assertEqual(result.stats.deduped, 12)
        self.assertEqual(result.stats.injected, 8)
        self.assertEqual(entry_keys(result), [f"{index:04d}" for index in range(13, 21)])
        self.assertTrue(all(int(entry_id) <= 20 for entry_id in entry_keys(result)))

    def test_no_backfill_when_top_twenty_contain_two_duplicate_titles(self):
        candidates = make_candidates(30)
        candidates[1]["title"] = " 候选标题1！"
        candidates[4]["title"] = "候选标题1"
        result = select_injection(candidates, InjectionContext(rcpt="rcpt:abc"), default_policy())
        self.assertEqual(len(result.items), 18)
        self.assertEqual(result.stats.deduped, 2)
        self.assertNotIn("0002", entry_keys(result))
        self.assertNotIn("0005", entry_keys(result))
        self.assertTrue(all(int(entry_id) <= 20 for entry_id in entry_keys(result)))

    def test_batch_duplicate_node_id_counts_once(self):
        candidates = make_candidates(3)
        candidates.insert(1, dict(candidates[0]))
        result = select_injection(candidates, InjectionContext(rcpt="rcpt:abc"), default_policy())
        self.assertEqual(entry_keys(result), ["0001", "0002", "0003"])
        self.assertEqual(result.stats.deduped, 1)

    def test_drilled_ids_exclude_without_backfill(self):
        candidates = make_candidates(30)
        context = InjectionContext(rcpt="rcpt:abc", drilled_ids=("node:0001", "node:0002"))
        result = select_injection(candidates, context, default_policy())
        self.assertEqual(len(result.items), 18)
        self.assertNotIn("0001", entry_keys(result))
        self.assertNotIn("0002", entry_keys(result))
        self.assertTrue(all(int(entry_id) <= 20 for entry_id in entry_keys(result)))

    def test_injected_title_uses_normalized_matching(self):
        candidates = make_candidates(30)
        context = InjectionContext(rcpt="rcpt:abc", injected_titles=(" 候选标题1！",))
        result = select_injection(candidates, context, default_policy())
        self.assertEqual(len(result.items), 19)
        self.assertNotIn("0001", entry_keys(result))
        letters = [
            {"id": "node:A", "title": "PRD", "source_category": "user_direct", "score": 2},
            {"id": "node:B", "title": "其他", "source_category": "user_direct", "score": 1},
        ]
        latin = select_injection(
            letters, InjectionContext(rcpt="rcpt:abc", injected_titles=("prd！",)), default_policy()
        )
        self.assertEqual(entry_keys(latin), ["B"])

    def test_input_order_is_preserved_and_not_resorted_by_score(self):
        # v5.1.2 KU-PRD-C-6030 (T-1866): the upstream retrieval result set is
        # already stably tiered (substantive cards first, term_shell last;
        # (-score, node_id) inside each tier).  Injection must consume that
        # exact order: it may filter but must never re-sort by score, which
        # would promote a higher-scoring shell ahead of a substantive card.
        candidates = [
            {"node_id": "node:b", "title": "B", "source_category": "user_direct", "score": 2},
            {"node_id": "node:c", "title": "C", "source_category": "user_direct", "score": 5},
            {"node_id": "node:a", "title": "A", "source_category": "user_direct", "score": 2},
            {"node_id": "node:d", "title": "D", "source_category": "user_direct"},
        ]
        result = select_injection(candidates, InjectionContext(rcpt="rcpt:abc"), default_policy())
        self.assertEqual(entry_keys(result), ["b", "c", "a", "d"])

    def test_max_titles_one_keeps_upstream_substantive_before_higher_scoring_shell(self):
        candidates = [
            {
                "node_id": "node:card1",
                "title": "实质知识卡",
                "source_category": "user_confirmed",
                "score": 0.226514,
            },
            {
                "node_id": "node:shell1",
                "title": "V512KW01",
                "source_category": "user_confirmed",
                "score": 0.5,
            },
        ]
        policy = make_policy(max_titles=1)
        one = select_injection(candidates, InjectionContext(rcpt="rcpt:abc"), policy)
        self.assertEqual([item.id for item in one.items], ["card1"])
        self.assertEqual(one.stats.truncated_by_budget, 1)
        self.assertEqual(one.items[0].score, 0.226514)

        # max_titles >= 2 keeps the same upstream result set: the substantive
        # card stays first and the shell is still returned after it (not
        # excluded, and the score is carried through unchanged).
        two = select_injection(candidates, InjectionContext(rcpt="rcpt:abc"), make_policy(max_titles=2))
        self.assertEqual(
            [item.id for item in two.items], ["card1", "shell1"]
        )
        self.assertEqual([item.score for item in two.items], [0.226514, 0.5])

    def test_shell_only_candidates_are_still_selectable(self):
        shell = {
            "node_id": "node:shell1",
            "title": "V512KW01",
            "source_category": "user_confirmed",
            "score": 0.5,
        }
        one = select_injection(
            [shell], InjectionContext(rcpt="rcpt:abc"), make_policy(max_titles=1)
        )
        self.assertEqual([item.id for item in one.items], ["shell1"])
        self.assertFalse(one.empty)
        self.assertEqual(one.stats.injected, 1)
        self.assertEqual(one.stats.truncated_by_budget, 0)

    def test_tiered_budget_does_not_backfill_past_max_titles(self):
        # Upstream top-2 of a tiered result set are card1 + shell1.  Dedupe of
        # card1 must not pull card2 from rank 3 into the injection budget.
        candidates = [
            {"id": "node:card1", "title": "实质卡一", "source_category": "user_confirmed", "score": 0.3},
            {"id": "node:shell1", "title": "V512KW01", "source_category": "user_confirmed", "score": 0.5},
            {"id": "node:card2", "title": "实质卡二", "source_category": "user_confirmed", "score": 0.2},
        ]
        result = select_injection(
            candidates,
            InjectionContext(rcpt="rcpt:abc", injected_ids=("node:card1",)),
            make_policy(max_titles=2),
        )
        self.assertEqual([item.id for item in result.items], ["shell1"])
        self.assertEqual(result.stats.deduped, 1)
        self.assertEqual(result.stats.truncated_by_budget, 1)


class SourceGateAndAnchorTests(unittest.TestCase):
    def test_default_source_gate_allows_only_two_categories_of_four(self):
        candidates = []
        for category_index, category in enumerate(
            ("user_direct", "user_confirmed", "agent_inferred", "external_import")
        ):
            for item_index in range(5):
                candidates.append(
                    {
                        "id": f"node:{category}:{item_index}",
                        "title": f"{category}-标题-{item_index}",
                        "source_category": category,
                        "score": 100 - category_index * 5 - item_index,
                    }
                )
        result = select_injection(candidates, InjectionContext(rcpt="rcpt:abc"), default_policy())
        self.assertEqual(len(result.items), 10)
        self.assertTrue(
            all(item.source_category in ("user_direct", "user_confirmed") for item in result.items)
        )
        self.assertEqual(result.stats.source_filtered, 10)
        self.assertEqual(result.stats.candidates, 20)
        widened = select_injection(
            candidates,
            InjectionContext(rcpt="rcpt:abc"),
            make_policy(source_allow=("user_direct", "user_confirmed", "agent_inferred")),
        )
        self.assertEqual(len(widened.items), 15)
        self.assertEqual(widened.stats.source_filtered, 5)
        self.assertTrue(any(item.source_category == "agent_inferred" for item in widened.items))
        self.assertFalse(any(item.source_category == "external_import" for item in widened.items))

    def test_source_gate_runs_before_budget_truncation(self):
        candidates = [
            {
                "id": f"node:agent:{index}",
                "title": f"推断-{index}",
                "source_category": "agent_inferred",
                "score": 100 - index,
            }
            for index in range(5)
        ] + [
            {
                "id": f"node:user:{index}",
                "title": f"用户-{index}",
                "source_category": "user_direct",
                "score": 50 - index,
            }
            for index in range(5)
        ]
        result = select_injection(
            candidates, InjectionContext(rcpt="rcpt:abc"), make_policy(max_titles=3)
        )
        self.assertEqual(len(result.items), 3)
        self.assertTrue(all(item.source_category == "user_direct" for item in result.items))
        self.assertEqual(result.stats.source_filtered, 5)
        self.assertEqual(result.stats.truncated_by_budget, 2)

    def test_malformed_source_category_is_not_silently_accepted(self):
        candidates = [
            {"id": "node:upper", "title": "大写", "source_category": "USER_DIRECT", "score": 2},
            {"id": "node:spaced", "title": "空格", "source_category": " user_direct ", "score": 1},
            {"id": "node:ok", "title": "规范", "source_category": "user_direct", "score": 0},
        ]
        result = select_injection(candidates, InjectionContext(rcpt="rcpt:abc"), default_policy())
        self.assertEqual(entry_keys(result), ["ok"])
        self.assertEqual(result.stats.source_filtered, 2)

    def test_anchor_exclusion_default_and_switch_off_branch(self):
        anchor = {
            "id": "anchor:v1:scene:abc",
            "title": "场景锚点",
            "source_category": "user_direct",
            "score": 9999,
        }
        candidates = [anchor] + make_candidates(3)
        result = select_injection(candidates, InjectionContext(rcpt="rcpt:abc"), default_policy())
        self.assertEqual(len(result.items), 3)
        self.assertFalse(any(item.id.startswith("anchor:") for item in result.items))
        self.assertEqual(result.stats.candidates, 4)
        self.assertEqual(result.stats.source_filtered, 0)
        widened = select_injection(
            candidates,
            InjectionContext(rcpt="rcpt:abc"),
            make_policy(anchor_exclusion_enabled=False),
        )
        self.assertEqual(len(widened.items), 4)
        self.assertEqual(widened.items[0].id, "anchor:v1:scene:abc")
        anchor_only = select_injection([anchor], InjectionContext(rcpt="rcpt:abc"), default_policy())
        self.assertTrue(anchor_only.empty)
        self.assertIsNone(anchor_only.block)
        self.assertEqual(anchor_only.suppressed_reason, "no_candidates")
        self.assertEqual(anchor_only.stats.source_filtered, 0)

    def test_anchor_participates_in_propagation_but_not_knowledge_results(self):
        adjacency = {
            "node:S": ["anchor:v1:scene:abc"],
            "anchor:v1:scene:abc": ["node:K"],
        }
        before = json.dumps(adjacency, sort_keys=True)
        seen = set(["node:S"])
        queue = ["node:S"]
        order = []
        while queue:
            current = queue.pop(0)
            for nxt in adjacency.get(current, []):
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append(nxt)
                    order.append(nxt)
        self.assertIn("anchor:v1:scene:abc", seen)
        self.assertIn("node:K", seen)
        knowledge = filter_knowledge_node_ids(order, anchor_exclusion_enabled=True)
        self.assertEqual(knowledge, ("node:K",))
        self.assertEqual(json.dumps(adjacency, sort_keys=True), before)

        edges = {("node:S", "anchor:v1:scene:abc"): 0.5}
        edges[("node:S", "anchor:v1:scene:abc")] += 0.25
        self.assertEqual(edges[("node:S", "anchor:v1:scene:abc")], 0.75)
        result = select_injection(
            [{"id": "anchor:v1:scene:abc", "title": "场景锚点", "source_category": "user_direct"}]
            + make_candidates(1),
            InjectionContext(rcpt="rcpt:abc"),
            default_policy(),
        )
        self.assertEqual(entry_keys(result), ["0001"])
        self.assertEqual(json.dumps(adjacency, sort_keys=True), before)


class IdentityVisibleAndNoHitTests(unittest.TestCase):
    def test_identity_line_is_single_line_and_uses_independent_budget(self):
        candidates = make_candidates(5)
        result = select_injection(
            candidates,
            InjectionContext(anchor_binding="C:/work/proj", rcpt="rcpt:abc"),
            make_policy(max_titles=2),
        )
        self.assertEqual(len(result.items), 2)
        self.assertEqual(result.identity_line, "当前定位：C:/work/proj")
        self.assertNotIn("\n", result.identity_line)
        self.assertNotIn("\r", result.identity_line)
        self.assertEqual(len(result.block.entries), 2)
        without_binding = select_injection(
            candidates, InjectionContext(rcpt="rcpt:abc"), make_policy(max_titles=2)
        )
        self.assertIsNone(without_binding.identity_line)
        self.assertEqual(len(without_binding.items), 2)
        anchor_off = select_injection(
            candidates,
            InjectionContext(anchor_binding="C:/work/proj", rcpt="rcpt:abc"),
            make_policy(max_titles=2, anchor_exclusion_enabled=False),
        )
        self.assertEqual(anchor_off.identity_line, result.identity_line)
        multiline = select_injection(
            candidates,
            InjectionContext(anchor_binding="C:/work/proj\nnext", rcpt="rcpt:abc"),
            make_policy(max_titles=2),
        )
        self.assertEqual(multiline.identity_line, "当前定位：C:/work/proj next")
        self.assertNotIn("\n", multiline.identity_line)
        self.assertNotIn("\r", multiline.identity_line)

    def test_identity_line_is_not_a_knowledge_item(self):
        result = select_injection(
            [],
            InjectionContext(anchor_binding="C:/work/proj"),
            default_policy(),
        )
        self.assertTrue(result.empty)
        self.assertIsNone(result.block)
        self.assertEqual(result.identity_line, "当前定位：C:/work/proj")
        self.assertEqual(render_injection_text(result), "当前定位：C:/work/proj")

    def test_visible_off_invariants_and_summary_line(self):
        policy = make_policy(visible_enabled=False)
        candidates = [
            {"id": "node:u1", "title": "用户一", "source_category": "user_direct", "score": 3},
            {"id": "node:u2", "title": "用户二", "source_category": "user_direct", "score": 2},
            {"id": "node:ag1", "title": "推断一", "source_category": "agent_inferred", "score": 9},
            {"id": "node:ag2", "title": "推断二", "source_category": "agent_inferred", "score": 8},
            {"id": "node:ag3", "title": "推断三", "source_category": "agent_inferred", "score": 7},
        ]
        context = InjectionContext(
            anchor_binding="C:/work/proj", injected_ids=("node:u1",), rcpt="unused-token"
        )
        result = select_injection(candidates, context, policy)
        self.assertFalse(result.enabled)
        self.assertEqual(result.items, ())
        self.assertIsNone(result.block)
        self.assertIsNone(result.identity_line)
        self.assertTrue(result.empty)
        self.assertEqual(result.suppressed_reason, "visible_off")
        self.assertEqual(result.stats.injected, 0)
        self.assertEqual(result.stats.source_filtered, 3)
        self.assertEqual(result.stats.deduped, 1)
        expected = "记忆注入统计：注入标题 0 条｜来源门控跳过 3 条｜去重跳过 1 条"
        self.assertEqual(result.session_summary, expected)
        self.assertEqual(result.session_summary.count("\n"), 0)
        self.assertEqual(render_injection_text(result), "")
        self.assertEqual(
            render_injection_text(result, session_end=True), expected
        )
        self.assertIsNone(
            select_injection(candidates, context, make_policy(visible_enabled=False, session_summary_enabled=False)).session_summary
        )
        cumulative = select_injection(
            candidates,
            InjectionContext(
                anchor_binding="C:/work/proj",
                injected_ids=("node:u1",),
                cumulative_counts=SessionCounts(injected=3, source_skipped=4, dedupe_skipped=2),
            ),
            policy,
        )
        self.assertEqual(
            cumulative.session_summary,
            "记忆注入统计：注入标题 3 条｜来源门控跳过 4 条｜去重跳过 2 条",
        )

    def test_no_hit_auto_silent_and_active_query_structured(self):
        policy = default_policy()
        empty = select_injection([], InjectionContext(anchor_binding=None), policy)
        self.assertTrue(empty.empty)
        self.assertIsNone(empty.block)
        self.assertIsNone(empty.session_summary)
        self.assertIsNone(empty.identity_line)
        self.assertEqual(empty.suppressed_reason, "no_candidates")
        self.assertEqual(empty.stats.injected, 0)
        self.assertEqual(render_injection_text(empty), "")
        self.assertEqual(render_injection_text(empty, session_end=True), "")
        self.assertEqual(len(render_injection_text(empty).encode("utf-8")), 0)

        filtered = select_injection(
            make_candidates(3, "agent_inferred"),
            InjectionContext(rcpt="rcpt:abc"),
            policy,
        )
        self.assertTrue(filtered.empty)
        self.assertIsNone(filtered.block)
        self.assertEqual(filtered.suppressed_reason, "all_source_filtered")
        self.assertEqual(render_injection_text(filtered), "")

        deduped = select_injection(
            make_candidates(3),
            InjectionContext(
                rcpt="rcpt:abc",
                injected_ids=tuple(candidate["id"] for candidate in make_candidates(3)),
            ),
            policy,
        )
        self.assertTrue(deduped.empty)
        self.assertIsNone(deduped.block)
        self.assertEqual(deduped.suppressed_reason, "all_deduped")
        self.assertEqual(render_injection_text(deduped), "")

        payload = active_query_no_result("qid_opaque_123")
        self.assertEqual(
            payload,
            {
                "matches": [],
                "empty": True,
                "pending_related": 0,
                "query_id": "qid_opaque_123",
                "message": "未找到匹配记忆",
                "message_code": "no_matching_memory",
            },
        )
        with self.assertRaises(InjectionError) as caught:
            active_query_no_result("   ")
        self.assertEqual(caught.exception.code, "query_id_required")


class EntryWhitelistAndSchemaTests(unittest.TestCase):
    def test_entries_contain_only_whitelisted_fields_and_never_body(self):
        marker = "正文明文片段XYZ"
        candidate = {
            "id": "node:0001",
            "title": "标题",
            "source_category": "user_direct",
            "score": 0.9,
            "structure": {"relation": "upward", "path": ["0001"]},
            "body": marker,
            "reference_text": "REF-" + marker,
            "evidence": [{"kind": "observation", "note": "EV-" + marker}],
            "source_refs": [{"kind": "uri", "uri": "file:///" + marker}],
            "sensitivity": "high",
            "sensitive": True,
        }
        result = select_injection([candidate], InjectionContext(rcpt="rcpt:opaque-1"), default_policy())
        self.assertEqual(len(result.items), 1)
        item = result.items[0]
        self.assertEqual(set(item.to_dict()), {"id", "title", "source_category", "score", "structure"})
        self.assertEqual(item.id, "0001")
        self.assertEqual(item.source_category, "user_direct")
        serialized = json.dumps(result.to_dict(), ensure_ascii=False)
        self.assertNotIn(marker, serialized)
        self.assertNotIn("REF-", serialized)
        self.assertNotIn("EV-", serialized)
        self.assertNotIn("body", serialized)
        self.assertNotIn("reference_text", serialized)
        self.assertEqual(set(result.to_dict()["block"]), {"rcpt", "entries", "drill_hint"})
        self.assertEqual(
            set(result.to_dict()["stats"]),
            {"candidates", "source_filtered", "truncated_by_budget", "deduped", "injected"},
        )
        self.assertEqual(
            set(result.to_dict()),
            {"enabled", "items", "identity_line", "block", "session_summary", "empty", "suppressed_reason", "stats"},
        )

    def test_score_and_structure_are_optional_fields(self):
        candidate = InjectionCandidate(
            node_id="node:1", title="T", source_category="user_direct", score=None
        )
        result = select_injection([candidate], InjectionContext(rcpt="rcpt:abc"), default_policy())
        self.assertEqual(set(result.items[0].to_dict()), {"id", "title", "source_category"})
        with_score = InjectionCandidate(
            node_id="node:2", title="T2", source_category="user_confirmed", score=3
        )
        result2 = select_injection([with_score], InjectionContext(rcpt="rcpt:abc"), default_policy())
        self.assertEqual(result2.items[0].score, 3)
        self.assertIn("score", result2.items[0].to_dict())

    def test_rcpt_required_for_visible_non_empty_block(self):
        for bad in (None, "", "   "):
            with self.subTest(bad=bad):
                with self.assertRaises(InjectionError) as caught:
                    select_injection(
                        make_candidates(1), InjectionContext(rcpt=bad), default_policy()
                    )
                self.assertEqual(caught.exception.code, "rcpt_required")

    def test_mapping_context_and_parameter_source_policy(self):
        store = ParameterStore()
        try:
            result = select_injection(
                make_candidates(3),
                {
                    "injected_ids": ["node:0001"],
                    "injected_titles": [],
                    "drilled_ids": [],
                    "anchor_binding": None,
                    "rcpt": "rcpt:abc",
                },
                store,
            )
        finally:
            store.close()
        self.assertEqual(entry_keys(result), ["0002", "0003"])

    def test_rendered_text_only_contains_title_metadata_and_drill_hint(self):
        result = select_injection(
            make_candidates(2), InjectionContext(rcpt="rcpt:opaque"), default_policy()
        )
        text = render_injection_text(result)
        lines = text.split("\n")
        self.assertEqual(lines[0], "0001｜候选标题1｜user_direct")
        self.assertEqual(lines[1], "0002｜候选标题2｜user_direct")
        self.assertIn("rcpt:opaque", lines[2])
        self.assertIn("drill", lines[2].lower().replace("钻取", "drill"))
        self.assertEqual(len(lines), 3)


if __name__ == "__main__":
    unittest.main()
