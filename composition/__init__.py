"""Unique composition root for the KnowU v5 engine foundation.

component_id: composition.root
change_reason: 唯一组合根：读取外置配置、显式构造并接线组件、管理启停与启动诊断。

Public startup contract: ``create_app(config_path)`` reads external config,
constructs and wires components explicitly, then the caller drives
``start()`` / ``stop()``. No business rules live here.
"""

from .app import App, create_app
from .config import AppConfig, ConfigError, load_app_config
from .engine import (
    CompositionEngineFacade,
    FailClosedHostOriginalReader,
    ModelManagerEmbeddingPort,
)
from .errors import StartupError
from .injection import InjectionBundle, build_injection_service
from .platform import (
    build_download_policy,
    build_embedding_runtime,
    build_engine_supervisor,
    build_model_manager,
    build_notice_store,
    build_runtime_provisioner,
)
from .runtime import RuntimeBundle, bind_model_status, build_engine_runtime, build_runtime

__all__ = [
    "App",
    "AppConfig",
    "CompositionEngineFacade",
    "ConfigError",
    "FailClosedHostOriginalReader",
    "InjectionBundle",
    "ModelManagerEmbeddingPort",
    "RuntimeBundle",
    "StartupError",
    "bind_model_status",
    "build_download_policy",
    "build_embedding_runtime",
    "build_engine_runtime",
    "build_engine_supervisor",
    "build_injection_service",
    "build_model_manager",
    "build_notice_store",
    "build_runtime",
    "build_runtime_provisioner",
    "create_app",
    "load_app_config",
]
