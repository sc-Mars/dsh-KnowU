"""Pure text helpers: code-point snippets, FTS terms, pointer/index-ref and slice rules."""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Mapping

from ..storage import canonical_json, sha256_hex
from .errors import RetrievalError

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX32_PREFIX_RE = re.compile(r"^[0-9a-f]{32}")
_ELLIPSIS = "\u2026"
_SOURCE_PRIORITY = ("reference_text", "body", "title")
_FTS_COLUMNS = {
    "title": "title_idx",
    "body": "body_idx",
    "reference_text": "ref_idx",
}
_MODE_LABELS = {
    "keyword": "关键词检索",
    "semantic": "语义检索",
    "keyword+semantic": "关键词+语义检索",
    "structural": "结构检索",
    "related": "相关检索",
    "supersede": "替代链检索",
}
_MODE_CHANNEL_ORDER = ("keyword", "semantic", "structural", "related", "supersede")

_TERM_TRAILING_PUNCTUATION = "。．.!！?？;；,，、:：…"
_TERM_ASCII_FOLD = str.maketrans(
    {upper: lower for upper, lower in zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")}
)
_TERM_CLAUSE_SPLIT_RE = re.compile(r"[\s,，。;；!！?？:：、|/\\()（）\[\]【】\"'“”‘’]+")
_TERM_RUN_RE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9_.+\-]*|[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+"
)
_MAX_CJK_TERM_CHARS = 8
_MAX_ASCII_TERM_CHARS = 64

# Built-in fixed table only (no third-party dependency).  This is deliberately a
# small, documented character map used only when the external switch
# ``term_extract.normalize.traditional_simplified`` is enabled.
TRADITIONAL_SIMPLIFIED_MAP = {
    "並": "并",
    "併": "并",
    "來": "来",
    "係": "系",
    "個": "个",
    "備": "备",
    "傳": "传",
    "刪": "删",
    "則": "则",
    "劃": "划",
    "動": "动",
    "務": "务",
    "匯": "汇",
    "問": "问",
    "啟": "启",
    "單": "单",
    "嘗": "尝",
    "圍": "围",
    "圖": "图",
    "報": "报",
    "場": "场",
    "學": "学",
    "實": "实",
    "審": "审",
    "寫": "写",
    "對": "对",
    "導": "导",
    "層": "层",
    "庫": "库",
    "徑": "径",
    "從": "从",
    "復": "复",
    "態": "态",
    "憶": "忆",
    "應": "应",
    "換": "换",
    "擇": "择",
    "據": "据",
    "敗": "败",
    "數": "数",
    "時": "时",
    "條": "条",
    "構": "构",
    "標": "标",
    "樣": "样",
    "檔": "档",
    "檢": "检",
    "權": "权",
    "歷": "历",
    "歸": "归",
    "決": "决",
    "測": "测",
    "滾": "滚",
    "為": "为",
    "煉": "炼",
    "燒": "烧",
    "爭": "争",
    "狀": "状",
    "現": "现",
    "環": "环",
    "異": "异",
    "發": "发",
    "確": "确",
    "競": "竞",
    "節": "节",
    "範": "范",
    "築": "筑",
    "簡": "简",
    "約": "约",
    "級": "级",
    "終": "终",
    "組": "组",
    "結": "结",
    "統": "统",
    "維": "维",
    "網": "网",
    "線": "线",
    "編": "编",
    "練": "练",
    "縮": "缩",
    "織": "织",
    "續": "续",
    "習": "习",
    "聯": "联",
    "與": "与",
    "衝": "冲",
    "補": "补",
    "裡": "里",
    "製": "制",
    "複": "复",
    "規": "规",
    "視": "视",
    "計": "计",
    "訊": "讯",
    "記": "记",
    "設": "设",
    "評": "评",
    "詞": "词",
    "試": "试",
    "認": "认",
    "語": "语",
    "誤": "误",
    "證": "证",
    "譜": "谱",
    "護": "护",
    "讀": "读",
    "責": "责",
    "資": "资",
    "載": "载",
    "輯": "辑",
    "轉": "转",
    "辦": "办",
    "這": "这",
    "連": "连",
    "進": "进",
    "運": "运",
    "選": "选",
    "遺": "遗",
    "邊": "边",
    "錄": "录",
    "錨": "锚",
    "錯": "错",
    "鎖": "锁",
    "閉": "闭",
    "開": "开",
    "間": "间",
    "關": "关",
    "隊": "队",
    "離": "离",
    "靜": "静",
    "鞏": "巩",
    "頁": "页",
    "項": "项",
    "預": "预",
    "題": "题",
    "類": "类",
    "驗": "验",
    "體": "体",
    "點": "点",
}
_TERM_CJK_EDGE_STOPWORDS = tuple(
    sorted(
        (
            "为什么",
            "怎么样",
            "告诉我",
            "请帮我",
            "帮我",
            "请问",
            "我们",
            "你们",
            "他们",
            "她们",
            "它们",
            "这个",
            "那个",
            "这些",
            "那些",
            "哪些",
            "哪个",
            "什么",
            "如何",
            "怎么",
            "怎样",
            "是否",
            "关于",
            "对于",
            "以及",
            "或者",
            "但是",
            "因为",
            "所以",
            "如果",
            "那么",
            "可以",
            "应该",
            "需要",
            "想要",
            "希望",
            "一下",
            "一些",
            "一个",
            "的",
            "了",
            "吗",
            "呢",
            "吧",
            "啊",
            "呀",
            "哦",
            "嘛",
            "啦",
            "呐",
        ),
        key=lambda item: (-len(item), item),
    )
)

