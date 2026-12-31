"""Embedding model lifecycle: manifest-driven download, honest state machine and controls.

State: absent -> warming -> ready | failed. ``model_ready`` and health ``warmup``
are always derived from the same state, so ``model_ready=true`` is impossible
unless every manifest file passed size/SHA-256 verification and the injected
loader + inference probe both succeeded.
"""

from __future__ import annotations

import shutil
import threading
import time
from concurrent.futures import Future
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable

from m5_platform.artifacts import ArtifactVerificationError, ArtifactVerifier
from m5_platform.download import (
    DownloadError,
    ModelManifest,
    NoticeResult,
    NoticeStore,
    atomic_write_json,
    build_model_file_urls,
    fetch_file,
    load_model_manifest,
    precheck_disk_space,
    quarantine_extra_files,
    read_json_object,
    utc_now_iso,
)

from .state import (
    STATE_ABSENT,
    STATE_FAILED,
    STATE_READY,
    STATE_WARMING,
    ModelLoadError,
    ModelRuntimePort,
    ModelSettings,
    ModelStatus,
    NullModelRuntime,
    SemanticAvailability,
)

_FAIL_REASON_CODES = frozenset(
    {
        "embedding_not_ready",
        "embedding_download_failed",
        "embedding_load_failed",
        "embedding_inference_error",
        "embedding_timeout",
        "embedding_circuit_open",
    }
)
_STATUS_FILE_NAME = "model-status.json"
_PREFERENCES_FILE_NAME = "preferences.json"


class _RunHandle:
    """Per-attempt run marker so a timed-out worker can never overwrite newer state.

    ``warmup_started`` separates the unbounded-by-warmup-timeout verification/
    download phase from the load+probe warmup phase; ``timeout_requested``
    records that the caller already returned while preparation was still
    running, so the worker arms the warmup timeout when warmup really starts.
    """

    __slots__ = ("cancelled", "epoch", "warmup_started", "warmup_started_at", "timeout_requested", "timer")

    def __init__(self) -> None:
        self.cancelled = threading.Event()
        self.epoch: int | None = None
        self.warmup_started = threading.Event()
        self.warmup_started_at: float | None = None
        self.timeout_requested = False
        self.timer: threading.Timer | None = None


def _model_slug(model_id: str) -> str:
    slug = model_id.replace("/", "__")
    if not slug or slug in (".", "..") or any(character in slug for character in ("\\", ":")):
        raise DownloadError("MODEL_CONFIG_INVALID", f"模型标识无法映射为安全目录名：{model_id!r}")
    return slug


