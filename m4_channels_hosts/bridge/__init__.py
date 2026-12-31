"""DSH plugin host bridge client (read-only host original text slices).

component_id: m4_channels_hosts.bridge
change_reason: DSH 插件宿主原文桥客户端：描述文件发现与回环安全校验、切片 HTTP 读取与冻结错误码映射。
"""

from .reader import DshHostReaderClient, host_reader_from_data_root

__all__ = ["DshHostReaderClient", "host_reader_from_data_root"]