_TERM_CJK_SENTENCE_MARKERS = (
    "为什么",
    "怎么样",
    "告诉我",
    "请帮我",
    "帮我",
    "请问",
    "我们",
    "你们",
    "他们",
    "她们",
    "它们",
    "这个",
    "那个",
    "这些",
    "那些",
    "哪些",
    "哪个",
    "什么",
    "如何",
    "怎么",
    "怎样",
    "是否",
    "关于",
    "对于",
    "以及",
    "或者",
    "但是",
    "因为",
    "所以",
    "如果",
    "那么",
    "可以",
    "应该",
    "希望",
    "一下",
    "一些",
    "一个",
    "的",
    "了",
    "吗",
    "呢",
    "吧",
    "啊",
    "呀",
    "哦",
    "嘛",
    "啦",
    "呐",
    "是",
    "很",
    "我",
    "你",
    "他",
    "她",
    "它",
    "请",
    "帮",
    "这",
    "那",
)

_TERM_ASCII_STOPWORDS = frozenset(
    (
        "a",
        "about",
        "am",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "for",
        "from",
        "help",
        "how",
        "i",
        "if",
        "in",
        "is",
        "it",
        "its",
        "me",
        "my",
        "no",
        "not",
        "of",
        "on",
        "or",
        "our",
        "please",
        "she",
        "should",
        "so",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "these",
        "they",
        "this",
        "those",
        "to",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
        "would",
        "yes",
        "you",
        "your",
    )
)


def _is_cjk(ch: str) -> bool:
    return ch.isalnum() and unicodedata.east_asian_width(ch) in ("W", "F")


def segment_text(text: str) -> str:
    """Prepare FTS input: separate wide/CJK characters so unicode61 yields per-char tokens."""

    pieces: list[str] = []
    for ch in text:
        if _is_cjk(ch):
            pieces.append(" ")
            pieces.append(ch)
            pieces.append(" ")
        else:
            pieces.append(ch)
    return "".join(pieces)


def _segment_tokens(segment: str) -> list[str]:
    tokens: list[str] = []
    word: list[str] = []

    def flush() -> None:
        if word:
            tokens.append("".join(word))
            word.clear()

    for ch in segment:
        if _is_cjk(ch):
            flush()
            tokens.append(ch)
        elif ch.isalnum():
            word.append(ch)
        else:
            flush()
    flush()
    return tokens


def extract_query_phrases(query: str) -> list[str]:
    phrases: list[str] = []
    for segment in query.split():
        tokens = _segment_tokens(segment)
        if tokens:
            phrases.append(" ".join(tokens))
    return phrases


def build_match_expr(query: str) -> str:
    phrases = extract_query_phrases(query)
    if not phrases:
        return ""
    return " AND ".join(f'"{phrase}"' for phrase in phrases)


def extract_terms(query: str) -> tuple[str, ...]:
    """Query-side keyword forms (whitespace segments) used only for full-tier P-link B ends."""

    seen: set[str] = set()
    ordered: list[str] = []
    for segment in query.split():
        term = segment.strip()
        if term and any(ch.isalnum() for ch in term) and term not in seen:
            seen.add(term)
            ordered.append(term)
    return tuple(ordered)


