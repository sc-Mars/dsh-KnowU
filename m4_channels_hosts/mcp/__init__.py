"""MCP tool surface: frozen 43-name catalog, tier governance, query/read/feedback adapters.

component_id: m4_channels_hosts.mcp
change_reason: 管理 MCP 工具面目录与分级治理、query/read 补字段、受控 feedback 归因限速幂等与错误信封。
"""

from .caller import CALLER_CONTEXT_HEADER, CallerContext, CallerContextError
from .errors import ToolError, error_envelope, success_result
from .facade import CallbackFacade, MemoryEnginePort
from .feedback import ExposureRegistry, FeedbackLedger, FeedbackService, default_ledger_path
from .protocol import McpServer
from .registry import ToolCatalog, ToolMeta
from .scenes import (
    READ_MODE,
    WRITE_MODE,
    ResolvedScene,
    ScenePathError,
    SceneResolution,
    SceneResolver,
    canonicalize_workspace_path,
)
from .tools import DangerousToolGate, ToolDispatcher, new_query_id

__all__ = [
    "CALLER_CONTEXT_HEADER",
    "CallerContext",
    "CallerContextError",
    "CallbackFacade",
    "DangerousToolGate",
    "ExposureRegistry",
    "FeedbackLedger",
    "FeedbackService",
    "McpServer",
    "MemoryEnginePort",
    "READ_MODE",
    "WRITE_MODE",
    "ResolvedScene",
    "ScenePathError",
    "SceneResolution",
    "SceneResolver",
    "ToolCatalog",
    "ToolDispatcher",
    "ToolError",
    "ToolMeta",
    "default_ledger_path",
    "error_envelope",
    "new_query_id",
    "success_result",
    "canonicalize_workspace_path",
]
