"""Pure term normalization / extraction helpers (5767, T10)."""

from __future__ import annotations

import unittest

from m1_memory_core.retrieval import (
    TRADITIONAL_SIMPLIFIED_MAP,
    extract_query_terms,
    normalize_term_title,
)


class TermTextHelperTests(unittest.TestCase):
    def test_normalize_matches_external_flags(self) -> None:
        self.assertEqual(normalize_term_title("  ＡＰＩ  "), "api")
        self.assertEqual(normalize_term_title(" API ", case_fold_latin=False), "API")
        self.assertEqual(normalize_term_title(" A\t B "), "a b")
        self.assertEqual(normalize_term_title(" 词。 "), "词")
        self.assertEqual(
            normalize_term_title("  词  ", trim=False, collapse_whitespace=False),
            "  词  ",
        )
        self.assertEqual(
            normalize_term_title("  词  ", trim=False, collapse_whitespace=False, strip_trailing_punctuation=False),
            "  词  ",
        )
        # No stemming / no semantic merge.
        self.assertNotEqual(normalize_term_title("running"), normalize_term_title("run"))
        # NFKC full-width -> ASCII when enabled, distinct when disabled.
        self.assertEqual(normalize_term_title("ＡＩ"), "ai")
        self.assertEqual(normalize_term_title("ＡＩ", case_fold_latin=False), "AI")
        self.assertEqual(normalize_term_title("ＡＩ", nfkc=False), "ＡＩ")

    def test_traditional_simplified_is_builtin_fixed_table(self) -> None:
        self.assertIn("記", TRADITIONAL_SIMPLIFIED_MAP)
        self.assertIn("憶", TRADITIONAL_SIMPLIFIED_MAP)
        self.assertEqual(normalize_term_title("記憶", traditional_simplified=True), "记忆")
        self.assertEqual(normalize_term_title("記憶", traditional_simplified=False), "記憶")
        table_chars = "".join(key for key, value in TRADITIONAL_SIMPLIFIED_MAP.items() if key != value)
        self.assertTrue(table_chars)
        for key, value in TRADITIONAL_SIMPLIFIED_MAP.items():
            self.assertEqual(len(key), 1)
            self.assertEqual(len(value), 1)

    def test_extract_terms_weights_dedupe_and_max_terms(self) -> None:
        weighted = extract_query_terms("alpha beta alpha gamma delta", max_terms=2)
        self.assertEqual([item["term"] for item in weighted], ["alpha", "beta"])
        self.assertEqual(weighted[0]["weight"], 2)
        terms = [f"term{i}" for i in range(30)]
        extracted = extract_query_terms(" ".join(terms), max_terms=6)
        self.assertEqual([item["term"] for item in extracted], terms[:6])
        self.assertEqual(len(extract_query_terms(" ".join(terms), max_terms=8)), 8)
        # max_terms is enforced (N is configurable upstream); invalid values raise.
        with self.assertRaises(ValueError):
            extract_query_terms("alpha", max_terms=0)
        with self.assertRaises(ValueError):
            extract_query_terms(123, max_terms=2)  # type: ignore[arg-type]

    def test_extract_terms_never_emits_whole_sentence(self) -> None:
        for sentence in (
            "这是一个完整的查询句子",
            "请帮我查找关于记忆架构的笔记",
            "今天天气很好我们去公园散步吧",
            "what is the memory architecture",
        ):
            extracted = extract_query_terms(sentence, max_terms=8)
            terms = [item["term"] for item in extracted]
            self.assertNotIn(sentence.strip(), terms)
            self.assertNotIn(sentence.strip(), [item["term"] for item in extract_query_terms(sentence, max_terms=50)])
        self.assertEqual(extract_query_terms("这是一个完整的查询句子"), [])
        self.assertEqual(extract_query_terms("请帮我查找关于记忆架构的笔记"), [])
        self.assertEqual(extract_query_terms("the and of 的 了 吗"), [])

    def test_extract_terms_stopwords_and_mixed_runs(self) -> None:
        self.assertEqual(
            [item["term"] for item in extract_query_terms("如何优化记忆检索")],
            ["优化记忆检索"],
        )
        mixed = extract_query_terms("API设计 api")
        self.assertEqual([item["term"] for item in mixed], ["API", "设计", "api"])
        # Whitespace and punctuation split terms; domain words survive.
        self.assertEqual(
            [item["term"] for item in extract_query_terms("记忆，架构。概念升格！")],
            ["记忆", "架构", "概念升格"],
        )
        # A single short query word is still a valid term.
        self.assertEqual([item["term"] for item in extract_query_terms("记忆")], ["记忆"])
        # ASCII technical forms keep internal dots/plus/minus.
        self.assertEqual(
            [item["term"] for item in extract_query_terms("v5.1 C++ e-mail")],
            ["v5.1", "C++", "e-mail"],
        )
        # Pure digits are not word nodes.
        self.assertEqual(extract_query_terms("30 100"), [])


if __name__ == "__main__":
    unittest.main()
