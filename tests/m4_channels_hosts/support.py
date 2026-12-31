"""Test doubles + helpers for M4 runtime/MCP/HTTP/selfcheck tests (isolated temp roots only)."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import socket
from pathlib import Path
from typing import Any, Mapping

from m2_memory_policy.parameters import ParameterStore
from m4_channels_hosts.mcp import (
    CallerContext,
    CallbackFacade,
    DangerousToolGate,
    ExposureRegistry,
    FeedbackLedger,
    FeedbackService,
    ToolCatalog,
    ToolDispatcher,
    ToolError,
    default_ledger_path,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TEST_WORKSPACE = (_REPO_ROOT / ".knowu-test-workspaces" / "default").resolve()
DEFAULT_TEST_WORKSPACE.mkdir(parents=True, exist_ok=True)


def test_caller(
    workspace: str | Path | None = None,
    *,
    agent: str = "test-agent",
    session: str = "test-session",
    roots: list[str | Path] | None = None,
    current: str | Path | None | str = "__auto__",
    turn_id: int | None = None,
) -> CallerContext:
    root = str(workspace if workspace is not None else DEFAULT_TEST_WORKSPACE)
    if roots is None:
        workspace_roots = (root,)
    else:
        workspace_roots = tuple(str(item) for item in roots)
    if current == "__auto__":
        current_workspace = root
    elif current is None:
        current_workspace = None
    else:
        current_workspace = str(current)
    return CallerContext(
        agent_id=agent,
        session_id=session,
        workspace_roots=workspace_roots,
        current_workspace=current_workspace,
        turn_id=turn_id,
    )


class FakeEngineFacade:
    """In-memory engine facade test double; no database, no network, records every call."""

    def __init__(self) -> None:
        self.scenes: dict[str, dict[str, Any]] = {
            "main": {
                "name": "main",
                "nodes": {
                    "node:1": {
                        "node_id": "node:1",
                        "title": "标题一",
                        "body": "正文一",
                        "status": "active",
                        "source_refs": ["ref:a"],
                    },
                    "node:2": {
                        "node_id": "node:2",
                        "title": "标题二",
                        "body": "正文二",
                        "status": "active",
                        "source_refs": [],
                    },
                },
            }
        }
        self.calls: list[tuple[Any, ...]] = []
        self.feedback_events: list[dict[str, Any]] = []
        self.fail_query_with: Exception | None = None
        self.fail_feedback_with: Exception | None = None
        self.fail_invoke_with: Exception | None = None
        self.recall_id: str | None = "rcpt_demo_1"
        self.scene_paths: dict[str, str] = {
            os.path.normcase(os.path.realpath(str(DEFAULT_TEST_WORKSPACE))): "main"
        }

    def ensure_scene(self, workspace_path: str) -> Mapping[str, Any]:
        normalized = os.path.normcase(os.path.realpath(str(workspace_path)))
        existing = self.scene_paths.get(normalized)
        if existing is not None:
            return {"scene_id": existing, "workspace_path": str(workspace_path)}
        scene_id = "scene:" + hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:12]
        self.scene_paths[normalized] = scene_id
        self.scenes.setdefault(scene_id, {"name": scene_id, "nodes": {}})
        self.scenes[scene_id].setdefault("workspace_path", str(workspace_path))
        return {"scene_id": scene_id, "workspace_path": str(workspace_path)}

    def snapshot(self) -> dict[str, Any]:
        return copy.deepcopy(self.scenes)

    def _scene_nodes(self, args: Mapping[str, Any]) -> dict[str, Any]:
        scene = str(args.get("scene_id") or args.get("project_id") or "")
        return self.scenes.get(scene, {}).get("nodes", {})

    def query(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        self.calls.append(("query", dict(arguments)))
        if self.fail_query_with is not None:
            raise self.fail_query_with
        scene = str(arguments.get("scene_id") or arguments.get("project_id") or "")
        nodes = self._scene_nodes(arguments)
        query_text = str(arguments.get("query") or "")
        if "nomatch" in query_text or not nodes:
            return {"matches": [], "pending_related": 0, "scene_id": scene}
        matches: list[dict[str, Any]] = []
        for node_id, node in nodes.items():
            if node.get("status") != "active":
                continue
            content = node["body"] if arguments.get("include_content") else node["body"][:1] + "…"
            matches.append(
                {
                    "card_id": node_id,
                    "title": node["title"],
                    "content": content,
                    "score": 0.9,
                    "hit_channels": ["fts"],
                    "last_activated_at": "2026-12-30T00:00:00Z",
                }
            )
        result: dict[str, Any] = {"matches": matches, "pending_related": 0, "scene_id": scene}
        if self.recall_id:
            result["recall_id"] = self.recall_id
        return result

    def read(self, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        self.calls.append(("read", dict(arguments)))
        node_id = str(arguments.get("node_id") or arguments.get("card_id") or "")
        for scene_id, scene in self.scenes.items():
            node = scene["nodes"].get(node_id)
            if node is not None:
                return {
                    "card_id": node_id,
                    "node_id": node_id,
                    "title": node["title"],
                    "content": node["body"],
                    "status": node["status"],
                    "source_refs": node["source_refs"],
                    "revision": 1,
                    "scene_id": scene_id,
                    "user_original_dialogue_background": None,
                }
        raise ToolError("node_not_found", f"节点不存在：{node_id}")

    def record_feedback(self, event: Mapping[str, Any]) -> Mapping[str, Any]:
        self.calls.append(("record_feedback", dict(event)))
        if self.fail_feedback_with is not None:
            raise self.fail_feedback_with
        self.feedback_events.append(dict(event))
        return {
            "ok": True,
            "recorded": {
                "used": len(event["used"]),
                "partial": 0,
                "unused": len(event["unused"]),
                "rejected": len(event["rejected"]),
            },
            "edges_strengthened": 0,
            "edges_weakened": 0,
            "observe_only": True,
            "duplicate": 0,
        }

    def invoke(self, tool_name: str, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        self.calls.append(("invoke", tool_name, dict(arguments)))
        if self.fail_invoke_with is not None:
            raise self.fail_invoke_with
        if tool_name == "list_scenes":
            return {
                "projects": [
                    {
                        "project_id": scene_id,
                        "name": scene["name"],
                        "card_count": len(scene["nodes"]),
                        "last_used_at": "",
                        "archived": False,
                    }
                    for scene_id, scene in self.scenes.items()
                ]
            }
        if tool_name == "memory_status":
            return {
                "card_count": sum(len(scene["nodes"]) for scene in self.scenes.values()),
                "storage_state": "ok",
            }
        if tool_name == "save_memory":
            content = str(arguments.get("content") or "")
            node_id = f"node:{len(self.calls)}"
            self.scenes.setdefault("main", {"name": "main", "nodes": {}})["nodes"][node_id] = {
                "node_id": node_id,
                "title": str(arguments.get("title") or ""),
                "body": content,
                "status": "active",
                "source_refs": [str(arguments.get("source_ref") or "")],
            }
            return {"card_id": node_id, "node_id": node_id}
        if tool_name in ("archive_memory", "delete_memory"):
            node_id = str(arguments.get("card_id") or "")
            for scene in self.scenes.values():
                scene["nodes"].pop(node_id, None)
            return {"ok": True}
        if tool_name == "list_memory":
            return {"cards": []}
        return {"ok": True, "tool": tool_name}


def write_parameters(root: Path, overrides: Mapping[str, Any]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / "parameters.json"
    path.write_text(
        json.dumps({"schema_version": 1, "overrides": dict(overrides)}, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


def build_dispatcher(
    root: Path,
    *,
    overrides: Mapping[str, Any] | None = None,
    facade: FakeEngineFacade | None = None,
    gate: DangerousToolGate | None = None,
):
    params = ParameterStore(write_parameters(root, overrides or {}))
    fake = facade or FakeEngineFacade()
    catalog = ToolCatalog.load(params)
    exposures = ExposureRegistry(params)
    ledger_path = default_ledger_path(root)
    feedback = FeedbackService(
        params=params,
        facade=fake,
        exposures=exposures,
        ledger=FeedbackLedger(ledger_path),
    )
    dispatcher = ToolDispatcher(
        catalog=catalog,
        facade=fake,
        feedback=feedback,
        exposures=exposures,
        gate=gate,
    )
    return dispatcher, fake, params, ledger_path


def free_port(headroom: int = 5, attempts: int = 16) -> int:
    """Ask the OS for one free loopback port with ``headroom`` ports still in range above it.

    Callers commonly build small ranges such as ``base + 4``/``base + 5``; the OS dynamic
    range reaches 65535, so a base above ``65535 - headroom`` would overflow the port bounds.
    """

    for _ in range(attempts):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        if port + headroom <= 65535:
            return port
    raise AssertionError(f"no free loopback port with {headroom} ports of headroom below 65536")


def occupy_port(port: int) -> socket.socket:
    """Bind+listen a loopback port so candidate selection must skip it."""

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", port))
    sock.listen(5)
    return sock
