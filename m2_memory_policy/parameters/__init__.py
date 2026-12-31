"""Single authoritative M2 parameter source (registry + store + reference renderer).

component_id: m2_memory_policy.parameters
change_reason: 管理全仓唯一业务参数注册表、外置覆盖加载校验与结构化参数诊断。
"""

from .errors import ParameterError
from .reference import render_parameter_reference
from .registry import load_registry_document
from .store import ParameterStore

__all__ = [
    "ParameterError",
    "ParameterStore",
    "load_registry_document",
    "render_parameter_reference",
]
