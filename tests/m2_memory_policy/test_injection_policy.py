import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from m2_memory_policy.injection import (
    InjectionConfigurationError,
    InjectionPolicy,
    TitleNormalizeFlags,
    candidate_from_node,
    classify_provenance,
    compute_status_stats,
    filter_knowledge_node_ids,
    is_anchor_id,
    normalize_title,
    short_id,
    stats_from_active_ids,
    with_status_stats,
)
from m2_memory_policy.parameters import ParameterStore, load_registry_document

ROOT = Path(__file__).resolve().parents[2]


class FakeParameters:
    def __init__(self, values):
        self.values = dict(values)
        self.read_keys = []

    def get(self, key):
        self.read_keys.append(key)
        return self.values[key]


def active_default_values():
    store = ParameterStore()
    try:
        return {key: store.get(key) for key in store.active_keys()}
    finally:
        store.close()


class InjectionPolicyLoadingTests(unittest.TestCase):
    def test_defaults_come_from_authoritative_registry(self):
        store = ParameterStore()
        try:
            policy = InjectionPolicy.from_parameters(store)
        finally:
            store.close()
        self.assertEqual(policy.max_titles, 20)
        self.assertEqual(policy.source_allow, ("user_direct", "user_confirmed"))
        self.assertTrue(policy.visible_enabled)
        self.assertTrue(policy.session_summary_enabled)
        self.assertTrue(policy.anchor_exclusion_enabled)
        self.assertEqual(policy.dedupe_window_scope, "session")
        self.assertEqual(policy.dedupe_window_turns, 20)
        self.assertEqual(policy.max_seen_ids, 500)
        self.assertTrue(policy.title_normalize.nfkc)
        self.assertTrue(policy.title_normalize.trim)
        self.assertTrue(policy.title_normalize.collapse_whitespace)
        self.assertTrue(policy.title_normalize.strip_trailing_punctuation)
        self.assertTrue(policy.title_normalize.case_fold_latin)
        self.assertEqual(policy.feedback_exposure_window_seconds, 86400)

    def test_overrides_change_injection_policy(self):
        with tempfile.TemporaryDirectory(prefix="knowu-injection-policy-") as temp_name:
            path = Path(temp_name) / "parameters.json"
            path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "overrides": {
                            "inject.max_titles": 5,
                            "inject.source_allow": ["agent_inferred", "external_import"],
                            "inject.visible_enabled": False,
                            "inject.session_summary.enabled": False,
                            "inject.anchor_exclusion_enabled": False,
                            "inject.dedupe.window_scope": "turns",
                            "inject.dedupe.window_turns": 3,
                            "inject.dedupe.max_seen_ids": 7,
                            "dedupe.title_normalize.nfkc": False,
                            "feedback.exposure.window_seconds": 172800,
                        },
                    }
                ),
                encoding="utf-8",
            )
            store = ParameterStore(path)
            try:
                policy = InjectionPolicy.from_parameters(store)
            finally:
                store.close()
        self.assertEqual(policy.max_titles, 5)
        self.assertEqual(policy.source_allow, ("agent_inferred", "external_import"))
        self.assertFalse(policy.visible_enabled)
        self.assertFalse(policy.session_summary_enabled)
        self.assertFalse(policy.anchor_exclusion_enabled)
        self.assertEqual(policy.dedupe_window_scope, "turns")
        self.assertEqual(policy.dedupe_window_turns, 3)
        self.assertEqual(policy.max_seen_ids, 7)
        self.assertFalse(policy.title_normalize.nfkc)
        self.assertEqual(policy.feedback_exposure_window_seconds, 172800)

    def test_loader_reads_every_owned_key_and_has_no_hidden_defaults(self):
        values = active_default_values()
        source = FakeParameters(values)
        InjectionPolicy.from_parameters(source)
        expected_keys = {
            "inject.max_titles",
            "inject.source_allow",
            "inject.visible_enabled",
            "inject.session_summary.enabled",
            "inject.anchor_exclusion_enabled",
            "inject.dedupe.window_scope",
            "inject.dedupe.window_turns",
            "inject.dedupe.max_seen_ids",
            "feedback.exposure.window_seconds",
            "dedupe.title_normalize.nfkc",
            "dedupe.title_normalize.trim",
            "dedupe.title_normalize.collapse_whitespace",
            "dedupe.title_normalize.strip_trailing_punctuation",
            "dedupe.title_normalize.case_fold_latin",
        }
        self.assertEqual(set(source.read_keys), expected_keys)
        with self.assertRaises(KeyError):
            InjectionPolicy.from_parameters(FakeParameters({}))

    def test_malformed_parameter_values_raise_structured_errors(self):
        mutations = (
            {"inject.max_titles": 0},
            {"inject.max_titles": "20"},
            {"inject.dedupe.window_scope": "global"},
            {"inject.dedupe.window_turns": 0},
            {"inject.dedupe.max_seen_ids": 0},
            {"inject.source_allow": []},
            {"inject.source_allow": ["user_direct", "user_direct"]},
            {"inject.source_allow": ["not_a_category"]},
            {"inject.visible_enabled": "yes"},
            {"inject.session_summary.enabled": 1},
            {"inject.anchor_exclusion_enabled": None},
            {"feedback.exposure.window_seconds": 0},
            {"dedupe.title_normalize.nfkc": 1},
        )
        baseline = active_default_values()
        for changes in mutations:
            values = dict(baseline)
            values.update(changes)
            with self.subTest(changes=changes):
                with self.assertRaises(InjectionConfigurationError) as caught:
                    InjectionPolicy.from_parameters(FakeParameters(values))
                self.assertEqual(caught.exception.code, "invalid_parameter")


class NormalizeAndProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.flags = TitleNormalizeFlags(
            nfkc=True,
            trim=True,
            collapse_whitespace=True,
            strip_trailing_punctuation=True,
            case_fold_latin=True,
        )

    def test_title_normalization_order(self):
        self.assertEqual(normalize_title("ＡＢＣ！　", self.flags), "abc")
        self.assertEqual(normalize_title(" abc ", self.flags), "abc")
        self.assertEqual(normalize_title(" 候选  标题1！ ", self.flags), "候选 标题1")
        self.assertEqual(normalize_title("PRD。", self.flags), "prd")
        self.assertEqual(normalize_title("候选标题1！", self.flags), normalize_title(" 候选标题1！", self.flags))

    def test_normalization_switches(self):
        without_nfkc = TitleNormalizeFlags(
            nfkc=False,
            trim=True,
            collapse_whitespace=True,
            strip_trailing_punctuation=True,
            case_fold_latin=True,
        )
        without_case = TitleNormalizeFlags(
            nfkc=True,
            trim=True,
            collapse_whitespace=True,
            strip_trailing_punctuation=True,
            case_fold_latin=False,
        )
        self.assertNotEqual(normalize_title("ＡＢＣ！", without_nfkc), "abc")
        self.assertEqual(normalize_title("ABC", without_case), "ABC")

    def test_provenance_mapping_and_confirmation_override(self):
        cases = {
            "user": "user_direct",
            "user_confirmed": "user_confirmed",
            "confirmed": "user_confirmed",
            "agent": "agent_inferred",
            "retrieval_event": "agent_inferred",
            "system": "agent_inferred",
            "session": "agent_inferred",
            "import": "external_import",
            "external_import": "external_import",
            "document": "external_import",
            "unknown_x": "agent_inferred",
        }
        for source_kind, expected in cases.items():
            with self.subTest(source_kind=source_kind):
                self.assertEqual(classify_provenance({"source_kind": source_kind}).value, expected)
        self.assertEqual(classify_provenance({}).value, "agent_inferred")
        self.assertEqual(classify_provenance({"source_kind": None}).value, "agent_inferred")
        confirmed = {
            "source_kind": "agent",
            "evidence": [{"kind": "event", "event_id": "user_confirmed:evt-9"}],
        }
        self.assertEqual(classify_provenance(confirmed).value, "user_confirmed")
        self.assertEqual(classify_provenance({"source_kind": "import", "evidence": confirmed["evidence"]}).value, "user_confirmed")
        for weak_event in ("user_confirmed:", "confirmed:evt-9", "xuser_confirmed:evt"):
            with self.subTest(weak_event=weak_event):
                node = {"source_kind": "agent", "evidence": [{"kind": "event", "event_id": weak_event}]}
                self.assertEqual(classify_provenance(node).value, "agent_inferred")
        self.assertEqual(
            classify_provenance(
                {"source_kind": "agent", "evidence": [{"kind": "citation", "event_id": "user_confirmed:evt"}]}
            ).value,
            "agent_inferred",
        )
        node = SimpleNamespace(source_kind="user", evidence=())
        self.assertEqual(classify_provenance(node).value, "user_direct")

    def test_anchor_detection_short_id_and_knowledge_filter(self):
        self.assertTrue(is_anchor_id("anchor:v1:scene:abc"))
        self.assertTrue(is_anchor_id("anchor:v1:session:abc"))
        self.assertFalse(is_anchor_id("node:abc"))
        self.assertFalse(is_anchor_id(None))
        self.assertEqual(short_id("node:abc"), "abc")
        self.assertEqual(short_id("anchor:v1:scene:abc"), "anchor:v1:scene:abc")
        self.assertEqual(short_id("plain-id"), "plain-id")
        ids = ["node:a", "anchor:v1:scene:b", "node:c"]
        self.assertEqual(
            filter_knowledge_node_ids(ids, anchor_exclusion_enabled=True),
            ("node:a", "node:c"),
        )
        self.assertEqual(
            filter_knowledge_node_ids(ids, anchor_exclusion_enabled=False),
            ("node:a", "anchor:v1:scene:b", "node:c"),
        )

    def test_candidate_from_node_joins_provenance(self):
        node = SimpleNamespace(
            id="node:0001",
            title="用户规则",
            source_kind="agent",
            evidence=[{"kind": "event", "event_id": "user_confirmed:evt-1"}],
        )
        candidate = candidate_from_node(node, score=0.75, structure={"relation": "upward", "path": ["0001"]})
        self.assertEqual(candidate.node_id, "node:0001")
        self.assertEqual(candidate.title, "用户规则")
        self.assertEqual(candidate.source_category, "user_confirmed")
        self.assertEqual(candidate.score, 0.75)
        self.assertEqual(candidate.structure["relation"], "upward")


