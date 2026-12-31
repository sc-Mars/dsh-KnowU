"""Workspace-scene resolution from trusted caller context.

Scene identity is the canonical absolute workspace root. Resolution is
deterministic and fail-closed: missing/untrusted context, relative paths,
temporary/test paths and non-existent directories never fall back to a
default scene. Sub-directories are distinct scenes. Only reads may fan out
over the caller's scene set; writes require a unique current workspace.
"""

from __future__ import annotations

import os
import re
import tempfile
import unicodedata
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from m1_memory_core.storage import normalize_workspace_path

from .caller import CallerContext
from .errors import ToolError

READ_MODE = "read"
WRITE_MODE = "write"
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_PYTEST_SEGMENT_RE = re.compile(r"(^|/)(pytest-of-|pytest-|\.pytest_cache)")


def _normalize_posix_preserve_case(value: str) -> str:
    if not value.startswith("/"):
        raise ValueError("absolute path required")
    parts: list[str] = []
    for part in value.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    return "/" + "/".join(parts) if parts else "/"


def _normalize_for_filesystem(path: str) -> str:
    if os.name == "nt":
        return normalize_workspace_path(path)
    value = unicodedata.normalize("NFC", path).strip().replace("\\", "/")
    return _normalize_posix_preserve_case(value)


def _temp_roots() -> tuple[str, ...]:
    raw_roots = {tempfile.gettempdir()}
    for name in ("TEMP", "TMP", "TMPDIR"):
        value = os.environ.get(name)
        if value:
            raw_roots.add(value)
    if os.name != "nt":
        raw_roots.update({"/tmp", "/var/tmp"})
    roots: set[str] = set()
    for root in raw_roots:
        if not root:
            continue
        try:
            real = os.path.realpath(root)
            roots.add(_normalize_for_filesystem(real))
        except (OSError, ValueError):
            continue
    return tuple(sorted(roots))


def _is_under(path: str, root: str) -> bool:
    if path == root:
        return True
    separator = "/" if not root.endswith("/") else ""
    return path.startswith(root + separator)


