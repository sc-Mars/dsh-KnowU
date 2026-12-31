"""Selfcheck CLI: `python -m m4_channels_hosts.selfcheck --data-root ...`."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Sequence

from m2_memory_policy.parameters import ParameterStore

from .checks import STATUS_OK, run_selfcheck
from .hosts import HostState, V1_PRIMARY_HOST
from .settings import SelfcheckSettings


def _tri_state(value: str | None) -> bool | None:
    if value is None or value == "auto":
        return None
    if value == "yes":
        return True
    if value == "no":
        return False
    raise ValueError("expected auto|yes|no")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m m4_channels_hosts.selfcheck",
        description="KnowU L1-L3 read-only connection selfcheck (writes connect/selfcheck.json).",
    )
    parser.add_argument("--data-root", required=True, help="engine data_root (external configuration)")
    parser.add_argument("--parameters", help="optional external parameter override file")
    parser.add_argument("--hard-fail", action="store_true", help="exit 1 when status is not ok")
    parser.add_argument("--json", action="store_true", help="print the selfcheck report JSON to stdout")
    parser.add_argument("--host-installed", choices=("auto", "yes", "no"), default="auto")
    parser.add_argument("--host-configured", choices=("auto", "yes", "no"), default="auto")
    parser.add_argument("--workspace-scoped", action="store_true", help="mark the host as workspace-scoped only")
    args = parser.parse_args(argv)
    try:
        params = ParameterStore(args.parameters)
        settings = SelfcheckSettings.from_parameters(params, args.data_root)
        if args.hard_fail:
            settings = replace(settings, hard_fail=True)
        installed_override = _tri_state(args.host_installed)
        configured_override = _tri_state(args.host_configured)
    except Exception as exc:  # noqa: BLE001 - actionable startup failure without stack output
        print(
            json.dumps({"error": {"code": "selfcheck_config_invalid", "message": f"自检配置无效：{type(exc).__name__}"}}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    if installed_override is None or configured_override is None:
        from .hosts import DshHostProbe

        probe_state = DshHostProbe().probe()
        installed = probe_state.installed if installed_override is None else installed_override
        configured = probe_state.configured if configured_override is None else configured_override
    else:
        installed = installed_override
        configured = configured_override
    hosts = [
        HostState(
            host=V1_PRIMARY_HOST,
            installed=installed,
            configured=configured,
            workspace_scoped=bool(args.workspace_scoped),
        )
    ]
    report, exit_code, error_message = run_selfcheck(settings, params, hosts=hosts)
    if error_message:
        print(
            json.dumps(
                {
                    "error": {
                        "code": "selfcheck_write_failed",
                        "message": error_message,
                    }
                },
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return exit_code
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        summary = {
            "status": report["status"],
            "engine": report["engine"],
            "hosts": [{"host": host["host"], "status": host["status"]} for host in report["hosts"]],
            "exit_code": exit_code,
            "ok": report["status"] == STATUS_OK,
        }
        print(json.dumps(summary, ensure_ascii=False))
    return exit_code


__all__ = ["main"]