class StatusStatsTests(unittest.TestCase):
    def test_identity_and_anchor_detection_by_prefix_not_type(self):
        nodes = [
            {"id": "node:1", "status": "active"},
            {"id": "node:2", "status": "active", "type": "anchor"},
            {"id": "node:3", "status": "active"},
            {"id": "anchor:v1:scene:a", "status": "active"},
            {"id": "anchor:v1:session:b", "status": "active", "type": None},
            {"id": "anchor:v1:global:c", "status": "archived"},
            {"id": "node:4", "status": "rejected"},
        ]
        stats = compute_status_stats(nodes)
        self.assertEqual(stats.knowledge_nodes, 3)
        self.assertEqual(stats.anchor_nodes, 2)
        self.assertEqual(stats.active_total, 5)
        self.assertEqual(stats.knowledge_nodes + stats.anchor_nodes, stats.active_total)
        self.assertEqual(
            stats.to_dict(),
            {"knowledge_nodes": 3, "anchor_nodes": 2, "active_total": 5},
        )
        from_ids = stats_from_active_ids(
            ["node:a", "node:b", "anchor:v1:scene:x", "anchor:v1:global:y"]
        )
        self.assertEqual(from_ids.to_dict(), {"knowledge_nodes": 2, "anchor_nodes": 2, "active_total": 4})
        merged = with_status_stats({"ok": True, "active_total": 999}, from_ids)
        self.assertTrue(merged["ok"])
        self.assertEqual(merged["knowledge_nodes"], 2)
        self.assertEqual(merged["active_total"], 4)

    def test_no_historical_counts_or_sensitivity_params_in_sources(self):
        forbidden_counts = re.compile(r"\b(?:8685|114|3453)\b")
        for path in sorted((ROOT / "m2_memory_policy" / "injection").glob("*.py")):
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(forbidden_counts.search(text), path.name)
        registry = load_registry_document()
        keys = [spec["key"] for spec in registry["keys"]]
        sensitive = [
            key
            for key in keys
            if any(token in key.lower() for token in ("sensitive", "sensitivity", "敏感"))
            and key != "note_taking.sensitive_capture"  # KU-PRD-C-6000 required boundary parameter
        ]
        self.assertEqual(sensitive, [])


if __name__ == "__main__":
    unittest.main()
