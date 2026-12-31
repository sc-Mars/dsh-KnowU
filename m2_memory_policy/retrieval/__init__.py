"""M2 retrieval policy values injected into the M1 retrieval capability.

component_id: m2_memory_policy.retrieval
change_reason: 从 M2 统一参数源读取检索与参考原文策略值并构造注入 M1 的设置对象。
"""

from .loader import load_retrieval_settings

__all__ = ["load_retrieval_settings"]
