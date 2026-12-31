#!/usr/bin/env python3
"""README / 文档同步门禁（零第三方依赖，Python >= 3.11）。

思路参考 dsh-vibe-tools 的 scripts/ci/check-readme-sync.mjs，并按 dsh-KnowU
的单产品仓库形态适配：不是每次 push 都要求改 README，而是只在改动触及
用户可见面时，要求同一个改动区间同步公开文档。

1. 静态校验（push / PR / 本地都跑）：
   * README.md 的相对链接必须指向存在的文件；
   * README.md 的「文档」索引必须覆盖 docs/**/*.md、CHANGELOG.md、
     spec/README.md、plugin/user-guide.md。
2. 变更同步（改动区间内）：
   * 改了用户可见面（DSH 插件 / CLI / 安装与配置、工具面 / 参数 / 契约、
     引擎行为、包元数据 / 发布清单、未分类的新路径）时，同一改动区间必须
     同步至少一份公开文档：README.md、CHANGELOG.md、docs/**/*.md、
     plugin/user-guide.md、spec/README.md、THIRD_PARTY_NOTICES.md；
   * 只改 .github/、tests/、scripts/、fixtures/、锁文件 / 许可证或其他
     非公开 Markdown（如 AGENTS.md、模块 README）不触发；
   * 改名同时计入旧路径与新路径（git diff --no-renames），改名进豁免目录不能绕过；
   * 确无文档影响（纯重构/格式化等）时，只在**最终提交信息**里认得
     `Docs-Impact: none — 原因`（原因至少 4 个字，不接受占位符）：
     push 看本次推送的 head 提交；PR 看 PR 的 head 提交（不是 PR 说明）。
     旧提交里的声明不算；merge/squash 合并后的 push 看最终合并/压缩提交信息。

用法：
    python scripts/check_readme_sync.py                                  # 本地：工作区 vs HEAD
    python scripts/check_readme_sync.py --base origin/main --head HEAD   # 已提交区间（merge-base 起算）
    python scripts/check_readme_sync.py --static-only                    # 只跑静态校验

CI（.github/workflows/quality-gates.yml 的 readme-sync job）：
    push → --base github.event.before --head github.sha
    PR   → --base pull_request.base.sha --head pull_request.head.sha
不传有效 --base（首次推送、浅克隆）时跳过变更同步检查，静态校验仍会运行。
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence
from urllib.parse import unquote

DEFAULT_ROOT = Path(__file__).resolve().parents[1]

# 修改用户可见面时，同一个提交/PR 必须同步至少一份公开文档。
PUBLIC_DOC_FILES = (
    "README.md",
    "CHANGELOG.md",
    "plugin/user-guide.md",
    "spec/README.md",
    "THIRD_PARTY_NOTICES.md",
)
PUBLIC_DOC_INDEX_FILES = ("CHANGELOG.md", "spec/README.md", "plugin/user-guide.md")

# 按路径豁免：测试 / CI / 开发脚本 / 测试夹具 / 许可证与锁文件。
EXEMPT_PREFIXES = (
    ".github/",
    "tests/",
    "scripts/",
    "fixtures/",
    ".knowu-test-workspaces/",
    "licenses/",
)
EXEMPT_FILES = frozenset(
    {
        ".gitignore",
        ".gitattributes",
        "LICENSE",
        "NOTICE",
        "package-lock.json",
        "uv.lock",
    }
)


@dataclass(frozen=True)
class SurfaceGroup:
    name: str
    patterns: tuple[str, ...]
    hint: str


SURFACE_GROUPS: tuple[SurfaceGroup, ...] = (
    SurfaceGroup(
        "DSH 插件 / CLI / 安装与配置",
        (
            "index.mjs",
            "plugin/**",
            "bin/**",
            "cordis.patch.yml",
            "locale/**",
            "config/**",
            "package.json",
            "model_manifest.json",
        ),
        "核对 README「安装」「接入与自检」「首次启动与下载」「使用」「本地开发」及 "
        "docs/install.md、docs/agent-install.md、docs/configuration.md、docs/user-guide.md。",
    ),
    SurfaceGroup(
        "工具面 / 参数 / 契约",
        (
            "m4_channels_hosts/mcp/tool_specs.json",
            "m2_memory_policy/parameters/registry.json",
            "spec/**",
        ),
        "重跑 README「本地开发」里的生成器，并核对 README「使用」「文档」、docs/user-guide.md、"
        "docs/reference/parameters.md、spec/README.md。",
    ),
    SurfaceGroup(
        "引擎行为",
        (
            "common/**",
            "composition/**",
            "m1_memory_core/**",
            "m2_memory_policy/**",
            "m3_data_governance/**",
            "m4_channels_hosts/**",
            "m5_platform/**",
            "m6_experience/**",
        ),
        "核对 README「首次启动与下载」「使用」「联网例外与降级」「目录与组件」及 "
        "docs/user-guide.md、docs/install.md、docs/design.md；用户可见变化记入 CHANGELOG.md。",
    ),
    SurfaceGroup(
        "包元数据 / 发布清单",
        ("pyproject.toml", "components.json", "index.json"),
        "核对 README「环境要求」「本地开发」「目录与组件」「发布状态」及相关 docs。",
    ),
)

OTHER_GROUP = SurfaceGroup(
    "其他（未分类路径）",
    (),
    "请确认它是否改变用户可见行为：若是，请更新对应公开文档；否则在最终提交信息写 "
    "Docs-Impact: none — 原因 显式豁免。",
)

# 豁免必须整行、带分隔符和具体原因；至少 4 个非空白字符，并拒绝常见占位符。
MIN_OVERRIDE_REASON_CHARS = 4
OVERRIDE_RE = re.compile(
    r"^[ \t]*(?:[-*][ \t]+)?docs-impact[ \t]*:[ \t]*none[ \t]*(?:—|–|--|-)[ \t]*(\S(?:.*\S)?)[ \t]*$",
    re.IGNORECASE,
)
OVERRIDE_PLACEHOLDERS = frozenset(
    {
        "一句话原因",
        "具体原因",
        "原因",
        "reason",
        "todo",
        "tbd",
        "placeholder",
        "none",
        "xxx",
        "...",
    }
)
LINK_RE = re.compile(r"!?\[[^\]\n]*\]\(([^)\n]+)\)")
INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


@dataclass
class ClassifiedChanges:
    doc_files: list[str] = field(default_factory=list)
    surface_groups: list[tuple[str, str, list[str]]] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class OverrideHit:
    source: str
    line: str
    reason: str


def _match_pattern(path: str, pattern: str) -> bool:
    """只支持精确文件路径与 `dir/**` 目录前缀两种写法。"""
    if pattern.endswith("/**"):
        prefix = pattern[:-2]  # 保留结尾 "/"
        return path.startswith(prefix) or path == prefix.rstrip("/")
    return path == pattern


def is_public_doc(path: str) -> bool:
    """公开文档：固定清单 + docs/ 下仅 Markdown（图片等资源不算同步文档）。"""
    if path in PUBLIC_DOC_FILES:
        return True
    return path.startswith("docs/") and path.lower().endswith(".md")


def is_exempt(path: str) -> bool:
    if path in EXEMPT_FILES:
        return True
    return any(path.startswith(prefix) or path == prefix.rstrip("/") for prefix in EXEMPT_PREFIXES)


def classify_paths(paths: Iterable[str]) -> ClassifiedChanges:
    """把改动文件分为：公开文档（可满足同步要求）、需核对的用户可见面、豁免路径。"""
    doc_files: list[str] = []
    ignored: list[str] = []
    by_group: dict[str, list[str]] = {}
    for raw in paths:
        path = raw.replace("\\", "/")
        while path.startswith("./"):
            path = path[2:]
        if not path:
            continue
        if is_public_doc(path):
            doc_files.append(path)
            continue
        if path.startswith("docs/"):
            # docs/ 下非 Markdown 资源（图片等）不触发，也不计入同步文档。
            ignored.append(path)
            continue
        if is_exempt(path):
            ignored.append(path)
            continue
        if path.lower().endswith(".md"):
            # 非公开 Markdown（AGENTS.md、模块 README 等）不触发，也不计入同步。
            ignored.append(path)
            continue
        group = next(
            (g for g in SURFACE_GROUPS if any(_match_pattern(path, p) for p in g.patterns)),
            OTHER_GROUP,
        )
        by_group.setdefault(group.name, []).append(path)

    hints = {g.name: g.hint for g in SURFACE_GROUPS}
    hints[OTHER_GROUP.name] = OTHER_GROUP.hint
    order = [g.name for g in SURFACE_GROUPS] + [OTHER_GROUP.name]
    groups = [
        (name, hints[name], sorted(by_group[name]))
        for name in order
        if by_group.get(name)
    ]
    return ClassifiedChanges(sorted(set(doc_files)), groups, sorted(set(ignored)))


def _markdown_lines(text: str) -> list[tuple[int, str]]:
    """返回不在围栏代码块内的 (行号, 行文本)。"""
    result: list[tuple[int, str]] = []
    fence = ""
    for lineno, line in enumerate(text.splitlines(), start=1):
        match = FENCE_RE.match(line)
        if match:
            marker = match.group(1)[0]
            if not fence:
                fence = marker
            elif fence == marker:
                fence = ""
            continue
        if not fence:
            result.append((lineno, line))
    return result


def _extract_relative_links(root: Path, readme: str) -> list[tuple[int, str, Path, str | None]]:
    """解析 README 中的相对链接，返回 (行号, 原始目标, 绝对路径, 仓库内相对路径)。"""
    links: list[tuple[int, str, Path, str | None]] = []
    root_resolved = root.resolve()
    for lineno, line in _markdown_lines(readme):
        cleaned = INLINE_CODE_RE.sub("", line)
        for match in LINK_RE.finditer(cleaned):
            raw = match.group(1).strip()
            if raw.startswith("<") and raw.endswith(">"):
                target = raw[1:-1].strip()
            else:
                parts = raw.split()
                target = parts[0] if parts else ""
            target = target.split("#", 1)[0].split("?", 1)[0]
            if not target or SCHEME_RE.match(target):
                continue
            target = unquote(target)
            relative = target.lstrip("/")
            candidate = (root / relative).resolve()
            try:
                rel: str | None = candidate.relative_to(root_resolved).as_posix()
            except ValueError:
                rel = None
            links.append((lineno, target, candidate, rel))
    return links


def check_readme(root: Path) -> tuple[list[str], list[str]]:
    """静态校验 README 的相对链接与公开文档索引，返回 (passes, errors)。"""
    passes: list[str] = []
    errors: list[str] = []
    readme_path = root / "README.md"
    try:
        readme = readme_path.read_text(encoding="utf-8")
    except OSError:
        return [], ["读不到 README.md"]

    links = _extract_relative_links(root, readme)
    broken = [(lineno, target) for lineno, target, candidate, _rel in links if not candidate.exists()]
    resolved = {rel for _lineno, _target, _candidate, rel in links if rel is not None}
    if broken:
        for lineno, target in broken:
            errors.append(f"README.md 第 {lineno} 行的相对链接指向不存在的路径：{target}")
    else:
        passes.append(f"README.md 的相对链接全部有效（{len(links)} 个）")

    required: list[str] = []
    docs_dir = root / "docs"
    if docs_dir.is_dir():
        required.extend(
            path.relative_to(root).as_posix()
            for path in sorted(docs_dir.rglob("*.md"))
            if path.is_file()
        )
    for rel_name in PUBLIC_DOC_INDEX_FILES:
        if (root / rel_name).is_file():
            required.append(rel_name)

    missing = [rel_name for rel_name in required if rel_name not in resolved]
    if missing:
        for rel_name in missing:
            errors.append(
                f"README.md 的文档索引未链接 {rel_name}：请在 README「文档」小节加上相对链接"
                "（确实不公开则移出 docs/）"
            )
    else:
        passes.append(
            f"README.md 的文档索引已覆盖 {len(required)} 个公开文档"
            "（docs/**/*.md、CHANGELOG.md、spec/README.md、plugin/user-guide.md）"
        )
    return passes, errors


class GitError(RuntimeError):
    pass


def _git(root: Path, args: Sequence[str], *, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if check and proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise GitError(f"git {' '.join(args[:3])} 失败：{detail}")
    return proc


def _decode_paths(raw: bytes) -> list[str]:
    return [chunk for chunk in raw.decode("utf-8", "replace").split("\0") if chunk]


def _resolve_commit(root: Path, rev: str) -> str | None:
    proc = _git(root, ["rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"], check=False)
    if proc.returncode != 0:
        return None
    sha = proc.stdout.decode("utf-8", "replace").strip()
    return sha or None


def _collect_working_tree(root: Path) -> tuple[list[str], list[tuple[str, str]]]:
    # --no-renames：改名时同时列出旧路径与新路径，避免改名进豁免目录绕过门禁。
    tracked = _decode_paths(
        _git(root, ["diff", "--no-renames", "--name-only", "-z", "HEAD"]).stdout
    )
    untracked = _decode_paths(
        _git(root, ["ls-files", "--others", "--exclude-standard", "-z"]).stdout
    )
    return sorted(set(tracked) | set(untracked)), []


def _collect_head_message(root: Path, head_sha: str) -> list[tuple[str, str]]:
    """只取最终 head 提交的信息：旧提交里的 Docs-Impact 不能豁免整个区间。"""
    proc = _git(root, ["log", "-1", "--format=format:%h%x1f%B", head_sha], check=False)
    if proc.returncode != 0:
        return []
    text = proc.stdout.decode("utf-8", "replace")
    sha, sep, body = text.partition("\x1f")
    if not sep:
        return []
    return [(sha.strip(), body)]


def _collect_range(root: Path, base_sha: str, head_sha: str) -> tuple[list[str], list[tuple[str, str]], str]:
    merge_base = _git(root, ["merge-base", base_sha, head_sha], check=False)
    start = merge_base.stdout.decode("utf-8", "replace").strip() if merge_base.returncode == 0 else ""
    start = start or base_sha
    changed = _decode_paths(
        _git(root, ["diff", "--no-renames", "--name-only", "-z", start, head_sha]).stdout
    )
    return sorted(set(changed)), _collect_head_message(root, head_sha), start


def _override_reason(line: str) -> str | None:
    match = OVERRIDE_RE.match(line)
    if match is None:
        return None
    reason = match.group(1).strip()
    compact = "".join(reason.split())
    if len(compact) < MIN_OVERRIDE_REASON_CHARS:
        return None
    lowered = compact.lower()
    if lowered in OVERRIDE_PLACEHOLDERS:
        return None
    if compact.startswith("<") and compact.endswith(">"):
        return None
    if "一句话原因" in compact or "具体原因" in compact:
        return None
    return reason


def find_override(messages: Sequence[tuple[str, str]]) -> OverrideHit | None:
    for sha, body in messages:
        for line in body.splitlines():
            reason = _override_reason(line)
            if reason is not None:
                return OverrideHit(f"最终提交 {sha}", line.strip(), reason)
    return None


def evaluate_change_gate(
    changed: Sequence[str],
    messages: Sequence[tuple[str, str]],
    *,
    label: str,
) -> tuple[list[str], list[str], list[str]]:
    """改动区间的文档同步判断，返回 (passes, notes, errors)。"""
    passes: list[str] = []
    notes: list[str] = []
    errors: list[str] = []
    classified = classify_paths(changed)

    if not changed:
        notes.append(f"{label}：没有文件改动，跳过文档同步检查")
        return passes, notes, errors

    if not classified.surface_groups:
        if classified.doc_files:
            passes.append(
                f"{label}：本次改动仅涉及公开文档（{', '.join(classified.doc_files)}），无需额外同步"
            )
        else:
            notes.append(
                f"{label}：本次改动的文件都在豁免范围（测试 / CI / scripts / 锁文件 / 其他 Markdown），"
                "不要求同步公开文档"
            )
        return passes, notes, errors

    if classified.doc_files:
        passes.append(
            f"{label}：改动涉及用户可见面，且已同步公开文档（{', '.join(classified.doc_files)}）"
        )
        return passes, notes, errors

    override = find_override(messages)
    if override is not None:
        notes.append(
            f"{label}：未更新公开文档，但已显式声明无文档影响"
            f"（{override.source}：{override.line}）"
        )
        return passes, notes, errors

    lines = [f"{label}：本次改动触及用户可见面，但同一改动区间没有更新任何公开文档："]
    for name, _hint, paths in classified.surface_groups:
        shown = "、".join(paths[:8]) + (f" 等 {len(paths)} 个" if len(paths) > 8 else "")
        lines.append(f"  - {name}：{shown}")
    lines.append(
        "  请在同一提交/PR 中更新至少一份公开文档：README.md、CHANGELOG.md、docs/**/*.md、"
        "plugin/user-guide.md、spec/README.md、THIRD_PARTY_NOTICES.md"
    )
    lines.append("  建议核对：")
    for name, hint, _paths in classified.surface_groups:
        lines.append(f"    - {name}：{hint}")
    lines.append("  如确无文档影响（纯重构/格式化等），请在最终进入 main 的提交信息里加一行：")
    lines.append("    Docs-Impact: none — <至少 4 个字的具体原因>")
    lines.append(
        "  PR 说明或旧提交里的声明不算；合并/压缩合并时须把该行保留在最终合并/压缩提交信息里。"
    )
    errors.append("\n".join(lines))
    return passes, notes, errors


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=str(DEFAULT_ROOT), help="仓库根目录（默认脚本所在仓库）")
    parser.add_argument("--base", help="改动区间起点提交（如 origin/main、github.event.before）")
    parser.add_argument("--head", help="改动区间终点提交（默认 HEAD，需与 --base 一起使用）")
    parser.add_argument("--static-only", action="store_true", help="只跑 README 文档索引/链接静态校验")
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.head and not args.base:
        parser.error("--head 需要与 --base 一起使用")

    root = Path(args.root).resolve()
    passes, errors = check_readme(root)
    notes: list[str] = []

    if not args.static_only:
        if not (root / ".git").exists():
            notes.append("不是 git 工作区：跳过变更区间检查，只做静态校验")
        elif args.base:
            base = args.base.strip()
            head = (args.head or "HEAD").strip()
            if not base or re.fullmatch(r"0+", base):
                notes.append("未提供有效的 base 提交（首次推送 / 新分支），跳过变更区间检查")
            elif _resolve_commit(root, base) is None:
                notes.append(
                    f"base 提交 {base[:12]}… 不在本地历史（浅克隆或强推），跳过变更区间检查"
                )
            elif _resolve_commit(root, head) is None:
                errors.append(f"读不到 head 提交：{head}")
            else:
                try:
                    base_sha = _resolve_commit(root, base)
                    head_sha = _resolve_commit(root, head)
                    assert base_sha is not None and head_sha is not None
                    changed, messages, start = _collect_range(root, base_sha, head_sha)
                except GitError as exc:
                    errors.append(str(exc))
                else:
                    gate_label = f"改动区间 {base[:7]}…→{head[:7]}"
                    if start != base_sha:
                        gate_label += f"（merge-base {start[:7]}）"
                    gate_passes, gate_notes, gate_errors = evaluate_change_gate(
                        changed, messages, label=gate_label
                    )
                    passes += gate_passes
                    notes += gate_notes
                    errors += gate_errors
        else:
            try:
                changed, messages = _collect_working_tree(root)
            except GitError as exc:
                errors.append(str(exc))
            else:
                gate_passes, gate_notes, gate_errors = evaluate_change_gate(
                    changed, messages, label="工作区 vs HEAD"
                )
                passes += gate_passes
                notes += gate_notes
                errors += gate_errors

    for message in passes:
        print(f"  ok    {message}")
    for message in notes:
        print(f"  note  {message}")
    for message in errors:
        print(f"  FAIL  {message}")
    print(f"\n结果：通过 {len(passes)} 项，失败 {len(errors)} 项")
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
