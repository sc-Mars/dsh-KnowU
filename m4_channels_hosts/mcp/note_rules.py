"""Pure renderer for the dynamic "active note-taking" rules segment (KU-PRD-C-6000).

The template and enum wording live in CT-03 (spec/ct03_prompt_block.json) and are
generated into ``stable_core.py``. This module only composes the segment from a
parameter source (the M2 ParameterStore) so the MCP instructions, the host
managed block and the runtime gate all share one deterministic rule text.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Mapping

LOGGER = logging.getLogger("knowu.mcp.note_rules")

NOTE_KEYS = (
    "note_taking.enabled",
    "note_taking.proactivity",
    "note_taking.trigger_mode",
    "note_taking.scope",
    "note_taking.min_confidence",
    "note_taking.require_source",
    "note_taking.max_writes_per_turn",
    "note_taking.max_writes_per_session",
    "note_taking.default_retention",
    "note_taking.sensitive_capture",
    "note_taking.rule_version",
    "note_taking.prompt_template_version",
)

_DYNAMIC_SECTION_ID = "proactive-notes"
DEFAULT_STABLE_CORE_MAX_CHARS = 1600


def _read_max_chars(params: Any, on_warning: Callable[[dict[str, Any]], None] | None) -> int:
    if params is None:
        return DEFAULT_STABLE_CORE_MAX_CHARS
    try:
        if isinstance(params, Mapping):
            value = params.get("prompt.stable_core.max_chars", DEFAULT_STABLE_CORE_MAX_CHARS)
        else:
            getter = getattr(params, "get", None)
            value = getter("prompt.stable_core.max_chars") if callable(getter) else DEFAULT_STABLE_CORE_MAX_CHARS
    except Exception:  # noqa: BLE001 - missing limit falls back to the registered default
        value = DEFAULT_STABLE_CORE_MAX_CHARS
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        _warn(
            on_warning,
            {
                "code": "stable_core_max_chars_invalid",
                "key": "prompt.stable_core.max_chars",
                "message": "prompt.stable_core.max_chars must be a positive integer; using default 1600",
            },
        )
        return DEFAULT_STABLE_CORE_MAX_CHARS
    return value


def _format_number(value: float) -> str:
    text = f"{float(value):.6f}".rstrip("0").rstrip(".")
    return text or "0"


def _read_value(params: Any, key: str, defaults: Mapping[str, Any]) -> Any:
    if params is None:
        if key not in defaults:
            raise KeyError(key)
        return defaults[key]
    if isinstance(params, Mapping):
        if key in params:
            return params[key]
        raise KeyError(key)
    getter = getattr(params, "get", None)
    if not callable(getter):
        raise TypeError("parameter source must provide get(key)")
    value = getter(key)
    if value is None:
        raise ValueError(f"parameter source returned no value for {key}")
    return value


def _normalize(raw: Mapping[str, Any], value_text: Mapping[str, Mapping[str, str]]) -> dict[str, Any]:
    enabled = raw["note_taking.enabled"]
    if not isinstance(enabled, bool):
        raise ValueError("note_taking.enabled must be a boolean")
    proactivity = raw["note_taking.proactivity"]
    if proactivity not in value_text.get("proactivity", {}):
        raise ValueError("note_taking.proactivity is not a registered enum value")
    trigger_mode = raw["note_taking.trigger_mode"]
    if trigger_mode not in value_text.get("trigger_mode", {}):
        raise ValueError("note_taking.trigger_mode is not a registered enum value")
    scope = raw["note_taking.scope"]
    scope_labels = value_text.get("scope", {})
    if (
        not isinstance(scope, list)
        or not scope
        or not all(isinstance(item, str) and item in scope_labels for item in scope)
    ):
        raise ValueError("note_taking.scope must be a non-empty list of known scope keys")
    min_confidence = raw["note_taking.min_confidence"]
    if (
        isinstance(min_confidence, bool)
        or not isinstance(min_confidence, (int, float))
        or not 0.0 <= float(min_confidence) <= 1.0
    ):
        raise ValueError("note_taking.min_confidence must be within 0..1")
    require_source = raw["note_taking.require_source"]
    if not isinstance(require_source, bool):
        raise ValueError("note_taking.require_source must be a boolean")
    per_turn = raw["note_taking.max_writes_per_turn"]
    per_session = raw["note_taking.max_writes_per_session"]
    for key, value in (
        ("note_taking.max_writes_per_turn", per_turn),
        ("note_taking.max_writes_per_session", per_session),
    ):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{key} must be a positive integer")
    retention = raw["note_taking.default_retention"]
    if retention not in value_text.get("default_retention", {}):
        raise ValueError("note_taking.default_retention is not a registered enum value")
    sensitive = raw["note_taking.sensitive_capture"]
    if sensitive not in value_text.get("sensitive_capture", {}):
        raise ValueError("note_taking.sensitive_capture is not a registered enum value")
    rule_version = raw["note_taking.rule_version"]
    if isinstance(rule_version, bool) or not isinstance(rule_version, int) or rule_version < 1:
        raise ValueError("note_taking.rule_version must be a positive integer")
    template_version = raw["note_taking.prompt_template_version"]
    if not isinstance(template_version, str) or not template_version.strip():
        raise ValueError("note_taking.prompt_template_version must be a non-empty string")
    return {
        "enabled": enabled,
        "proactivity": proactivity,
        "trigger_mode": trigger_mode,
        "scope": list(scope),
        "min_confidence": float(min_confidence),
        "require_source": require_source,
        "max_writes_per_turn": per_turn,
        "max_writes_per_session": per_session,
        "default_retention": retention,
        "sensitive_capture": sensitive,
        "rule_version": rule_version,
        "prompt_template_version": template_version.strip(),
    }


def _warn(on_warning: Callable[[dict[str, Any]], None] | None, warning: dict[str, Any]) -> None:
    if on_warning is not None:
        try:
            on_warning(warning)
        except Exception:  # noqa: BLE001 - rendering must never fail because of a warning sink
            pass
    else:
        LOGGER.warning(
            "note-taking rules render fallback: code=%s key=%s detail=%s",
            warning.get("code"),
            warning.get("key"),
            warning.get("message"),
        )


def render_note_taking_rules(
    note_rules: Mapping[str, Any],
    defaults: Mapping[str, Any],
    params: Any = None,
    on_warning: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Render the dynamic note-taking segment; on any failure return safe fallback text."""

    value_text = note_rules["value_text"]
    template = note_rules["template"]
    fallback_text = note_rules["fallback_text"]
    warnings: list[dict[str, Any]] = []
    try:
        raw: dict[str, Any] = {}
        for key in NOTE_KEYS:
            raw[key] = _read_value(params, key, defaults)
        values = _normalize(raw, value_text)
        if not values["enabled"]:
            return {
                "text": "",
                "enabled": False,
                "fallback": False,
                "rule_version": values["rule_version"],
                "prompt_template_version": values["prompt_template_version"],
                "warnings": warnings,
            }
        labels = value_text["scope"]
        replacements = {
            "rule_version": str(values["rule_version"]),
            "prompt_template_version": values["prompt_template_version"],
            "trigger_clause": value_text["trigger_mode"][values["trigger_mode"]],
            "scope_clause": "、".join(labels[item] for item in values["scope"]),
            "proactivity": values["proactivity"],
            "proactivity_clause": value_text["proactivity"][values["proactivity"]],
            "min_confidence": _format_number(values["min_confidence"]),
            "trigger_mode": values["trigger_mode"],
            "require_source": "true" if values["require_source"] else "false",
            "require_source_clause": value_text["require_source"][
                "true" if values["require_source"] else "false"
            ],
            "max_writes_per_turn": str(values["max_writes_per_turn"]),
            "max_writes_per_session": str(values["max_writes_per_session"]),
            "default_retention": values["default_retention"],
            "retention_clause": value_text["default_retention"][values["default_retention"]],
            "sensitive_capture": values["sensitive_capture"],
            "sensitive_clause": value_text["sensitive_capture"][values["sensitive_capture"]],
        }
        text = template
        for token, value in replacements.items():
            text = text.replace("{" + token + "}", value)
        if "{" in text or "}" in text:
            raise ValueError("rule template contains unresolved placeholders")
        return {
            "text": text,
            "enabled": True,
            "fallback": False,
            "rule_version": values["rule_version"],
            "prompt_template_version": values["prompt_template_version"],
            "warnings": warnings,
        }
    except Exception as exc:  # noqa: BLE001 - safe fallback never blocks the host answer
        warning = {
            "code": "note_rules_render_fallback",
            "key": getattr(exc, "key", None) or "note_taking.*",
            "message": f"{type(exc).__name__}: {str(exc)[:180]}",
        }
        warnings.append(warning)
        _warn(on_warning, warning)
        return {
            "text": fallback_text,
            "enabled": True,
            "fallback": True,
            "rule_version": "fallback",
            "prompt_template_version": "safe-default-v1",
            "warnings": warnings,
        }


