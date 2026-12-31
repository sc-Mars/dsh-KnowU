"""Selfcheck settings resolved from external configuration + the M2 parameter source."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path

from m4_channels_hosts.runtime import ParameterReader, expand_data_root_path

CONTRACT_VERSION = "KU-RT-CONTRACT-v5.0.0-rt1"
_HANDSHAKE_MODES = ("http_health", "mcp")


@dataclass(frozen=True)
class SelfcheckSettings:
    port_file: Path
    selfcheck_file: Path
    handshake: str
    probe_scene_id: str
    probe_query: str
    probe_top_k: int
    step_timeout_ms: int
    hard_fail: bool
    token_file: Path
    probe_workspace: Path

    @classmethod
    def from_parameters(cls, params: ParameterReader, data_root: str | Path) -> "SelfcheckSettings":
        handshake = params.get_str("selfcheck.handshake")
        if handshake not in _HANDSHAKE_MODES:
            raise ValueError(f"selfcheck.handshake must be one of {_HANDSHAKE_MODES}")
        probe_workspace_override = os.environ.get("KNOWU_SELFCHECK_WORKSPACE", "").strip()
        probe_workspace = (
            Path(probe_workspace_override).resolve()
            if probe_workspace_override
            else Path(data_root).resolve() / "connect" / "scenes" / params.get_str("selfcheck.probe_scene_id")
        )
        return cls(
            port_file=expand_data_root_path(params.get_str("paths.port_file"), data_root),
            selfcheck_file=expand_data_root_path(params.get_str("paths.selfcheck_file"), data_root),
            handshake=handshake,
            probe_scene_id=params.get_str("selfcheck.probe_scene_id"),
            probe_query=params.get_str("selfcheck.probe_query"),
            probe_top_k=params.get_int("selfcheck.probe_top_k"),
            step_timeout_ms=params.get_int("selfcheck.step_timeout_ms"),
            hard_fail=params.get_bool("selfcheck.hard_fail"),
            token_file=expand_data_root_path(params.get_str("paths.internal_token_file"), data_root),
            probe_workspace=probe_workspace,
        )
