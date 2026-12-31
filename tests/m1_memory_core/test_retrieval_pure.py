"""Pure retrieval helpers: snippet truncation, pointers/index ids, FTS terms, slices."""

from __future__ import annotations

import unittest

from m1_memory_core.retrieval import (
    RetrievalError,
    build_match_expr,
    build_original_index_ref,
    build_simple_tier,
    canonical_pointer,
    extract_terms,
    mode_for_channels,
    plan_reference_slice,
    render_preview,
    segment_text,
    validate_pointer,
)
from m1_memory_core.storage import sha256_hex


class PreviewTests(unittest.TestCase):
    def test_head_and_tail_rule(self) -> None:
        self.assertEqual(render_preview("abcdefg", 2, 2), "ab\u2026fg")
        self.assertEqual(render_preview("abcd", 2, 2), "abcd")
        self.assertEqual(render_preview(" a\nb ", 10, 10), " a\nb ")

    def test_emoji_are_code_points_not_surrogates(self) -> None:
        text = "a\U0001f600b\U0001f600c\U0001f600d"
        preview = render_preview(text, 2, 2)
        self.assertEqual(preview, "a\U0001f600\u2026\U0001f600d")
        self.assertTrue(all(not (0xD800 <= ord(ch) <= 0xDFFF) for ch in preview))

    def test_zero_side_rules(self) -> None:
        self.assertEqual(render_preview("abcdef", 0, 3), "def")
        self.assertEqual(render_preview("abcdef", 3, 0), "abc")
        self.assertEqual(render_preview("ab", 0, 5), "ab")
        self.assertEqual(render_preview("abcdef", 0, 0), "")

    def test_negative_or_bool_arguments_rejected(self) -> None:
        with self.assertRaises(ValueError):
            render_preview("abc", -1, 2)
        with self.assertRaises(ValueError):
            render_preview("abc", True, 2)


class FtsTextTests(unittest.TestCase):
    def test_cjk_characters_are_separated_for_unicode61(self) -> None:
        segmented = segment_text("检索bge-m3模型")
        self.assertIn(" 检  索 ", segmented)
        self.assertIn(" 模  型 ", segmented)
        self.assertEqual(build_match_expr("检索与原文"), '"检 索 与 原 文"')

    def test_whitespace_segments_are_anded_phrases(self) -> None:
        expr = build_match_expr("bge-m3 模型")
        self.assertEqual(expr, '"bge m3" AND "模 型"')
        self.assertEqual(extract_terms("模型 模型 bge-m3"), ("模型", "bge-m3"))

    def test_punctuation_only_query_has_no_expression(self) -> None:
        self.assertEqual(build_match_expr("  !!!  ?? "), "")
        self.assertEqual(extract_terms("..."), ())
        self.assertEqual(build_match_expr('a"b'), '"a b"')


class ModeTests(unittest.TestCase):
    def test_mode_order_is_fixed(self) -> None:
        self.assertEqual(mode_for_channels(["semantic", "keyword"]), ("keyword+semantic", "关键词+语义检索"))
        self.assertEqual(mode_for_channels(["keyword"]), ("keyword", "关键词检索"))
        self.assertEqual(mode_for_channels(["semantic"]), ("semantic", "语义检索"))
        tier = build_simple_tier(text="abcdefg", source_field="body", channels=["keyword"], head=2, tail=2)
        self.assertEqual(tier["rendered"], "关键词检索：ab\u2026fg")


class IndexRefTests(unittest.TestCase):
    def _pointer(self, **overrides):
        value = {
            "host": "dsh",
            "session": "s1",
            "turn": "t1",
            "offset": {"start": 0, "end": 3},
            "sha256": sha256_hex("abc"),
        }
        value.update(overrides)
        return value

    def test_index_ref_is_deterministic_and_pointer_derived(self) -> None:
        pointer = self._pointer()
        ref_id = build_original_index_ref(pointer)
        self.assertRegex(ref_id, r"^orig:v1:[0-9a-f]{32}$")
        self.assertEqual(ref_id, build_original_index_ref(dict(pointer)))
        self.assertEqual(
            ref_id,
            build_original_index_ref({**pointer, "extra": "ignored", "offset": {"start": 0, "end": 3, "z": 1}}),
        )
        self.assertNotEqual(ref_id, build_original_index_ref(self._pointer(session="s2")))
        self.assertNotEqual(
            ref_id, build_original_index_ref(self._pointer(offset={"start": 1, "end": 4}))
        )

    def test_pointer_validation_rejects_bad_shapes(self) -> None:
        bad_values = [
            None,
            "x",
            {**self._pointer(), "host": " "},
            {**self._pointer(), "sha256": "A" * 64},
            {**self._pointer(), "offset": {"start": 2, "end": 2}},
            {**self._pointer(), "offset": {"start": -1, "end": 2}},
            {**self._pointer(), "offset": {"start": True, "end": 2}},
            {**self._pointer(), "offset": None},
        ]
        for value in bad_values:
            with self.assertRaises(RetrievalError) as ctx:
                validate_pointer(value)
            self.assertEqual(ctx.exception.code, "reference_pointer_invalid")

    def test_canonical_pointer_drops_additive_keys(self) -> None:
        pointer = {**self._pointer(), "extra": "x", "offset": {"start": 0, "end": 3, "z": 1}}
        canonical = canonical_pointer(pointer)
        self.assertEqual(set(canonical), {"host", "session", "turn", "offset", "sha256"})
        self.assertEqual(set(canonical["offset"]), {"start", "end"})


class SliceTests(unittest.TestCase):
    def test_hard_cut_and_hash(self) -> None:
        host = "abcdefg"
        plan = plan_reference_slice(host, start=1, max_chars=3, prefer_natural_boundary=False)
        self.assertEqual(plan["text"], "bcd")
        self.assertEqual(plan["offset"], {"start": 1, "end": 4})
        self.assertEqual(plan["sha256"], sha256_hex("bcd"))

    def test_natural_boundary_preferred_when_truncating(self) -> None:
        host = "第一行\n第二行内容很长"
        plan = plan_reference_slice(host, start=0, max_chars=6, prefer_natural_boundary=True)
        self.assertEqual(plan["text"], "第一行\n")
        self.assertEqual(plan["offset"], {"start": 0, "end": 4})
        hard = plan_reference_slice(host, start=0, max_chars=6, prefer_natural_boundary=False)
        self.assertEqual(hard["text"], "第一行\n第二")
        whole = plan_reference_slice("短文本", start=0, max_chars=99, prefer_natural_boundary=True)
        self.assertEqual(whole["text"], "短文本")
        self.assertEqual(whole["offset"]["end"], len("短文本"))

    def test_emoji_code_point_offsets(self) -> None:
        host = "a\U0001f600bc"
        plan = plan_reference_slice(host, start=1, max_chars=2, prefer_natural_boundary=False)
        self.assertEqual(plan["text"], "\U0001f600b")
        self.assertEqual(plan["offset"], {"start": 1, "end": 3})
        self.assertEqual(plan["sha256"], sha256_hex("\U0001f600b"))


if __name__ == "__main__":
    unittest.main()
