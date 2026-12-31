import hashlib
import json
import re
import tempfile
import unittest
from pathlib import Path

from m2_memory_policy.injection import (
    InjectionContext,
    InjectionPolicy,
    render_injection_text,
    select_injection,
)
from m2_memory_policy.parameters import ParameterStore, load_registry_document
from m4_channels_hosts.mcp.stable_core import render_stable_core

ROOT = Path(__file__).resolve().parents[2]


def make_candidates(count):
    return [
        {
            "id": f"node:{index:04d}",
            "title": f"候选标题{index}",
            "source_category": "user_direct",
            "score": 1000 - index,
        }
        for index in range(1, count + 1)
    ]


class Ct03CompatibilityTests(unittest.TestCase):
    def test_stable_core_render_matches_frozen_ct03_and_prefix_is_preserved(self):
        document = json.loads((ROOT / "spec" / "ct03_prompt_block.json").read_text(encoding="utf-8"))
        stable = document["stable_core"]
        expected_sha = document["block_render"]["stable_core_sha256"]
        store = ParameterStore()
        try:
            rendered = render_stable_core(store)
            self.assertEqual(len(rendered), document["block_render"]["chars"])
            self.assertEqual(len(rendered), document["block_render"]["chars"])
        finally:
            store.close()
        self.assertEqual(hashlib.sha256(rendered.encode("utf-8")).hexdigest(), expected_sha)
        self.assertEqual(document["block_render"]["instructions_sha256"], expected_sha)
        self.assertEqual(stable["max_chars"], 1600)

        store = ParameterStore()
        try:
            result = select_injection(
                make_candidates(2),
                InjectionContext(rcpt="rcpt:opaque"),
                store,
            )
        finally:
            store.close()
        injection_text = render_injection_text(result)
        self.assertNotIn("## KnowU 本地记忆", injection_text)
        combined = rendered + "\n" + injection_text
        self.assertTrue(combined.startswith(rendered))
        rendered_bytes = rendered.encode("utf-8")
        combined_bytes = combined.encode("utf-8")
        self.assertTrue(combined_bytes.startswith(rendered_bytes))
        self.assertEqual(
            hashlib.sha256(combined_bytes[: len(rendered_bytes)]).hexdigest(),
            expected_sha,
        )
        self.assertIn("0001｜候选标题1｜user_direct", injection_text)
        self.assertIn("rcpt:opaque", injection_text)
        self.assertIn("钻取", injection_text)

    def test_stable_core_enforces_max_chars_and_reports_warning(self):
        with tempfile.TemporaryDirectory(prefix="knowu-stable-limit-") as tmp:
            path = Path(tmp) / "parameters.json"
            path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "overrides": {"prompt.stable_core.max_chars": 100},
                    }
                ),
                encoding="utf-8",
            )
            store = ParameterStore(path)
            warnings = []
            try:
                rendered = render_stable_core(store, on_warning=warnings.append)
                self.assertEqual(len(rendered), 100)
                self.assertEqual(rendered, render_stable_core(store, on_warning=warnings.append))
            finally:
                store.close()
            self.assertTrue(any(item["code"] == "stable_core_max_chars_exceeded" for item in warnings))
            self.assertTrue(any(item["key"] == "prompt.stable_core.max_chars" for item in warnings))

    def test_oversized_template_version_cannot_exceed_stable_core_limit(self):
        with tempfile.TemporaryDirectory(prefix="knowu-stable-template-") as tmp:
            path = Path(tmp) / "parameters.json"
            path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "overrides": {
                            "note_taking.prompt_template_version": "x" * 5000,
                        },
                    }
                ),
                encoding="utf-8",
            )
            store = ParameterStore(path)
            try:
                rendered = render_stable_core(store)
            finally:
                store.close()
            self.assertEqual(len(rendered), 1600)


