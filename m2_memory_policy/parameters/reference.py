"""Render the human-readable parameter reference from the single source."""

from __future__ import annotations

import json
from typing import Any

from .registry import load_registry


def _cell(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def render_parameter_reference() -> str:
    """Deterministic Markdown reference derived from ``registry.json``."""

    registry = load_registry()
    document = registry.document
    dedupe = document["lineage"]["dedupe"]
    inactive = ", ".join(f"`{key}`" for key in dedupe["inactive_keys"]) or "无"
    lines = [
        "# M2 参数参考（自动生成，请勿手改）",
        "",
        "> 由 `scripts/generate_parameter_reference.py` 从 `m2_memory_policy/parameters/registry.json` 生成；"
        "修改参数请改唯一注册表后重跑生成器（`python -m scripts.generate_parameter_reference`）。",
        "",
        f"- 注册表：`{document['registry_id']}` v{document['registry_version']}（owner: `{document['owner']}`）",
        f"- 键总数：{len(document['keys'])}；V1 生效：{dedupe['active_keys']}；V1 不启用：{len(dedupe['inactive_keys'])}（{inactive}）",
        f"- 来源去重：5 份冻结契约附录原始行 {dedupe['raw_rows']}，按 key 折叠镜像行 {dedupe['duplicate_rows_collapsed']}，唯一键 {dedupe['unique_keys']}。",
        "- 重载语义：`hot` 可经 `ParameterStore.reload()` 生效；`restart` 在下次启动生效（reload 时保留启动值并告警 `PARAM_RESTART_REQUIRED`）。",
        "",
        "## 参数表",
        "",
        "| 键 | 组 | 类型 | 默认值 | 约束 | 重载 | V1 启用 | 状态 | 可校准 | 来源 | 说明 |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for spec in document["keys"]:
        lines.append(
            "| "
            + " | ".join(
                [
                    f"`{spec['key']}`",
                    _cell(spec["group"]),
                    _cell(spec["type"]),
                    _cell(json.dumps(spec["default"], ensure_ascii=False, separators=(",", ":"))),
                    _cell(spec.get("contract_constraints", "")),
                    _cell(spec["reloadable"]),
                    "是" if spec["v1_active"] else "否",
                    _cell(spec["status"]),
                    "是" if spec.get("calibratable") else "否",
                    _cell(spec["origin"]),
                    _cell(spec["description"]),
                ]
            )
            + " |"
        )
    lines += ["", "## 跨键约束", ""]
    for rule in document.get("cross_key_constraints", []):
        lines.append(f"- `{rule['id']}`：`{rule['left']} {rule['op']} {rule['right']}`（{rule.get('basis', '')}）")
    lines += ["", "## 运行期约束（非参数开关）", ""]
    for rule in document.get("runtime_only_constraints", []):
        lines.append(f"- `{rule['id']}`：`{rule['expression']}`（执行方：{rule.get('enforced_by', '')}）")
    lines.append("")
    return "\n".join(lines)
