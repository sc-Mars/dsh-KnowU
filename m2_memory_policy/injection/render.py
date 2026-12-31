"""Deterministic rendering of the title-only injection block and no-hit helpers."""

from __future__ import annotations

from .types import InjectionBlock, InjectionEntry, InjectionResult


def render_entry(entry: InjectionEntry) -> str:
    return f"{entry.id}｜{entry.title}｜{entry.source_category}"


def render_block(block: InjectionBlock) -> str:
    lines = [render_entry(entry) for entry in block.entries]
    lines.append(f"{block.drill_hint}｜rcpt: {block.rcpt}")
    return "\n".join(lines)


def render_injection_text(result: InjectionResult, *, session_end: bool = False) -> str:
    """Render the context payload; auto no-hit and visible-off turns emit zero bytes."""

    if not result.enabled:
        if session_end and result.session_summary:
            return result.session_summary
        return ""
    parts: list[str] = []
    if result.identity_line:
        parts.append(result.identity_line)
    if result.block is not None:
        parts.append(render_block(result.block))
    return "\n".join(parts)


def format_session_summary(injected_count: int, source_skipped: int, dedupe_skipped: int) -> str:
    return (
        f"记忆注入统计：注入标题 {injected_count} 条"
        f"｜来源门控跳过 {source_skipped} 条"
        f"｜去重跳过 {dedupe_skipped} 条"
    )