def normalize_term_title(
    raw: Any,
    *,
    trim: bool = True,
    nfkc: bool = True,
    collapse_whitespace: bool = True,
    strip_trailing_punctuation: bool = True,
    case_fold_latin: bool = True,
    traditional_simplified: bool = False,
) -> str:
    """Normalize a word/concept title with the external dedupe/term switches (5767).

    Order matches ``m2_memory_policy.write.text.normalize_title`` exactly when
    ``traditional_simplified`` is false: NFKC -> trim -> whitespace collapse ->
    trailing punctuation -> ASCII-only case fold.  The optional fixed-table
    traditional->simplified mapping runs right after NFKC.  No stemming,
    synonym, or semantic rewriting is performed.
    """

    text = "" if raw is None else str(raw)
    if nfkc:
        text = unicodedata.normalize("NFKC", text)
    if traditional_simplified:
        text = "".join(TRADITIONAL_SIMPLIFIED_MAP.get(ch, ch) for ch in text)
    if trim:
        text = text.strip()
    if collapse_whitespace:
        text = " ".join(text.split())
    if strip_trailing_punctuation:
        text = text.rstrip(_TERM_TRAILING_PUNCTUATION)
    if case_fold_latin:
        text = text.translate(_TERM_ASCII_FOLD)
    return text


def _strip_cjk_edge_stopwords(text: str) -> str:
    changed = True
    while changed:
        changed = False
        for word in _TERM_CJK_EDGE_STOPWORDS:
            if len(text) - len(word) < 2:
                continue
            if text.startswith(word):
                text = text[len(word):]
                changed = True
                break
            if text.endswith(word):
                text = text[: -len(word)]
                changed = True
                break
    return text


def _cjk_term_candidate(run: str) -> str | None:
    candidate = _strip_cjk_edge_stopwords(run)
    if not candidate or len(candidate) > _MAX_CJK_TERM_CHARS:
        return None
    if any(marker in candidate for marker in _TERM_CJK_SENTENCE_MARKERS):
        return None
    if not any(ch.isalnum() for ch in candidate):
        return None
    return candidate


def _ascii_term_candidate(run: str) -> str | None:
    candidate = run.rstrip(".")
    if not candidate or len(candidate) > _MAX_ASCII_TERM_CHARS:
        return None
    if not any(ch.isalpha() for ch in candidate):
        return None
    if candidate.lower() in _TERM_ASCII_STOPWORDS:
        return None
    return candidate


def extract_query_terms(query: str, *, max_terms: int = 8) -> list[dict[str, Any]]:
    """Extract weighted word candidates from a query sentence (T10 write-back).

    Pure stdlib, no third-party tokenizer/dictionary and no stemming.  The query
    is split on whitespace/sentence punctuation; ASCII word runs and CJK runs are
    then isolated.  Stopword-only fragments are dropped, and a CJK run that still
    looks like a sentence (sentence markers, > 8 CJK characters) is never emitted
    as a node title.  Weight is the number of occurrences in the query; ties keep
    first-occurrence order.  The result is sorted by weight and truncated to
    ``max_terms``.
    """

    if not isinstance(query, str):
        raise ValueError("query must be a string")
    if isinstance(max_terms, bool) or not isinstance(max_terms, int) or max_terms < 1:
        raise ValueError("max_terms must be an integer >= 1")
    counts: dict[str, dict[str, Any]] = {}
    position = 0
    for clause in _TERM_CLAUSE_SPLIT_RE.split(query):
        if not clause:
            continue
        for match in _TERM_RUN_RE.finditer(clause):
            run = match.group(0)
            if run[0].isascii():
                candidate = _ascii_term_candidate(run)
            else:
                candidate = _cjk_term_candidate(run)
            if candidate is None:
                continue
            entry = counts.get(candidate)
            if entry is None:
                counts[candidate] = {"term": candidate, "weight": 1, "position": position}
                position += 1
            else:
                entry["weight"] += 1
    ordered = sorted(counts.values(), key=lambda item: (-int(item["weight"]), int(item["position"])))
    return [dict(item) for item in ordered[:max_terms]]


def column_match_expr(column: str, query: str) -> str:
    expr = build_match_expr(query)
    if not expr:
        return ""
    return f"{column} : ({expr})"


def fts_column(field: str) -> str:
    return _FTS_COLUMNS[field]


def render_preview(text: str, head: int, tail: int) -> str:
    """RR-TIER-05 frozen truncation over Unicode code points."""

    if isinstance(head, bool) or not isinstance(head, int) or head < 0:
        raise ValueError("head must be an integer >= 0")
    if isinstance(tail, bool) or not isinstance(tail, int) or tail < 0:
        raise ValueError("tail must be an integer >= 0")
    length = len(text)
    if length <= head + tail:
        return text
    if head == 0:
        if tail == 0:
            return ""
        return text[length - tail :]
    if tail == 0:
        return text[:head]
    return text[:head] + _ELLIPSIS + text[length - tail :]


