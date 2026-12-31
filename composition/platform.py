"""Platform-layer (M5) factories: model auto-download, runtime bootstrap and engine supervision.

Thin entry shells (DSH plugin host side, engine bootstrap, selfcheck) MUST call
these builders instead of constructing M5 components themselves (EB-ROOT-01).
All policy values are read from the injected M2 parameter store; the port-file
resolver defaults to the single M4 ``resolve_base_url`` entry.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from m2_memory_policy.parameters import ParameterStore
from m4_channels_hosts.runtime import resolve_base_url as resolve_engine_base_url
from m5_platform.download import (
    DownloadPolicy,
    NoticeStore,
    download_policy_from_store,
    load_runtime_manifest,
)
from m5_platform.model import (
    BgeM3Runtime,
    EncoderBackend,
    ModelManager,
    ModelRuntimePort,
    ModelSettings,
)
from m5_platform.runtime import EngineSupervisor, RuntimeProvisioner


def build_download_policy(parameters: ParameterStore) -> DownloadPolicy:
    """Download policy (sources/timeouts/retries/resume/disk/locks) from registered M2 keys."""

    return download_policy_from_store(parameters)


def build_notice_store(state_dir: str | Path) -> NoticeStore:
    """Shared first-run network-exception notice store (model + runtime use one state dir)."""

    return NoticeStore(Path(state_dir))


def build_embedding_runtime(
    parameters: ParameterStore,
    *,
    backend: EncoderBackend | None = None,
) -> BgeM3Runtime:
    """Real bge-m3 runtime; dim/batch size come only from registered M2 keys."""

    return BgeM3Runtime(
        model_id=parameters.get_str("model.embedding.model_id"),
        dim=parameters.get_int("model.embedding.dim"),
        batch_size=parameters.get_int("search.semantic.embed_batch_size"),
        backend=backend,
    )


def build_model_manager(
    parameters: ParameterStore,
    *,
    manifest_path: str | Path,
    install_root: str | Path,
    runtime: ModelRuntimePort | None = None,
    state_dir: str | Path | None = None,
    notice_store: NoticeStore | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    usage_fn: Callable[[Any], Any] | None = None,
) -> ModelManager:
    settings = ModelSettings(
        model_id=parameters.get_str("model.embedding.model_id"),
        revision=parameters.get_str("model.embedding.revision"),
        precision=parameters.get_str("model.embedding.precision"),
        dim=parameters.get_int("model.embedding.dim"),
        manifest_path=Path(manifest_path),
        install_root=Path(install_root),
        policy=download_policy_from_store(parameters),
        state_dir=Path(state_dir) if state_dir is not None else None,
    )
    resolved_runtime = runtime if runtime is not None else build_embedding_runtime(parameters)
    return ModelManager(
        settings,
        runtime=resolved_runtime,
        notice_store=notice_store,
        sleep_fn=sleep_fn,
        usage_fn=usage_fn,
        warmup_timeout_ms=parameters.get_int("engine.model.warmup_timeout_ms"),
    )


def build_runtime_provisioner(
    parameters: ParameterStore,
    *,
    manifest_path: str | Path,
    install_root: str | Path,
    platform_tag: str | None = None,
    notice_store: NoticeStore | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    usage_fn: Callable[[Any], Any] | None = None,
) -> RuntimeProvisioner:
    manifest = load_runtime_manifest(manifest_path)
    return RuntimeProvisioner(
        Path(install_root),
        manifest,
        download_policy_from_store(parameters),
        platform_tag=platform_tag,
        notice_store=notice_store,
        sleep_fn=sleep_fn,
        usage_fn=usage_fn,
    )


def build_engine_supervisor(
    parameters: ParameterStore,
    *,
    port_file: str | Path,
    launch: Callable[[], Any],
    start_lock_path: str | Path,
    resolve_base_url: Callable[[Path], str] | None = None,
    probe_health: Callable[[str, int], Any] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    monotonic_fn: Callable[[], float] | None = None,
) -> EngineSupervisor:
    return EngineSupervisor(
        port_file=port_file,
        resolve_base_url=resolve_base_url if resolve_base_url is not None else resolve_engine_base_url,
        launch=launch,
        start_lock_path=start_lock_path,
        wake_timeout_ms=parameters.get_int("engine.wake_timeout_ms"),
        discovery_timeout_ms=parameters.get_int("engine.discovery_timeout_ms"),
        retry_interval_ms=parameters.get_int("engine.retry_interval_ms"),
        probe_timeout_ms=parameters.get_int("engine.connect_timeout_ms"),
        probe_health=probe_health,
        lock_poll_ms=parameters.get_int("engine.retry_interval_ms"),
        sleep_fn=sleep_fn,
        monotonic_fn=monotonic_fn,
    )
