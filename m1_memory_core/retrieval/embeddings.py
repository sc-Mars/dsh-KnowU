"""Embedding status normalization, bounded inference, circuit and recovery (RR-SEM)."""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Any, Mapping, Sequence

from .models import EmbeddingStatus
from .settings import RetrievalSettings
from .timeout import call_with_timeout

_READY = "ready"
_ABSENT = "absent"
_WARMING = "warming"
_FAILED = "failed"
_STATES = (_ABSENT, _WARMING, _READY, _FAILED)
DEGRADATION_REASONS = (
    "embedding_not_ready",
    "embedding_download_failed",
    "embedding_load_failed",
    "embedding_inference_error",
    "embedding_timeout",
    "embedding_circuit_open",
)


def _optional_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def normalize_embedding_status(raw: Any) -> EmbeddingStatus:
    """Accept the model-layer status object/dict/string and fail closed on unknown shapes."""

    if isinstance(raw, EmbeddingStatus):
        status = raw
        state_raw = status.state
        reason = status.reason_code
        verified = status.verified_files
        total = status.total_files
    elif isinstance(raw, str):
        state_raw = raw
        reason = None
        verified = None
        total = None
    elif isinstance(raw, Mapping):
        state_raw = raw.get("state") or raw.get("status") or raw.get("warmup")
        reason = raw.get("reason_code") or raw.get("reason")
        verified = _optional_int(raw.get("verified_files"))
        total = _optional_int(raw.get("total_files"))
    else:
        state_raw = (
            getattr(raw, "state", None)
            or getattr(raw, "status", None)
            or getattr(raw, "warmup", None)
        )
        reason = getattr(raw, "reason_code", None) or getattr(raw, "reason", None)
        verified = _optional_int(getattr(raw, "verified_files", None))
        total = _optional_int(getattr(raw, "total_files", None))
    state = str(state_raw).strip().lower() if state_raw is not None else ""
    if state not in _STATES:
        return EmbeddingStatus(state=_FAILED, reason_code="embedding_load_failed")
    reason_text = str(reason) if reason else None
    if state == _READY:
        reason_text = None
    return EmbeddingStatus(
        state=state, reason_code=reason_text, verified_files=verified, total_files=total
    )


def degradation_reason(status: EmbeddingStatus) -> str | None:
    if status.state == _READY:
        return None
    if status.state in (_ABSENT, _WARMING):
        return "embedding_not_ready"
    code = (status.reason_code or "").strip()
    if code in DEGRADATION_REASONS:
        return code
    lowered = code.lower()
    if "download" in lowered or "verify" in lowered:
        return "embedding_download_failed"
    if "circuit" in lowered:
        return "embedding_circuit_open"
    if "timeout" in lowered:
        return "embedding_timeout"
    if "infer" in lowered:
        return "embedding_inference_error"
    return "embedding_load_failed"


def _normalize_vector(raw: Any, dim: int) -> list[float] | None:
    if isinstance(raw, Mapping):
        raw = raw.get("embedding") or raw.get("vector")
    if raw is None or isinstance(raw, (str, bytes)):
        return None
    try:
        values = list(raw)
    except TypeError:
        return None
    if len(values) != dim:
        return None
    vector: list[float] = []
    for item in values:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return None
        number = float(item)
        if not math.isfinite(number):
            return None
        vector.append(number)
    norm = math.sqrt(sum(value * value for value in vector))
    if norm <= 0.0:
        return None
    return [value / norm for value in vector]


def cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float | None:
    if len(left) != len(right) or not left:
        return None
    dot = sum(float(a) * float(b) for a, b in zip(left, right))
    norm_left = math.sqrt(sum(float(a) * float(a) for a in left))
    norm_right = math.sqrt(sum(float(b) * float(b) for b in right))
    if norm_left <= 0.0 or norm_right <= 0.0:
        return None
    return dot / (norm_left * norm_right)


class EmbeddingRuntime:
    """Wraps the injected EmbeddingPort: never raises to retrieval, reports degradation."""

    def __init__(self, settings: RetrievalSettings, embedder: Any | None, clock: Any) -> None:
        self._settings = settings
        self._embedder = embedder
        self._clock = clock
        self._failures = 0
        self._open_until: datetime | None = None

    @property
    def configured(self) -> bool:
        return self._embedder is not None

    @property
    def failures(self) -> int:
        return self._failures

    def status(self) -> EmbeddingStatus:
        if self._embedder is None:
            return EmbeddingStatus(state=_ABSENT)
        try:
            raw = self._embedder.status()
        except Exception:  # noqa: BLE001 - model layer failure must degrade, never crash
            return EmbeddingStatus(state=_FAILED, reason_code="embedding_load_failed")
        return normalize_embedding_status(raw)

    def _circuit_open(self) -> bool:
        if self._open_until is None:
            return False
        return self._clock.now() < self._open_until

    def _record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self._settings.embedding_failure_threshold:
            self._open_until = self._clock.now() + timedelta(
                milliseconds=self._settings.embedding_cooldown_ms
            )

    def _record_success(self) -> None:
        self._failures = 0
        self._open_until = None

    def query_vector(self, text: str) -> tuple[list[float] | None, str | None]:
        """Return (normalized query vector, None) or (None, degradation reason code)."""

        if self._embedder is None:
            return None, "embedding_not_ready"
        if self._circuit_open():
            return None, "embedding_circuit_open"
        reason = degradation_reason(self.status())
        if reason is not None:
            return None, reason
        try:
            raw = call_with_timeout(
                lambda: self._embedder.embed_query(text), self._settings.query_timeout_ms
            )
        except TimeoutError:
            self._record_failure()
            return None, "embedding_timeout"
        except Exception:  # noqa: BLE001 - any inference failure degrades
            self._record_failure()
            return None, "embedding_inference_error"
        vector = _normalize_vector(raw, self._settings.model_dim)
        if vector is None:
            self._record_failure()
            return None, "embedding_inference_error"
        self._record_success()
        return vector, None

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]] | None:
        """Best-effort document embedding batch; None means the batch was skipped."""

        if self._embedder is None or self._circuit_open():
            return None
        try:
            raw = call_with_timeout(
                lambda: self._embedder.embed_documents(list(texts)),
                self._settings.embedding_batch_timeout_ms,
            )
        except Exception:  # noqa: BLE001 - backfill never blocks the query path
            return None
        if isinstance(raw, (str, bytes)):
            return None
        items = list(raw)
        if len(items) != len(texts):
            return None
        vectors: list[list[float]] = []
        for item in items:
            vector = _normalize_vector(item, self._settings.model_dim)
            if vector is None:
                return None
            vectors.append(vector)
        return vectors
