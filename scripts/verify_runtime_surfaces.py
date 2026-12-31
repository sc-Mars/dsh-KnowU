"""Verify CT-1/CT-2 snapshots against the actual runtime surface.

Reads tools/list through the real McpServer JSON-RPC handler and the route
table through the real HttpApplication; compares them with the frozen
snapshots and the read-only legacy baseline. No fixed tool/route counts.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Sequence

from m2_memory_policy.parameters import ParameterStore
from m4_channels_hosts.http import InternalTokenStore, build_http_application
from m4_channels_hosts.mcp import (
    CallbackFacade,
    ExposureRegistry,
    FeedbackLedger,
    FeedbackService,
    McpServer,
    ToolCatalog,
    ToolDispatcher,
)
from m4_channels_hosts.mcp.stable_core import render_stable_core
from m4_channels_hosts.runtime import RuntimeStatus

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS = ROOT / "spec"
CT1_PATH = CONTRACTS / "ct01_engine_mcp_tools.json"
CT2_PATH = CONTRACTS / "ct02_internal_http.json"
APPENDIX_PATH = CONTRACTS / "runtime-interface.appendix.json"
CT03_PATH = CONTRACTS / "ct03_prompt_block.json"
_TIERS = ("read-only", "controlled-write", "dangerous")
_REGISTRATIONS = ("always", "conditional")


def _build_dispatcher(params: ParameterStore):
    catalog = ToolCatalog.load(params)
    facade = CallbackFacade()
    exposures = ExposureRegistry(params)
    temp = tempfile.TemporaryDirectory(prefix="knowu-verify-surface-")
    ledger = FeedbackLedger(Path(temp.name) / "ledger.jsonl")
    feedback = FeedbackService(params=params, facade=facade, exposures=exposures, ledger=ledger)
    dispatcher = ToolDispatcher(catalog=catalog, facade=facade, feedback=feedback, exposures=exposures)
    return dispatcher, temp


def verify() -> tuple[bool, list[dict[str, Any]]]:
    params = ParameterStore()
    results: list[dict[str, Any]] = []

    def record(name: str, ok: bool, detail: Any) -> None:
        results.append({"check": name, "ok": bool(ok), "detail": detail})

    ct1 = json.loads(CT1_PATH.read_text(encoding="utf-8"))
    ct2 = json.loads(CT2_PATH.read_text(encoding="utf-8"))
    appendix = json.loads(APPENDIX_PATH.read_text(encoding="utf-8"))
    dispatcher, temp = _build_dispatcher(params)
    try:
        server = McpServer(dispatcher)
        initialized = server.handle(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            session_id="verify",
        )
        instructions = initialized["result"]["instructions"] if initialized and "result" in initialized else ""
        listed = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, session_id="verify")
        actual_tools = listed["result"]["tools"] if listed and "result" in listed else []
        snapshot_tools = ct1.get("tools", [])
        snapshot_by_name = {tool["name"]: tool for tool in snapshot_tools if isinstance(tool, dict)}
        expected_online = {}
        for tool in snapshot_tools:
            registration = tool.get("registration")
            if registration == "always":
                expected_online[tool["name"]] = tool
            elif registration == "conditional":
                condition = tool.get("condition")
                if condition and bool(params.get(condition)):
                    expected_online[tool["name"]] = tool
        actual_by_name = {tool["name"]: tool for tool in actual_tools}
        record(
            "ct1_tool_name_set_matches",
            set(actual_by_name) == set(expected_online),
            {
                "missing_in_runtime": sorted(set(expected_online) - set(actual_by_name)),
                "unregistered_in_snapshot": sorted(set(actual_by_name) - set(expected_online)),
            },
        )
        mismatches: list[str] = []
        for name, snapshot_tool in expected_online.items():
            runtime_tool = actual_by_name.get(name)
            if runtime_tool is None:
                continue
            for runtime_field, snapshot_field in (
                ("description", "description"),
                ("inputSchema", "input"),
                ("outputSchema", "output"),
            ):
                left = json.dumps(runtime_tool.get(runtime_field), sort_keys=True, ensure_ascii=False)
                right = json.dumps(snapshot_tool.get(snapshot_field), sort_keys=True, ensure_ascii=False)
                if left != right:
                    mismatches.append(f"{name}.{runtime_field}")
        record("ct1_schema_description_equal", not mismatches, {"mismatches": mismatches})
        meta_errors: list[str] = []
        for name, tool in snapshot_by_name.items():
            if tool.get("tier") not in _TIERS:
                meta_errors.append(f"{name}: invalid tier")
            if tool.get("registration") not in _REGISTRATIONS:
                meta_errors.append(f"{name}: invalid registration")
            if tool.get("registration") == "conditional" and not tool.get("condition"):
                meta_errors.append(f"{name}: conditional without condition")
            alias_of = tool.get("alias_of")
            if alias_of and alias_of not in snapshot_by_name:
                meta_errors.append(f"{name}: alias target missing {alias_of}")
            if not isinstance(tool.get("deprecated"), bool):
                meta_errors.append(f"{name}: deprecated must be boolean")
            if "何时该用" not in str(tool.get("description")) or "何时不该用" not in str(tool.get("description")):
                meta_errors.append(f"{name}: description lacks when-to/when-not")
        record("ct1_metadata_and_descriptions", not meta_errors, {"errors": meta_errors})
        baseline = appendix["mcp"]["baseline"]
        legacy_names = (
            list(baseline["canonical"])
            + [item["name"] for item in baseline["aliases"]]
            + list(baseline["maintenance"])
            + [baseline["feedback"]["name"]]
        )
        missing_legacy = [name for name in legacy_names if name not in snapshot_by_name]
        # Conditional tools (default-hidden unwired placeholders and the feedback
        # kill switch) remain in the frozen catalog; "zero loss" means their
        # names still exist in the runtime catalog, not necessarily in the
        # default tools/list payload.
        runtime_catalog_names = set(dispatcher.catalog.names())
        dropped_actual = [name for name in legacy_names if name not in runtime_catalog_names]
        record(
            "m10_legacy_tool_names_zero_loss",
            not missing_legacy and not dropped_actual,
            {"missing_in_snapshot": missing_legacy, "missing_in_runtime": dropped_actual},
        )
        dangerous_expected = set(appendix["mcp"]["risk_tiers"]["dangerous"])
        dangerous_actual = {tool["name"] for tool in snapshot_tools if tool.get("tier") == "dangerous"}
        record(
            "tier_dangerous_set_matches_inventory",
            dangerous_expected == dangerous_actual,
            {"missing": sorted(dangerous_expected - dangerous_actual), "extra": sorted(dangerous_actual - dangerous_expected)},
        )
        record(
            "ct1_instructions_same_source",
            instructions == render_stable_core() and instructions == dispatcher.instructions(),
            {"instructions_sha256": ct1.get("governance", {}).get("same_source_stable_core", {}).get("instructions_sha256")},
        )
        ct03 = json.loads(CT03_PATH.read_text(encoding="utf-8"))
        # the generated module is checked byte-for-byte by scripts.generate_mcp_catalog --check
        record(
            "ct1_freeze_metadata",
            ct1.get("contract_id") == "CT-1"
            and ct1.get("status") == "FROZEN"
            and bool(ct1.get("freeze_version"))
            and bool(ct1.get("freeze_date"))
            and ct03.get("stable_core", {}).get("id") is not None,
            {"freeze_version": ct1.get("freeze_version"), "freeze_date": ct1.get("freeze_date")},
        )
        # CT-2 runtime route table vs snapshot
        application = build_http_application(
            dispatcher=dispatcher,
            status=RuntimeStatus(),
            token_store=InternalTokenStore(Path(temp.name) / "internal_token"),
        )
        runtime_routes = application.route_table()
        snapshot_routes = ct2.get("routes", [])
        runtime_keys = {(route["method"], route["path"]): route for route in runtime_routes}
        snapshot_keys = {(route["method"], route["path"]): route for route in snapshot_routes}
        route_diff: list[str] = []
        if set(runtime_keys) != set(snapshot_keys):
            route_diff.append(
                f"key sets differ: runtime_only={sorted(set(runtime_keys)-set(snapshot_keys))}, snapshot_only={sorted(set(snapshot_keys)-set(runtime_keys))}"
            )
        for key, runtime_route in runtime_keys.items():
            snapshot_route = snapshot_keys.get(key)
            if snapshot_route is None:
                continue
            for field in ("auth", "tier"):
                if snapshot_route.get(field) != runtime_route.get(field):
                    route_diff.append(f"{key} {field} mismatch")
        record("ct2_route_table_equal", not route_diff, {"diffs": route_diff})
        boundary_errors: list[str] = []
        for route in snapshot_routes:
            path = route["path"]
            if path.startswith("/internal/"):
                if route.get("auth") != "internal":
                    boundary_errors.append(f"{path}: internal route must require internal auth")
                if route.get("prefix") != "/internal":
                    boundary_errors.append(f"{path}: prefix must be /internal")
            elif path not in ("/health", "/mcp"):
                boundary_errors.append(f"{path}: non-internal route outside the two allowed probes")
        record("ct2_route_boundary", not boundary_errors, {"errors": boundary_errors})
        old_routes = list(appendix["internal_http"]["current_source_routes"])
        changelog = ct2.get("changelog", {})
        not_brought = {item["path"] for item in changelog.get("not_brought_forward", [])}
        snapshot_internal = {route["path"] for route in snapshot_routes if route["path"].startswith("/internal/")}
        unexplained = [path for path in old_routes if path not in snapshot_internal and path not in not_brought]
        record("ct2_old_routes_all_accounted", not unexplained, {"unexplained": unexplained})
        record(
            "ct2_freeze_metadata",
            ct2.get("contract_id") == "CT-2"
            and ct2.get("status") == "FROZEN"
            and ct2.get("bind_host") == "127.0.0.1"
            and ct2.get("auth", {}).get("legacy_literal_1_default_allowed") is False,
            {"freeze_version": ct2.get("freeze_version"), "freeze_date": ct2.get("freeze_date")},
        )
    finally:
        temp.cleanup()
    passed = all(item["ok"] for item in results)
    return passed, results


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", help="optional JSON report path (relative to repo root)")
    args = parser.parse_args(argv)
    passed, results = verify()
    for item in results:
        print(f"[{'PASS' if item['ok'] else 'FAIL'}] {item['check']}")
        if not item["ok"]:
            print(json.dumps(item["detail"], ensure_ascii=False, indent=2))
    print(f"RUNTIME SURFACE VERIFY: {'PASS' if passed else 'FAIL'} ({sum(1 for item in results if item['ok'])}/{len(results)})")
    if args.report:
        target = Path(args.report)
        if not target.is_absolute():
            target = ROOT / target
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps({"schema_version": 1, "verdict": "pass" if passed else "fail", "checks": results}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