class ScenePathError(ValueError):
    """A workspace path cannot be canonicalized into a scene key."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def canonicalize_workspace_path(raw: Any) -> str:
    """Resolve an absolute workspace root to its canonical scene key.

    Resolves symlinks/junctions to their real directory, normalizes separators
    and dot segments, removes a trailing separator (except the root), and folds
    case only according to the current filesystem platform (Windows). Relative,
    missing, non-directory and temporary/test paths are rejected.
    """

    if not isinstance(raw, str) or not raw.strip():
        raise ScenePathError("workspace_path_missing", "workspace path is required")
    text = unicodedata.normalize("NFC", raw).strip()
    text = text.replace("\\", "/") if os.name == "nt" else text
    if _DRIVE_RE.match(text):
        if len(text) < 3 or text[2] != "/":
            raise ScenePathError("relative_path", "absolute workspace path is required")
    elif not text.startswith("/"):
        # On POSIX a Windows drive path is still not an absolute local path.
        raise ScenePathError("relative_path", "absolute workspace path is required")
    try:
        real = os.path.realpath(text)
        if not os.path.isdir(real):
            raise ScenePathError("path_not_directory", "workspace path does not resolve to a directory")
        canonical = _normalize_for_filesystem(real)
    except ScenePathError:
        raise
    except (OSError, ValueError) as exc:
        raise ScenePathError("path_unresolvable", f"workspace path cannot be resolved: {exc}") from exc
    if _PYTEST_SEGMENT_RE.search(canonical):
        raise ScenePathError("temp_test_path", "temporary/test workspace paths are not allowed")
    for root in _temp_roots():
        if _is_under(canonical, root):
            raise ScenePathError("temp_test_path", "temporary/test workspace paths are not allowed")
    return canonical


@dataclass(frozen=True)
class ResolvedScene:
    scene_id: str
    canonical_path: str
    workspace_path: str


@dataclass(frozen=True)
class SceneResolution:
    caller: CallerContext
    scenes: tuple[ResolvedScene, ...]
    current_scene_id: str | None
    primary_scene_id: str
    deprecated_override: bool = False
    override_field: str | None = None
    write_scene_id: str | None = None

    @property
    def scope_ids(self) -> tuple[str, ...]:
        return tuple(scene.scene_id for scene in self.scenes)

    @property
    def write_target_id(self) -> str:
        if self.write_scene_id is None:
            raise ToolError(
                "E_SCENE_AMBIGUOUS",
                "调用上下文没有唯一当前工作区，无法确定写入场景",
                details={"resolved_scene_ids": list(self.scope_ids)},
            )
        return self.write_scene_id

    def metadata(self, *, write: bool = False) -> dict[str, Any]:
        scope = [self.write_scene_id] if write and self.write_scene_id else list(self.scope_ids)
        payload: dict[str, Any] = {
            "agent_id": self.caller.agent_id,
            "session_id": self.caller.session_id,
            "current_scene_id": self.current_scene_id,
            "primary_scene_id": self.primary_scene_id,
            "writable": self.current_scene_id is not None,
            "deprecated_override": self.deprecated_override,
        }
        if self.deprecated_override and self.override_field:
            payload["deprecated_field"] = self.override_field
        return {
            "scene_id": self.primary_scene_id,
            "scene_ids": [item for item in scope if isinstance(item, str)],
            "scene_resolution": payload,
        }


class SceneResolver:
    """Resolve caller workspaces to persisted scenes, auto-creating bindings."""

    def __init__(self, ensure_scene: Callable[[str], Mapping[str, Any]]) -> None:
        self._ensure_scene = ensure_scene

    def _create(self, canonical: str) -> ResolvedScene:
        record = self._ensure_scene(canonical)
        scene_id = record.get("scene_id") if isinstance(record, Mapping) else None
        if not isinstance(scene_id, str) or not scene_id:
            raise ToolError("E_SCENE_UNRESOLVED", "场景绑定未能返回有效 scene_id")
        stored_path = record.get("workspace_path") if isinstance(record, Mapping) else None
        return ResolvedScene(
            scene_id=scene_id,
            canonical_path=canonical,
            workspace_path=str(stored_path or canonical),
        )

    @staticmethod
    def _legacy_override(arguments: Mapping[str, Any]) -> tuple[str | None, str | None]:
        values: list[tuple[str, str]] = []
        for field in ("scene_id", "project_id"):
            raw = arguments.get(field)
            if isinstance(raw, str) and raw.strip():
                values.append((field, raw.strip()))
        if not values:
            return None, None
        distinct = {value for _, value in values}
        if len(distinct) > 1:
            raise ToolError(
                "E_SCENE_MISMATCH",
                "scene_id 与 project_id 指向不同场景，无法作为兼容覆盖",
                details={"provided": [value for _, value in values]},
            )
        return values[0][1], values[0][0]

    def resolve(
        self,
        caller: CallerContext | None,
        arguments: Mapping[str, Any] | None = None,
        *,
        mode: str = READ_MODE,
    ) -> SceneResolution:
        if caller is None:
            raise ToolError(
                "E_SCENE_UNRESOLVED",
                "无法从可信调用上下文识别场景：缺少宿主适配器提供的 agent/session/工作区信息；不会回落到默认场景",
                details={"reason": "caller_context_missing"},
            )
        if not caller.agent_id or not caller.session_id:
            raise ToolError(
                "E_SCENE_UNRESOLVED",
                "调用上下文缺少 agent 或 session 标识；不会回落到默认场景",
                details={"reason": "caller_identity_missing"},
            )
        args = arguments or {}
        raw_roots = list(caller.workspace_roots)
        if caller.current_workspace and caller.current_workspace not in raw_roots:
            raw_roots.append(caller.current_workspace)
        if not raw_roots:
            raise ToolError(
                "E_SCENE_UNRESOLVED",
                "调用上下文没有工作区路径，无法识别场景；不会回落到默认场景",
                details={"reason": "workspace_missing"},
            )
        resolved: list[ResolvedScene] = []
        seen_paths: set[str] = set()
        seen_ids: set[str] = set()
        for index, raw in enumerate(raw_roots):
            try:
                canonical = canonicalize_workspace_path(raw)
            except ScenePathError as exc:
                raise ToolError(
                    "E_SCENE_UNRESOLVED",
                    f"工作区路径无法解析为场景：{exc}",
                    details={"reason": exc.reason, "field": "workspace_roots", "index": index},
                ) from exc
            if canonical in seen_paths:
                continue
            seen_paths.add(canonical)
            try:
                scene = self._create(canonical)
            except ToolError:
                raise
            except Exception as exc:  # noqa: BLE001 - storage boundary is structured
                code = getattr(exc, "code", None)
                details = getattr(exc, "details", None)
                raise ToolError(
                    str(code or "E_SCENE_UNRESOLVED"),
                    str(getattr(exc, "message", None) or "场景绑定失败"),
                    details=dict(details) if isinstance(details, Mapping) else {},
                ) from exc
            if scene.scene_id in seen_ids:
                continue
            seen_ids.add(scene.scene_id)
            resolved.append(scene)
        if not resolved:
            raise ToolError(
                "E_SCENE_UNRESOLVED",
                "调用上下文没有可解析的工作区路径；不会回落到默认场景",
                details={"reason": "workspace_missing"},
            )

        current_scene: ResolvedScene | None = None
        if caller.current_workspace:
            try:
                current_canonical = canonicalize_workspace_path(caller.current_workspace)
            except ScenePathError as exc:
                raise ToolError(
                    "E_SCENE_UNRESOLVED",
                    f"当前工作区路径无法解析为场景：{exc}",
                    details={"reason": exc.reason, "field": "current_workspace"},
                ) from exc
            for scene in resolved:
                if scene.canonical_path == current_canonical:
                    current_scene = scene
                    break
            if current_scene is None:
                current_scene = self._create(current_canonical)
                if current_scene.scene_id not in seen_ids:
                    resolved.append(current_scene)
                    seen_ids.add(current_scene.scene_id)
        elif len(resolved) == 1:
            current_scene = resolved[0]

        override_value, override_field = self._legacy_override(args)
        selected: list[ResolvedScene] = list(resolved)
        deprecated = False
        if override_value is not None:
            matched = [scene for scene in resolved if scene.scene_id == override_value]
            if not matched:
                raise ToolError(
                    "E_SCENE_MISMATCH",
                    "旧 scene_id/project_id 覆盖与调用上下文解析出的场景不一致",
                    details={
                        "provided": override_value,
                        "resolved_scene_ids": [scene.scene_id for scene in resolved],
                    },
                )
            selected = [matched[0]]
            deprecated = True

        if mode == WRITE_MODE:
            if current_scene is None:
                raise ToolError(
                    "E_SCENE_AMBIGUOUS",
                    "调用上下文包含多个工作区但缺少唯一当前工作区，写操作被拒绝且未写入任何数据",
                    details={"resolved_scene_ids": [scene.scene_id for scene in resolved]},
                )
            target = current_scene
            if override_value is not None and override_value != target.scene_id:
                raise ToolError(
                    "E_SCENE_MISMATCH",
                    "旧 scene_id/project_id 覆盖不能把写入改到非当前工作区场景",
                    details={
                        "provided": override_value,
                        "write_target_scene_id": target.scene_id,
                    },
                )
            return SceneResolution(
                caller=caller,
                scenes=(target,),
                current_scene_id=current_scene.scene_id,
                primary_scene_id=target.scene_id,
                deprecated_override=deprecated,
                override_field=override_field,
                write_scene_id=target.scene_id,
            )

        if override_value is not None:
            primary = selected[0].scene_id
        elif current_scene is not None:
            primary = current_scene.scene_id
        else:
            primary = selected[0].scene_id
        return SceneResolution(
            caller=caller,
            scenes=tuple(selected),
            current_scene_id=current_scene.scene_id if current_scene else None,
            primary_scene_id=primary,
            deprecated_override=deprecated,
            override_field=override_field,
            write_scene_id=current_scene.scene_id if current_scene else None,
        )