class ContractRegistryHygieneTests(unittest.TestCase):
    def test_injection_parameters_exist_in_registry_and_match_appendix_defaults(self):
        registry = load_registry_document()
        specs = {spec["key"]: spec for spec in registry["keys"]}
        appendix = json.loads(
            (ROOT / "spec" / "write-inject-edge-policy.appendix.json").read_text(encoding="utf-8")
        )
        owned = {row["key"]: row for row in appendix["parameters"]["t1666_owned"]}
        required_keys = {
            "inject.max_titles",
            "inject.visible_enabled",
            "inject.source_allow",
            "inject.anchor_exclusion_enabled",
            "inject.session_summary.enabled",
            "inject.dedupe.window_scope",
            "inject.dedupe.window_turns",
            "inject.dedupe.max_seen_ids",
            "dedupe.title_normalize.nfkc",
            "dedupe.title_normalize.trim",
            "dedupe.title_normalize.collapse_whitespace",
            "dedupe.title_normalize.strip_trailing_punctuation",
            "dedupe.title_normalize.case_fold_latin",
            "feedback.exposure.window_seconds",
        }
        for key in required_keys:
            self.assertIn(key, specs)
            if key in owned:
                self.assertEqual(specs[key]["default"], owned[key]["default"])
        store = ParameterStore()
        try:
            policy = InjectionPolicy.from_parameters(store)
        finally:
            store.close()
        self.assertEqual(policy.max_titles, specs["inject.max_titles"]["default"])
        self.assertEqual(list(policy.source_allow), specs["inject.source_allow"]["default"])
        self.assertEqual(policy.visible_enabled, specs["inject.visible_enabled"]["default"])
        self.assertEqual(
            policy.anchor_exclusion_enabled, specs["inject.anchor_exclusion_enabled"]["default"]
        )

    def test_no_sensitivity_parameters_and_no_token_budget_in_sources(self):
        registry = load_registry_document()
        keys = [spec["key"] for spec in registry["keys"]]
        for key in keys:
            if key == "note_taking.sensitive_capture":
                # KU-PRD-C-6000 requires this note-taking boundary parameter; the
                # legacy "no sensitivity parameters" guard still applies to all others.
                continue
            self.assertNotRegex(key, r"(?i)sensitiv|敏感")
        for path in sorted((ROOT / "m2_memory_policy" / "injection").glob("*.py")):
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"(?i)tiktoken|max_tokens|token_budget")
            self.assertNotRegex(text, r"\b(?:8685|114|3453)\b")

    def test_result_and_entry_fields_match_frozen_appendix_schema(self):
        appendix = json.loads(
            (ROOT / "spec" / "write-inject-edge-policy.appendix.json").read_text(encoding="utf-8")
        )
        schema = appendix["schemas"]["injection_result"]
        entry_schema = appendix["schemas"]["injection_entry"]
        store = ParameterStore()
        try:
            result = select_injection(
                make_candidates(2), InjectionContext(rcpt="rcpt:abc"), store
            )
            payload = result.to_dict()
        finally:
            store.close()
        self.assertTrue(set(schema["required"]).issubset(payload.keys()))
        self.assertTrue(set(schema["stats_fields"]).issubset(payload["stats"].keys()))
        self.assertEqual(set(payload["block"].keys()), set(schema["block_fields"]))
        entry = payload["items"][0]
        self.assertTrue(set(entry_schema["required"]).issubset(entry.keys()))
        allowed_entry_keys = set(entry_schema["required"]) | set(entry_schema["optional"])
        self.assertTrue(set(entry.keys()).issubset(allowed_entry_keys))
        for forbidden in entry_schema["forbidden"]:
            self.assertNotIn(forbidden, entry)
        self.assertIn(payload["suppressed_reason"], schema["suppressed_reason_enum"])
        self.assertLessEqual(len(payload["items"]), result.stats.injected)

    def test_visible_off_invariant_matches_appendix_clause(self):
        store = ParameterStore()
        try:
            from dataclasses import replace

            policy = InjectionPolicy.from_parameters(store)
            visible_off = replace(policy, visible_enabled=False)
            result = select_injection(
                make_candidates(2),
                InjectionContext(anchor_binding="C:/work/proj"),
                visible_off,
            )
        finally:
            store.close()
        self.assertFalse(result.enabled)
        self.assertEqual(result.items, ())
        self.assertIsNone(result.block)
        self.assertIsNone(result.identity_line)
        self.assertTrue(result.empty)
        self.assertEqual(result.suppressed_reason, "visible_off")
        self.assertEqual(result.stats.injected, 0)


if __name__ == "__main__":
    unittest.main()
