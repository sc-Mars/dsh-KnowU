"""Portable runtime provisioning and single-instance engine supervision.

component_id: m5_platform.runtime
change_reason: 管理便携运行时的首次引导（清单校验、安全解包、版本隔离私有目录）与单实例引擎拉起：先探测复用健康兼容引擎，锁内双检后仅拉起一个，不抢占端口。
"""

from .provisioner import RuntimeInstallation, RuntimeProvisioner
from .supervisor import EngineStatus, EngineSupervisor

__all__ = ["EngineStatus", "EngineSupervisor", "RuntimeInstallation", "RuntimeProvisioner"]
