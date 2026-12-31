"""Generate m4_channels_hosts/mcp/stable_core.py from the frozen CT-3 prompt block.

CT-3 (``spec/ct03_prompt_block.json``) owns the static stable-core sections plus
the dynamic note-taking rule template/enum wording. The M2 registry owns the
note_taking.* defaults. This generator embeds both into the MCP component and
records source/default-render hashes so tests can prove same-source rendering.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
CT03_PATH = ROOT / "spec" / "ct03_prompt_block.json"
REGISTRY_PATH = ROOT / "m2_memory_policy" / "parameters" / "registry.json"
NOTE_RULES_PATH = ROOT / "m4_channels_hosts" / "mcp" / "note_rules.py"
TARGET_PATH = ROOT / "m4_channels_hosts" / "mcp" / "stable_core.py"


def _load_note_rules() -> Any:
    spec = importlib.util.spec_from_file_location("_knowu_note_rules_gen", NOTE_RULES_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load mcp/note_rules.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _static_sections(document: dict[str, Any]) -> list[tuple[str, str]]:
    stable = document["stable_core"]
    order = list(stable["render"]["order"])
    dynamic_ids = {item["id"] for item in stable.get("dynamic_sections", [])}
    sections = {item["id"]: item["text"] for item in stable["sections"]}
    missing = [section_id for section_id in order if section_id not in sections and section_id not in dynamic_ids]
    if missing:
        raise ValueError(f"CT-3 stable core is missing sections: {missing}")
    extra = sorted(set(sections) - set(order))
    if extra:
        raise ValueError(f"CT-3 stable core has sections outside render.order: {extra}")
    unknown_dynamic = sorted(dynamic_ids - set(order))
    if unknown_dynamic:
        raise ValueError(f"CT-3 dynamic sections outside render.order: {unknown_dynamic}")
    return [(section_id, sections[section_id]) for section_id in order if section_id in sections]


def _defaults() -> dict[str, Any]:
    registry = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    specs = {spec["key"]: spec for spec in registry["keys"]}
    keys = (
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
    missing = [key for key in keys if key not in specs]
    if missing:
        raise ValueError(f"registry missing note_taking defaults: {missing}")
    return {key: specs[key]["default"] for key in keys}


def render_from_ct03(document: dict[str, Any], params: Any = None) -> str:
    sections = _static_sections(document)
    note_rules = _load_note_rules()
    order = list(document["stable_core"]["render"]["order"])
    return note_rules.render_stable_core(
        order,
        dict(sections),
        document["note_taking_rules"],
        _defaults(),
        params,
    )


def build_module_source() -> str:
    # Hash LF-normalized source bytes so SOURCE_CT03_SHA256 is identical on
    # Windows checkouts (core.autocrlf=true => CRLF) and Linux/macOS (LF).
    raw = CT03_PATH.read_bytes().replace(b"\r\n", b"\n")
    document = json.loads(raw.decode("utf-8"))
    stable = document["stable_core"]
    sections = _static_sections(document)
    defaults = _defaults()
    note_rules = _load_note_rules()
    order = list(stable["render"]["order"])
    note_doc = document["note_taking_rules"]
    rendered = note_rules.render_stable_core(order, dict(sections), note_doc, defaults, None)
    source_sha = hashlib.sha256(raw).hexdigest()
    render_sha = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
    expected = document["block_render"]
    if render_sha != expected["stable_core_sha256"] or render_sha != expected["instructions_sha256"]:
        raise ValueError(f"CT-3 default render hash mismatch: {render_sha}")
    if len(list(rendered)) != expected["chars"]:
        raise ValueError("CT-3 default render char count mismatch")
    block = (
        document["markers"]["begin"]
        + "\n"
        + document["markers"]["version_line_template"].replace("{version}", document["markers"]["version"])
        + "\n"
        + rendered
        + document["markers"]["end"]
        + "\n"
    )
    if hashlib.sha256(block.encode("utf-8")).hexdigest() != expected["block_sha256"]:
        raise ValueError("CT-3 default block hash mismatch")
    lines: list[str] = [
        '"""AUTO-GENERATED from spec/ct03_prompt_block.json — DO NOT EDIT.',
        "",
        "Dynamic note-taking rules are rendered at injection boundaries from the",
        "M2 parameter source; static sections and the rule template live in CT-3.",
        '"""',
        "",
        "from __future__ import annotations",
        "",
        "from . import note_rules as _note_rules",
        "",
        f"STABLE_CORE_ID = {stable['id']!r}",
        f"STABLE_CORE_VERSION = {stable['version']!r}",
        f"SOURCE_CT03_SHA256 = {source_sha!r}",
        f"STABLE_CORE_RENDER_SHA256 = {render_sha!r}",
        "STABLE_CORE_SECTION_ORDER = (" + ", ".join(repr(section_id) for section_id, _ in sections) + ")",
        "STABLE_CORE_RENDER_ORDER = (" + ", ".join(repr(section_id) for section_id in order) + ")",
        "STABLE_CORE_SECTIONS = (",
    ]
    for section_id, text in sections:
        lines.append(f"    ({section_id!r}, {text!r}),")
    lines.append(")")
    lines.append(f"NOTE_TAKING_RULES = {note_doc!r}")
    lines.append(f"NOTE_TAKING_DEFAULTS = {defaults!r}")
    lines.extend(
        [
            "",
            "",
            "def section_text(section_id: str) -> str:",
            "    for current_id, text in STABLE_CORE_SECTIONS:",
            "        if current_id == section_id:",
            "            return text",
            '    raise KeyError(f"unknown stable core section: {section_id}")',
            "",
            "",
            "def render_note_taking_rules(params=None, on_warning=None):",
            "    return _note_rules.render_note_taking_rules(",
            "        NOTE_TAKING_RULES, NOTE_TAKING_DEFAULTS, params, on_warning",
            "    )",
            "",
            "",
            "def render_stable_core(params=None, on_warning=None) -> str:",
            "    return _note_rules.render_stable_core(",
            "        STABLE_CORE_RENDER_ORDER,",
            "        dict(STABLE_CORE_SECTIONS),",
            "        NOTE_TAKING_RULES,",
            "        NOTE_TAKING_DEFAULTS,",
            "        params,",
            "        on_warning,",
            "    )",
            "",
        ]
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail when the generated module is stale")
    args = parser.parse_args(argv)
    try:
        source = build_module_source()
    except ValueError as exc:
        print(f"STALE: {exc}")
        return 1
    if args.check:
        if not TARGET_PATH.is_file():
            print(f"STALE: missing {TARGET_PATH.relative_to(ROOT).as_posix()}")
            return 1
        if TARGET_PATH.read_text(encoding="utf-8") != source:
            print("STALE: m4_channels_hosts/mcp/stable_core.py does not match CT-3")
            return 1
        print("FRESH: stable_core.py matches CT-3")
        return 0
    TARGET_PATH.parent.mkdir(parents=True, exist_ok=True)
    TARGET_PATH.write_text(source, encoding="utf-8", newline="\n")
    print(f"wrote {TARGET_PATH.relative_to(ROOT).as_posix()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
