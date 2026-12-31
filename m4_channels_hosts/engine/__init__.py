"""Engine facade for the frozen MCP/HTTP tool surface (explicit domain dependencies).

component_id: m4_channels_hosts.engine
change_reason: 承载冻结 MCP 工具的业务编排：记忆/场景读写与列表状态、检索结果呈现、归档确认与设置写通道。
"""

from .facade import EngineFacade
from .log_tools import PLinkPortAdapter, build_original_chain_link_port
from .settings_channel import SettingsService

__all__ = [
    "EngineFacade",
    "PLinkPortAdapter",
    "SettingsService",
    "build_original_chain_link_port",
]