def render_stable_core(
    render_order: Any,
    static_sections: Mapping[str, str],
    note_rules: Mapping[str, Any],
    defaults: Mapping[str, Any],
    params: Any = None,
    on_warning: Callable[[dict[str, Any]], None] | None = None,
) -> str:
    """Compose the full stable core (static sections + dynamic note-taking segment)."""

    note = render_note_taking_rules(note_rules, defaults, params, on_warning)
    parts: list[str] = []
    for section_id in render_order:
        if section_id == _DYNAMIC_SECTION_ID:
            if note["text"]:
                parts.append(note["text"])
            continue
        text = static_sections.get(section_id)
        if not isinstance(text, str):
            # A missing static section is a contract error; keep the rest renderable.
            _warn(
                on_warning,
                {
                    "code": "stable_core_section_missing",
                    "key": section_id,
                    "message": f"static stable-core section missing: {section_id}",
                },
            )
            continue
        parts.append(text)
    text = "\n\n".join(parts) + "\n"
    max_chars = _read_max_chars(params, on_warning)
    if len(text) > max_chars:
        # A hard cap (Unicode code points): both the Python engine instructions
        # and the JS managed block perform the same deterministic truncation.
        _warn(
            on_warning,
            {
                "code": "stable_core_max_chars_exceeded",
                "key": "prompt.stable_core.max_chars",
                "max_chars": max_chars,
                "rendered_chars": len(text),
                "message": f"stable core rendered {len(text)} chars > max_chars={max_chars}; truncated to the configured limit",
            },
        )
        text = text[:max_chars]
    return text


__all__ = ["NOTE_KEYS", "render_note_taking_rules", "render_stable_core"]
