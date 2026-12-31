"""MCP tool catalog: frozen tool specs, additive schema resolution, tiers and conditions."""

from __future__ import annotations

import copy
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from m4_channels_hosts.runtime import ParameterReader

from .stable_core import render_stable_core, section_text

_SPEC_PATH = Path(__file__).with_name("tool_specs.json")
_PARAM_PREFIX = "$param:"
_TIER_READ_ONLY = "read-only"
_TIER_CONTROLLED = "controlled-write"
_TIER_DANGEROUS = "dangerous"
_TIERS = (_TIER_READ_ONLY, _TIER_CONTROLLED, _TIER_DANGEROUS)
_REGISTRATION_ALWAYS = "always"
_REGISTRATION_CONDITIONAL = "conditional"
_REGISTRATIONS = (_REGISTRATION_ALWAYS, _REGISTRATION_CONDITIONAL)
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class ToolMeta:
    name: str
    tier: str
    registration: str
    condition: str | None
    alias_of: str | None
    deprecated: bool
    input: Mapping[str, Any]
    output: Mapping[str, Any]
    description: str
    summary: str
    when_to_use: str
    when_not_to_use: str


def _resolve_params(node: Any, params: ParameterReader) -> Any:
    if isinstance(node, str) and node.startswith(_PARAM_PREFIX):
        return params.get_int(node[len(_PARAM_PREFIX) :])
    if isinstance(node, dict):
        return {key: _resolve_params(value, params) for key, value in node.items()}
    if isinstance(node, list):
        return [_resolve_params(item, params) for item in node]
    return copy.deepcopy(node)


def _compose_description(spec: Mapping[str, Any]) -> str:
    parts = [
        str(spec["summary"]),
        f"何时该用：{spec['when_to_use']}",
        f"何时不该用：{spec['when_not_to_use']}",
    ]
    for section_id in spec.get("stable_core_sections", []):
        parts.append(f"稳定核心·{section_id}：{section_text(str(section_id))}")
    boundary = spec.get("confirmation_boundary")
    if boundary:
        parts.append(f"确认边界：{boundary}")
    return "\n".join(parts)


class ToolCatalog:
    """Deterministic view of the registered MCP tool surface for a given parameter source."""

    def __init__(self, document: Mapping[str, Any], params: ParameterReader) -> None:
        self._params = params
        raw_tools = document.get("tools")
        if not isinstance(raw_tools, list) or not raw_tools:
            raise ValueError("tool catalog document must carry a non-empty tools list")
        metas: dict[str, ToolMeta] = {}
        for spec in raw_tools:
            name = str(spec["name"])
            if name in metas:
                raise ValueError(f"duplicate tool name in catalog: {name}")
            tier = str(spec["tier"])
            if tier not in _TIERS:
                raise ValueError(f"tool {name} has unknown tier {tier!r}")
            registration = str(spec["registration"])
            if registration not in _REGISTRATIONS:
                raise ValueError(f"tool {name} has unknown registration {registration!r}")
            condition = spec.get("condition")
            if registration == _REGISTRATION_CONDITIONAL and not condition:
                raise ValueError(f"conditional tool {name} must declare a condition parameter")
            for field in ("when_to_use", "when_not_to_use", "summary"):
                if not str(spec.get(field) or "").strip():
                    raise ValueError(f"tool {name} must declare {field}")
            metas[name] = ToolMeta(
                name=name,
                tier=tier,
                registration=registration,
                condition=str(condition) if condition else None,
                alias_of=str(spec["alias_of"]) if spec.get("alias_of") else None,
                deprecated=bool(spec.get("deprecated")),
                input=_resolve_params(spec["input"], params),
                output=_resolve_params(spec["output"], params),
                description=_compose_description(spec),
                summary=str(spec["summary"]),
                when_to_use=str(spec["when_to_use"]),
                when_not_to_use=str(spec["when_not_to_use"]),
            )
        self._metas = metas

    @classmethod
    def load(cls, params: ParameterReader, path: str | Path | None = None) -> "ToolCatalog":
        source = Path(path) if path is not None else _SPEC_PATH
        document = json.loads(source.read_text(encoding="utf-8"))
        return cls(document, params)

    @property
    def params(self) -> ParameterReader:
        return self._params

    def names(self) -> tuple[str, ...]:
        """All frozen tool names regardless of conditional registration."""

        return tuple(self._metas.keys())

    def get(self, name: str) -> ToolMeta | None:
        return self._metas.get(name)

    def condition_value(self, meta: ToolMeta) -> bool:
        if meta.registration == _REGISTRATION_ALWAYS:
            return True
        if meta.condition is None:
            return False
        return bool(self._params.get(meta.condition))

    def is_registered(self, meta: ToolMeta) -> bool:
        return self.condition_value(meta)

    def list_tools(self) -> list[dict[str, Any]]:
        """The exact `tools/list` payload (name/description/inputSchema/outputSchema)."""

        tools: list[dict[str, Any]] = []
        for meta in self._metas.values():
            if not self.is_registered(meta):
                continue
            tools.append(
                {
                    "name": meta.name,
                    "description": meta.description,
                    "inputSchema": copy.deepcopy(dict(meta.input)),
                    "outputSchema": copy.deepcopy(dict(meta.output)),
                }
            )
        return tools

    def instructions(self) -> str:
        """MCP server instructions rendered from the same CT-3 stable core as the host block."""

        reloader = getattr(self._params, "reload", None)
        if callable(reloader):
            try:
                # Injection boundary: pick up hot parameter overrides (including
                # direct edits of the external override file) on the next session
                # initialize without restarting the engine or rewriting host files.
                reloader()
            except Exception as exc:  # noqa: BLE001 - keep last validated values; never block initialize
                _LOGGER.warning(
                    "parameter reload failed at injection boundary; using last validated values: %s",
                    type(exc).__name__,
                )
        return render_stable_core(self._params)
