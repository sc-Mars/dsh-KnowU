"""Title normalization shared by injection dedupe (INJ-04 / WP-06)."""

from __future__ import annotations

import re
import unicodedata

from .policy import TitleNormalizeFlags

_TRAILING_PUNCTUATION = "。．.!！?？;；,，、:：…"
_WHITESPACE = re.compile(r"\s+")
_ASCII_LOWER_TABLE = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def normalize_title(raw: str, flags: TitleNormalizeFlags) -> str:
    text = "" if raw is None else str(raw)
    if flags.nfkc:
        text = unicodedata.normalize("NFKC", text)
    if flags.trim:
        text = text.strip()
    if flags.collapse_whitespace:
        text = _WHITESPACE.sub(" ", text).strip()
    if flags.strip_trailing_punctuation:
        text = text.rstrip(_TRAILING_PUNCTUATION)
    if flags.case_fold_latin:
        text = text.translate(_ASCII_LOWER_TABLE)
    return text
