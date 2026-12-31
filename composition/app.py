"""Explicit, compile-time wiring of the v5 foundation components."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable

from m1_memory_core.storage import (
    BankSettings,
    EdgeComposeParams,
    MemoryEngine,
    NodeLimits,
    StorageLimits,
    StorageRuntime,
)
from m2_memory_policy.parameters import ParameterStore
from m2_memory_policy.write import WritePolicyService
from m3_data_governance.archive import ArchiveService, ConfirmationAuthority
from m3_data_governance.migration import DatabaseMigrationService, MigrationPlanner
from m4_channels_hosts.loopback import LoopbackEndpoint
from m5_platform.artifacts import ArtifactVerifier

from .config import AppConfig, load_app_config
from .errors import StartupError


def _build(component_id: str, dependencies: tuple[str, ...], factory: Callable[[], Any]) -> Any:
    try:
        return factory()
    except Exception as exc:  # attribution boundary: every failure names component + deps
        raise StartupError(component_id, dependencies, exc) from exc


class App:
    """Wired foundation application; components are injected, never looked up."""

    def __init__(
        self,
        *,
        config: AppConfig,
        parameters: ParameterStore,
        migration: MigrationPlanner,
        endpoint: LoopbackEndpoint,
        artifacts: ArtifactVerifier,
        storage: StorageRuntime,
        archive_confirmation_ttl_seconds: float | None = None,
    ) -> None:
        self._config = config
        self._parameters = parameters
        self._migration = migration
        self._endpoint = endpoint
        self._artifacts = artifacts
        self._storage = storage
        self._archive_confirmation_ttl_seconds = archive_confirmation_ttl_seconds
        self._started = False
        self._stopped = False

    @property
    def config(self) -> AppConfig:
        return self._config

    @property
    def parameters(self) -> ParameterStore:
        return self._parameters

    @property
    def migration(self) -> MigrationPlanner:
        return self._migration

    @property
    def endpoint(self) -> LoopbackEndpoint:
        return self._endpoint

    @property
    def artifacts(self) -> ArtifactVerifier:
        return self._artifacts

    @property
    def storage(self) -> StorageRuntime:
        return self._storage

    @property
    def started(self) -> bool:
        return self._started

    def start(self) -> None:
        if self._stopped:
            raise RuntimeError("App cannot be restarted after stop(); build a new App instead")
        if self._started:
            return
        self._started = True

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._started = False
        self._storage.close_all()
        self._parameters.close()

    def open_bank(self, bank_id: str) -> MemoryEngine:
        """Open (or reuse) an isolated memory bank through the configured storage runtime."""

        return self._storage.open_bank(bank_id)

    def open_archive(self, bank_id: str) -> ArchiveService:
        """Wire the M3 archive service over the bank engine and its confirmation ledger."""

        if self._archive_confirmation_ttl_seconds is None:
            raise RuntimeError(
                "archive_confirmation_ttl_seconds is not configured; set it in the application config"
            )
        engine = self.open_bank(bank_id)
        authority = ConfirmationAuthority(
            engine.bank_dir,
            ttl_seconds=self._archive_confirmation_ttl_seconds,
        )
        return ArchiveService(engine, authority)

    def open_write_policy(self, bank_id: str) -> WritePolicyService:
        """Wire the M2 write/edge policy service over the selected bank's M1 engine."""

        return WritePolicyService(self.open_bank(bank_id), self._parameters)

    def __enter__(self) -> "App":
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.stop()

    def selfcheck_summary(self) -> dict[str, Any]:
        """Small, side-effect-free startup diagnostic for thin entry shells."""

        return {
            "ok": True,
            "wired_components": [
                "m2_memory_policy.parameters",
                "m3_data_governance.migration",
                "m4_channels_hosts.loopback",
                "m5_platform.artifacts",
            ],
            "endpoint": {
                "host": self._endpoint.host,
                "port_start": self._endpoint.port_start,
                "port_end": self._endpoint.port_end,
            },
            "migration_batch_rows": self._migration.batch_rows,
            "warnings": [diagnostic.to_dict() for diagnostic in self._parameters.alerts],
        }


def create_app(config_path: str | Path) -> App:
    """Build the wired app from external config; fail with component attribution."""

    config = _build(
        "composition.config",
        ("external:app_config",),
        lambda: load_app_config(config_path),
    )
    env_parameters_file = os.environ.get("KNOWU_PARAMETERS_FILE", "").strip()
    effective_parameters_file = Path(env_parameters_file) if env_parameters_file else config.parameters_file
    parameters = _build(
        "m2_memory_policy.parameters",
        ("common.diagnostics", "external:parameters_file"),
        lambda: ParameterStore(effective_parameters_file),
    )
    migration = _build(
        "m3_data_governance.migration",
        ("m2_memory_policy.parameters",),
        lambda: MigrationPlanner(parameters.get_int("storage.migration.batch_rows")),
    )
    endpoint = _build(
        "m4_channels_hosts.loopback",
        ("m2_memory_policy.parameters",),
        lambda: LoopbackEndpoint(
            parameters.get_str("engine.bind_host"),
            parameters.get_int("engine.port.start"),
            parameters.get_int("engine.port.end"),
        ),
    )
    artifacts = _build(
        "m5_platform.artifacts",
        ("common.diagnostics",),
        lambda: ArtifactVerifier(config.data_root),
    )
    storage = _build(
        "m1_memory_core.storage",
        ("m2_memory_policy.parameters", "external:app_config"),
        lambda: _build_storage_runtime(parameters, config),
    )
    return App(
        config=config,
        parameters=parameters,
        migration=migration,
        endpoint=endpoint,
        artifacts=artifacts,
        storage=storage,
        archive_confirmation_ttl_seconds=config.archive_confirmation_ttl_seconds,
    )


def _build_storage_runtime(parameters: ParameterStore, config: AppConfig) -> StorageRuntime:
    settings = BankSettings(
        data_root=config.data_root,
        bank_file_name=config.bank_file_name,
        bank_dir_pattern=config.bank_dir_pattern,
    )
    limits = StorageLimits(
        busy_timeout_ms=parameters.get_int("storage.busy_timeout_ms"),
        write_queue_max=parameters.get_int("storage.write_queue_max"),
        tx_batch_max=parameters.get_int("storage.tx_batch_max"),
        wal_autocheckpoint_pages=parameters.get_int("storage.wal_autocheckpoint_pages"),
        log_segment_max_bytes=parameters.get_int("storage.log.segment_max_bytes"),
        rebuild_batch_events=parameters.get_int("storage.snapshot.rebuild_batch_events"),
        replay_tolerance=parameters.get("edge.snapshot.replay_tolerance"),
    )
    node_limits = NodeLimits(
        title_max_chars=parameters.get_int("node.title.max_chars"),
        body_max_chars=parameters.get_int("node.body.max_chars"),
        reference_text_max_chars=parameters.get_int("node.reference_text.max_chars"),
        scope_max_chars=parameters.get_int("node.scope.max_chars"),
    )
    edge_params = EdgeComposeParams(
        w_cap=parameters.get("edge.w_cap"),
        w_cap_ratio=parameters.get("edge.w_cap_ratio"),
        cap_u=parameters.get("edge.channel_cap.u"),
        cap_a=parameters.get("edge.channel_cap.a"),
        cap_p=parameters.get("edge.channel_cap.p"),
    )
    return StorageRuntime(
        settings=settings,
        storage_limits=limits,
        node_limits=node_limits,
        edge_params=edge_params,
    )