class ModelManager:
    """Owns model download/verification/state and exposes progress, retry and disable controls."""

    def __init__(
        self,
        settings: ModelSettings,
        *,
        runtime: ModelRuntimePort | None = None,
        notice_store: NoticeStore | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        usage_fn: Callable[[Any], Any] | None = None,
        warmup_timeout_ms: int | None = None,
    ) -> None:
        if warmup_timeout_ms is not None and (
            isinstance(warmup_timeout_ms, bool)
            or not isinstance(warmup_timeout_ms, int)
            or warmup_timeout_ms < 1
        ):
            raise ValueError("warmup_timeout_ms 必须是正整数或 None")
        self._settings = settings
        self._policy = settings.policy
        self._runtime: ModelRuntimePort = runtime if runtime is not None else NullModelRuntime()
        self._warmup_timeout_ms = warmup_timeout_ms
        self._listeners: list[Callable[[ModelStatus], None]] = []
        self._epoch = 0
        self._install_root = Path(settings.install_root)
        self._state_dir = (
            Path(settings.state_dir) if settings.state_dir is not None else self._install_root / ".knowu-state"
        )
        self._model_dir = self._install_root / _model_slug(settings.model_id)
        self._quarantine_root = self._install_root / ".knowu-quarantine"
        self._notice_store = notice_store if notice_store is not None else NoticeStore(self._state_dir)
        self._sleep_fn = sleep_fn if sleep_fn is not None else time.sleep
        self._usage_fn = usage_fn if usage_fn is not None else shutil.disk_usage
        self._state_lock = threading.RLock()
        self._run_lock = threading.Lock()
        self._auto_download = self._load_auto_download()
        self._state = STATE_ABSENT
        self._verified_files = 0
        self._bytes_verified = 0
        self._downloaded_bytes = 0
        self._reason_code: str | None = None
        self._reason_message = ""
        self._retryable = False
        self._manifest: ModelManifest | None = None
        self._manifest_error: str | None = None
        try:
            manifest = load_model_manifest(settings.manifest_path)
            self._validate_manifest(manifest)
        except DownloadError as exc:
            self._manifest_error = exc.code
            self._state = STATE_FAILED
            self._reason_code = "model_manifest_invalid"
            self._reason_message = exc.message
            self._retryable = False
            self._total_files = 0
            self._bytes_total = 0
        else:
            self._manifest = manifest
            self._total_files = len(manifest.files)
            self._bytes_total = manifest.total_bytes
        self._updated_at = utc_now_iso()
        if self._manifest is not None:
            self._write_state()

    # ------------------------------------------------------------------ config
    @property
    def settings(self) -> ModelSettings:
        return self._settings

    @property
    def runtime(self) -> ModelRuntimePort:
        """Injected loader/probe runtime (also the inference backend when concrete)."""

        return self._runtime

    @property
    def warmup_timeout_ms(self) -> int | None:
        return self._warmup_timeout_ms

    def add_status_listener(self, listener: Callable[[ModelStatus], None]) -> None:
        """Register a lightweight status observer (e.g. RuntimeStatus bridge)."""

        with self._state_lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def remove_status_listener(self, listener: Callable[[ModelStatus], None]) -> None:
        with self._state_lock:
            try:
                self._listeners.remove(listener)
            except ValueError:
                pass

    @property
    def manifest_path(self) -> Path:
        return Path(self._settings.manifest_path)

    @property
    def state_dir(self) -> Path:
        return self._state_dir

    @property
    def model_dir(self) -> Path:
        return self._model_dir

    def _validate_manifest(self, manifest: ModelManifest) -> None:
        if manifest.model_id != self._settings.model_id:
            raise DownloadError(
                "MODEL_CONFIG_MISMATCH",
                "模型清单 model_id 与配置不一致",
                details={"manifest": manifest.model_id, "configured": self._settings.model_id},
            )
        if manifest.precision != self._settings.precision:
            raise DownloadError(
                "MODEL_CONFIG_MISMATCH",
                "模型清单 precision 与配置不一致",
                details={"manifest": manifest.precision, "configured": self._settings.precision},
            )
        if manifest.dim != self._settings.dim:
            raise DownloadError(
                "MODEL_CONFIG_MISMATCH",
                "模型清单 dim 与配置不一致",
                details={"manifest": manifest.dim, "configured": self._settings.dim},
            )
        if self._settings.revision and manifest.revision != self._settings.revision:
            raise DownloadError(
                "MODEL_CONFIG_MISMATCH",
                "模型清单 revision 与配置不一致",
                details={"manifest": manifest.revision, "configured": self._settings.revision},
            )

    # ------------------------------------------------------------- preferences
    def _preferences_path(self) -> Path:
        return self._state_dir / _PREFERENCES_FILE_NAME

    def _load_auto_download(self) -> bool:
        document = read_json_object(self._preferences_path())
        if document is None:
            return True
        value = document.get("auto_download")
        if isinstance(value, bool):
            return value
        return True

    @property
    def auto_download_enabled(self) -> bool:
        return self._auto_download

    def set_auto_download(self, enabled: bool) -> None:
        """Persist the auto-download control; disabling only affects future automatic runs."""

        self._auto_download = bool(enabled)
        atomic_write_json(
            self._preferences_path(),
            {"schema_version": 1, "auto_download": self._auto_download},
        )

    # -------------------------------------------------------------- status view
    def _status_locked(self) -> ModelStatus:
        warmup = (
            "ready"
            if self._state == STATE_READY
            else "failed"
            if self._state == STATE_FAILED
            else "warming"
        )
        ready = self._state == STATE_READY
        return ModelStatus(
            state=self._state,
            warmup=warmup,
            model_ready=ready,
            model_id=self._settings.model_id,
            revision=self._settings.revision,
            precision=self._settings.precision,
            dim=self._settings.dim,
            verified_files=self._verified_files,
            total_files=self._total_files,
            bytes_verified=self._bytes_verified,
            bytes_total=self._bytes_total,
            downloaded_bytes=self._downloaded_bytes,
            reason_code=self._reason_code,
            reason_message=self._reason_message,
            retryable=self._retryable,
            auto_download=self._auto_download,
            updated_at=self._updated_at,
        )

    def status(self) -> ModelStatus:
        with self._state_lock:
            return self._status_locked()

    def health_fields(self) -> dict[str, Any]:
        """Fields consumed by the engine ``/health`` handler and selfcheck."""

        status = self.status()
        return {
            "warmup": status.warmup,
            "model_ready": status.model_ready,
            "state": status.state,
            "reason_code": status.reason_code,
            "verified_files": status.verified_files,
            "total_files": status.total_files,
        }

    def download_progress(self) -> dict[str, Any]:
        return self.status().to_dict()

    def semantic_availability(self) -> SemanticAvailability:
        """Never raises: retrieval maps state to keyword-only fallback when unusable."""

        status = self.status()
        if status.state == STATE_READY:
            return SemanticAvailability(usable=True, reason_code=None)
        if status.state == STATE_FAILED:
            reason = status.reason_code or ""
            if reason == "warmup_timeout":
                return SemanticAvailability(usable=False, reason_code="embedding_timeout")
            if reason in _FAIL_REASON_CODES:
                return SemanticAvailability(usable=False, reason_code=reason)
            if reason == "disk_space_insufficient":
                return SemanticAvailability(usable=False, reason_code="embedding_download_failed")
            return SemanticAvailability(usable=False, reason_code="embedding_not_ready")
        return SemanticAvailability(usable=False, reason_code="embedding_not_ready")

    def _write_state(self) -> None:
        try:
            document = self.status().to_dict()
            document["state_file"] = _STATUS_FILE_NAME
            atomic_write_json(self._state_dir / _STATUS_FILE_NAME, document)
        except OSError:
            pass
        self._notify()

    def _notify(self) -> None:
        with self._state_lock:
            status = self._status_locked()
            listeners = tuple(self._listeners)
        for listener in listeners:
            try:
                listener(status)
            except Exception:  # noqa: BLE001 - observers must never break the lifecycle
                pass

    # ------------------------------------------------------------------ actions
    def network_exception_notice(self, *, mark_shown: bool = False) -> NoticeResult:
        return self._notice_store.network_exception_notice(mark_shown=mark_shown)

    def show_network_exception_notice(self) -> NoticeResult:
        return self._notice_store.show_network_exception_notice()

    def ensure_ready(self, *, manual: bool | None = None) -> ModelStatus:
        is_manual = bool(manual)
        timeout_ms = self._warmup_timeout_ms
        if timeout_ms is None:
            with self._run_lock:
                return self._ensure_ready_locked(is_manual, _RunHandle())
        run = _RunHandle()
        outcome: dict[str, Any] = {}

        def worker() -> None:
            try:
                with self._run_lock:
                    outcome["status"] = self._ensure_ready_locked(is_manual, run)
            except BaseException as exc:  # noqa: BLE001 - re-raised in the caller
                outcome["error"] = exc

        thread = threading.Thread(target=worker, name="knowu-model-warmup", daemon=True)
        thread.start()
        timeout_s = timedelta(milliseconds=timeout_ms).total_seconds()
        # Phase 1: verification + download. First-time download of the 2.3GB
        # model may legitimately exceed the warmup budget; download requests
        # already have their own bounded connect/read timeouts and retries, so
        # the warmup timeout must not turn an active download into a permanent
        # "failed" state. If preparation exceeds the budget, keep the worker
        # running and arm the warmup timeout when load/probe actually starts.
        prepare_deadline = time.monotonic() + timeout_s
        deferred = False
        while thread.is_alive() and not run.warmup_started.is_set():
            remaining = prepare_deadline - time.monotonic()
            if remaining <= 0:
                with self._state_lock:
                    if not run.warmup_started.is_set():
                        run.timeout_requested = True
                        deferred = True
                break
            run.warmup_started.wait(timeout=min(0.05, remaining))
        if deferred:
            # Truthful snapshot: warmup is still in progress (or already
            # finished); a real failed/ready result will be persisted by the
            # worker. No cancel, no epoch bump, no manual retry required.
            return self.status()
        # Phase 2: load + inference probe. Warmup timeout starts when this phase
        # starts, using the full budget instead of time already spent preparing.
        if thread.is_alive():
            started_at = run.warmup_started_at if run.warmup_started_at is not None else time.monotonic()
            remaining = timeout_s - max(0.0, time.monotonic() - started_at)
            if remaining > 0:
                thread.join(timeout=remaining)
            if thread.is_alive():
                run.cancelled.set()
                return self._expire_warmup(run)
        else:
            thread.join()
        error = outcome.get("error")
        if error is not None:
            raise error
        result = outcome.get("status")
        if isinstance(result, ModelStatus):
            return result
        return self.status()

    def _begin_warmup_phase(self, run: _RunHandle) -> bool:
        """Mark the start of load+probe; arm the deferred warmup timeout if needed."""

        with self._state_lock:
            if not self._run_active_locked(run):
                return False
            run.warmup_started_at = time.monotonic()
            run.warmup_started.set()
            if run.timeout_requested and self._warmup_timeout_ms is not None:
                timer = threading.Timer(
                    self._warmup_timeout_ms / 1000.0,
                    self._expire_deferred_warmup,
                    args=(run,),
                )
                timer.daemon = True
                run.timer = timer
                timer.start()
            return True

    def _expire_deferred_warmup(self, run: _RunHandle) -> None:
        """Timer callback for a warmup that started after the caller timed out during preparation."""

        run.cancelled.set()
        self._expire_warmup(run)

    def _expire_warmup(self, run: _RunHandle) -> ModelStatus:
        with self._state_lock:
            if run.epoch is not None and run.epoch == self._epoch and self._state == STATE_WARMING:
                self._epoch += 1
                return self._fail_locked(
                    "warmup_timeout",
                    "模型预热超时；已降级为关键词检索，可手动重试",
                    retryable=True,
                )
            return self._status_locked()

    def retry(self) -> ModelStatus:
        return self.ensure_ready(manual=True)

    def download_now(self) -> ModelStatus:
        return self.ensure_ready(manual=True)

    def ensure_ready_async(self, *, manual: bool | None = None) -> Future:
        future: Future = Future()
        is_manual = bool(manual)

        def runner() -> None:
            try:
                future.set_result(self.ensure_ready(manual=is_manual))
            except BaseException as exc:  # noqa: BLE001 - propagated through the Future
                future.set_exception(exc)

        thread = threading.Thread(target=runner, name="knowu-model-warmup", daemon=True)
        thread.start()
        return future

    def _fail_locked(self, reason_code: str, message: str, *, retryable: bool) -> ModelStatus:
        self._state = STATE_FAILED
        self._reason_code = reason_code
        self._reason_message = message
        self._retryable = bool(retryable)
        self._updated_at = utc_now_iso()
        self._write_state()
        return self._status_locked()

    def _run_active_locked(self, run: _RunHandle) -> bool:
        return not run.cancelled.is_set() and run.epoch == self._epoch

    def _fail_run_locked(
        self, run: _RunHandle, reason_code: str, message: str, *, retryable: bool
    ) -> ModelStatus:
        if not self._run_active_locked(run):
            return self._status_locked()
        return self._fail_locked(reason_code, message, retryable=retryable)

    def _ensure_ready_locked(self, manual: bool, run: _RunHandle) -> ModelStatus:
        with self._state_lock:
            if run.cancelled.is_set():
                return self._status_locked()
            if self._state == STATE_READY:
                return self._status_locked()
            if not manual and not self._auto_download:
                self._state = STATE_ABSENT if self._manifest is not None else STATE_FAILED
                self._reason_code = "auto_download_disabled"
                self._reason_message = "自动下载已关闭；可手动触发或重试下载"
                self._retryable = False
                self._updated_at = utc_now_iso()
                self._write_state()
                return self._status_locked()
            manifest = self._manifest
            if manifest is None:
                self._state = STATE_FAILED
                self._reason_code = "model_manifest_invalid"
                self._reason_message = "模型清单不可用，无法开始下载"
                self._retryable = False
                self._updated_at = utc_now_iso()
                self._write_state()
                return self._status_locked()
            self._epoch += 1
            run.epoch = self._epoch
            self._state = STATE_WARMING
            self._reason_code = None
            self._reason_message = ""
            self._retryable = False
            self._verified_files = 0
            self._bytes_verified = 0
            self._downloaded_bytes = 0
            self._updated_at = utc_now_iso()
            self._write_state()
        verifier = ArtifactVerifier(self._model_dir)
        verified_paths: set[str] = set()
        verified_files = 0
        bytes_verified = 0
        for spec in manifest.files:
            if not self._run_active(run):
                return self.status()
            try:
                verifier.verify(spec)
            except ArtifactVerificationError:
                continue
            verified_paths.add(spec.relative_path)
            verified_files += 1
            bytes_verified += spec.size
        with self._state_lock:
            if not self._run_active_locked(run):
                return self._status_locked()
            self._verified_files = verified_files
            self._bytes_verified = bytes_verified
            self._updated_at = utc_now_iso()
            self._write_state()
        missing = [spec for spec in manifest.files if spec.relative_path not in verified_paths]
        required = sum(spec.size for spec in missing)
        try:
            precheck_disk_space(self._model_dir, required, self._policy.disk_reserve_bytes, usage_fn=self._usage_fn)
        except DownloadError as exc:
            with self._state_lock:
                return self._fail_run_locked(run, "disk_space_insufficient", exc.message, retryable=True)
        try:
            self._model_dir.mkdir(parents=True, exist_ok=True)
            lock_root = self._state_dir / "locks"
            for spec in manifest.files:
                if spec.relative_path in verified_paths:
                    continue
                with self._state_lock:
                    if not self._run_active_locked(run):
                        return self._status_locked()
                urls = build_model_file_urls(manifest, spec, self._policy.sources)
                outcome = fetch_file(
                    urls,
                    spec,
                    self._model_dir,
                    self._policy,
                    quarantine_root=self._quarantine_root,
                    lock_root=lock_root,
                    sleep_fn=self._sleep_fn,
                )
                with self._state_lock:
                    if not self._run_active_locked(run):
                        return self._status_locked()
                    self._verified_files += 1
                    self._bytes_verified += spec.size
                    self._downloaded_bytes += outcome.downloaded_bytes
                    self._updated_at = utc_now_iso()
                    self._write_state()
        except DownloadError as exc:
            with self._state_lock:
                return self._fail_run_locked(run, "embedding_download_failed", exc.message, retryable=True)
        except (ArtifactVerificationError, OSError) as exc:
            with self._state_lock:
                return self._fail_run_locked(
                    run,
                    "embedding_download_failed",
                    f"模型文件处理失败：{type(exc).__name__}",
                    retryable=True,
                )
        with self._state_lock:
            if not self._run_active_locked(run):
                return self._status_locked()
        try:
            quarantine_extra_files(self._model_dir, manifest.file_paths(), self._quarantine_root)
        except OSError:
            pass
        with self._state_lock:
            if not self._run_active_locked(run):
                return self._status_locked()
        # Verification/download (phase 1) is complete; from here the warmup
        # timeout applies to model load + inference probe only.
        if not self._begin_warmup_phase(run):
            return self.status()
        try:
            self._runtime.load(self._model_dir, manifest)
            with self._state_lock:
                if not self._run_active_locked(run):
                    return self._status_locked()
            self._runtime.probe()
        except Exception as exc:  # noqa: BLE001 - any loader failure must stay failed, never ready
            reason = "embedding_load_failed"
            retryable = True
            if isinstance(exc, ModelLoadError):
                reason = exc.code if exc.code in _FAIL_REASON_CODES else "embedding_load_failed"
                retryable = exc.retryable
                message = exc.message
            else:
                message = f"模型加载或推理探针失败：{type(exc).__name__}"
            with self._state_lock:
                return self._fail_run_locked(run, reason, message, retryable=retryable)
        with self._state_lock:
            if not self._run_active_locked(run):
                return self._status_locked()
            self._state = STATE_READY
            self._verified_files = len(manifest.files)
            self._bytes_verified = manifest.total_bytes
            self._reason_code = None
            self._reason_message = ""
            self._retryable = False
            self._updated_at = utc_now_iso()
            self._write_state()
            return self._status_locked()

    def _run_active(self, run: _RunHandle) -> bool:
        with self._state_lock:
            return self._run_active_locked(run)