def mode_for_channels(channels: list[str] | tuple[str, ...]) -> tuple[str, str]:
    present = [channel for channel in _MODE_CHANNEL_ORDER if channel in channels]
    if not present:
        present = ["keyword"]
    mode = "+".join(present)
    label = _MODE_LABELS.get(mode)
    if label is None:
        label = "多路检索（" + mode + "）"
    return mode, label


def source_field_priority() -> tuple[str, ...]:
    return _SOURCE_PRIORITY


def build_simple_tier(
    *,
    text: str,
    source_field: str,
    channels: list[str] | tuple[str, ...],
    head: int,
    tail: int,
) -> dict[str, Any]:
    mode, label = mode_for_channels(channels)
    preview = render_preview(text, head, tail)
    return {
        "retrieval_mode": mode,
        "retrieval_mode_label": label,
        "source_field": source_field,
        "preview": preview,
        "rendered": f"{label}：{preview}",
    }


def validate_pointer(pointer: Any) -> dict[str, Any]:
    """Validate an OriginalPointer and return a normalized copy (extra keys preserved)."""

    if not isinstance(pointer, Mapping):
        raise RetrievalError("reference_pointer_invalid", "reference pointer must be an object")
    for key in ("host", "session", "turn"):
        value = pointer.get(key)
        if not isinstance(value, str) or not value.strip():
            raise RetrievalError(
                "reference_pointer_invalid", f"pointer.{key} must be a non-empty string"
            )
    offset = pointer.get("offset")
    if not isinstance(offset, Mapping):
        raise RetrievalError("reference_pointer_invalid", "pointer.offset must be an object")
    start, end = offset.get("start"), offset.get("end")
    if isinstance(start, bool) or not isinstance(start, int) or start < 0:
        raise RetrievalError("reference_pointer_invalid", "pointer.offset.start must be an integer >= 0")
    if isinstance(end, bool) or not isinstance(end, int) or end <= start:
        raise RetrievalError(
            "reference_pointer_invalid", "pointer.offset.end must be an integer > start"
        )
    digest = pointer.get("sha256")
    if not isinstance(digest, str) or not _SHA256_RE.match(digest):
        raise RetrievalError(
            "reference_pointer_invalid", "pointer.sha256 must be 64 lowercase hex characters"
        )
    normalized = dict(pointer)
    normalized["offset"] = {"start": start, "end": end}
    return normalized


def canonical_pointer(pointer: Mapping[str, Any]) -> dict[str, Any]:
    validated = validate_pointer(pointer)
    return {
        "host": validated["host"],
        "session": validated["session"],
        "turn": validated["turn"],
        "offset": {
            "start": validated["offset"]["start"],
            "end": validated["offset"]["end"],
        },
        "sha256": validated["sha256"],
    }


def build_original_index_ref(pointer: Mapping[str, Any]) -> str:
    """Deterministic node-level reference index id: orig:v1:<32 lowercase hex>."""

    digest = sha256_hex(canonical_json(canonical_pointer(pointer)))
    match = _HEX32_PREFIX_RE.match(digest)
    if match is None:
        raise RetrievalError("reference_pointer_invalid", "could not derive reference index id")
    return "orig:v1:" + match.group(0)


def plan_reference_slice(
    host_text: str,
    *,
    start: int,
    max_chars: int,
    prefer_natural_boundary: bool,
) -> dict[str, Any]:
    """Slice one hit span in code points before creating the pointer (RR-REF-04)."""

    if not isinstance(host_text, str):
        raise ValueError("host_text must be a string")
    if isinstance(start, bool) or not isinstance(start, int) or start < 0:
        raise ValueError("start must be an integer >= 0")
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < 1:
        raise ValueError("max_chars must be an integer >= 1")
    remaining = host_text[start:]
    if len(remaining) <= max_chars:
        chosen = remaining
    else:
        window = remaining[:max_chars]
        chosen = window
        if prefer_natural_boundary:
            boundary = window.rfind("\n")
            if boundary > 0:
                chosen = window[: boundary + 1]
    return {
        "text": chosen,
        "offset": {"start": start, "end": start + len(chosen)},
        "sha256": sha256_hex(chosen),
    }
