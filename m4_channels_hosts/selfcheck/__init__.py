"""L1-L3 connection selfcheck: port/TCP, protocol handshake, read-only capability probe.

component_id: m4_channels_hosts.selfcheck
change_reason: 管理引擎连接三层自检、状态如实聚合、selfcheck.json 原子落盘与退出码。
"""

from .checks import (
    CONTRACT_VERSION,
    SCHEMA_VERSION,
    STATUS_ABSENT,
    STATUS_DEGRADED,
    STATUS_OK,
    STATUS_WORKSPACE_SCOPED,
    evaluate_selfcheck,
    run_selfcheck,
)
from .hosts import V1_PRIMARY_HOST, DshHostProbe, HostState, default_hosts
from .report import write_selfcheck_report
from .settings import SelfcheckSettings

__all__ = [
    "CONTRACT_VERSION",
    "DshHostProbe",
    "HostState",
    "SCHEMA_VERSION",
    "STATUS_ABSENT",
    "STATUS_DEGRADED",
    "STATUS_OK",
    "STATUS_WORKSPACE_SCOPED",
    "SelfcheckSettings",
    "V1_PRIMARY_HOST",
    "default_hosts",
    "evaluate_selfcheck",
    "run_selfcheck",
    "write_selfcheck_report",
]
