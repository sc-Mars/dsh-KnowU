"""Loopback-only endpoint policy and engine port-file codec.

component_id: m4_channels_hosts.loopback
change_reason: 管理本机回环绑定约束与 engine_port 端口文件格式的纯协议规则。
"""

from .endpoint import (
    EndpointError,
    LoopbackEndpoint,
    format_port_file,
    is_loopback_host,
    parse_port_file,
)

__all__ = [
    "EndpointError",
    "LoopbackEndpoint",
    "format_port_file",
    "is_loopback_host",
    "parse_port_file",
]
