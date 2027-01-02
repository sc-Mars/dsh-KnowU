"""Anchor governance and explicit structural-edge creation (v5.1.2 anchor core).

Scope of this module (T-1826, spec v5.1.0 B.7 / E.2):

* ``AnchorPolicyService`` keeps the one-scene-one-anchor invariant, rejects
  temporary/test workspace paths, records ``anchor_bindings`` rows for the
  ``scene``/``session``/``ide``/``global`` layers, enforces the externally
  configured per-layer limits with the single ``archive_lru`` overflow policy
  (zero deletion, restorable), and emits a warning-only daily threshold audit
  over the whole bank (UTC natural day, all four kinds).
  Programmatic ``session -> scene`` and ``ide -> global`` structural edges are
  maintained with deterministic program evidence and silent degradation /
  later repair.  Trusted host identities (host adapter/profile fingerprint)
  lazily create the canonical ``global`` anchor and one IDE anchor per host
  installation domain; legacy libraries are repaired by the idempotent
  ``reconcile_anchor_bindings`` (bindings/parent edges only, never creates
  anchors).
* ``StructuralEdgeService`` provides the explicit preview -> confirm -> apply
  flow for non-program structural edge creation (evidence required) and a
  programmatic helper for automatic maintenance.  Edges are created through the
  M1 public write port (``EdgeStore.create_structural``); this module never
  writes U/A/P channels or edge snapshots.

All tunable values come from the authoritative ParameterStore (``anchor.*``,
``edge.structural.*``); the service reads them on every call so hot reloads
take effect without code changes.  ``anchor_bindings`` is the mutable lookup
index introduced by migration 0005 and carries no history truth of its own.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import sqlite3
import tempfile
import threading
import unicodedata
import uuid
import weakref
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from common.diagnostics import KnowUError
from m1_memory_core.storage import (
    ANCHOR_TITLES,
    Actor,
    ArchiveAudit,
    EdgeRecord,
    NodeCreate,
    StorageError,
    anchor_id,
    canonical_json,
    normalize_workspace_path,
    parse_rfc3339_utc,
    sha256_hex,
    to_rfc3339_millis,
    ensure_structural_edge_in_tx,
)
from m2_memory_policy.parameters import ParameterStore

ANCHOR_KINDS = ("scene", "session", "ide", "global")
LAYER_KINDS = ("session", "ide", "global")
OVERFLOW_POLICIES = ("archive_lru",)
GLOBAL_ANCHOR_SCOPE_KEY = "global"

_HOST_KIND_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
_HOST_INSTANCE_RE = re.compile(r"^[0-9a-f]{16,64}$")


def normalize_host_identity(host_kind: Any, host_instance: Any) -> tuple[str, str] | None:
    """Validate a trusted host identity (trim/NFC/lowercase + strict formats).

    Missing, partial or malformed identities return ``None``; callers must not
    guess an IDE/global scope from session/workspace/agent data.
    """

    if not isinstance(host_kind, str) or not isinstance(host_instance, str):
        return None
    kind = unicodedata.normalize("NFC", host_kind).strip().lower()
    instance = unicodedata.normalize("NFC", host_instance).strip().lower()
    if not _HOST_KIND_RE.match(kind) or not _HOST_INSTANCE_RE.match(instance):
        return None
    return kind, instance


def host_scope_key(host_kind: Any, host_instance: Any) -> str | None:
    """Return the IDE scope key ``<host_kind>:<host_instance>`` or ``None``."""

    identity = normalize_host_identity(host_kind, host_instance)
    if identity is None:
        return None
    return f"{identity[0]}:{identity[1]}"


_ENGINE_LOCKS: "weakref.WeakKeyDictionary[Any, threading.RLock]" = weakref.WeakKeyDictionary()
_ENGINE_LOCKS_GUARD = threading.Lock()


def _engine_anchor_lock(engine: Any) -> threading.RLock:
    """One process-wide lock per engine shared by all AnchorPolicyService instances.

    The engine is a singleton in the product; sharing the RLock across service
    instances keeps deterministic-ID checks and capacity governance strictly
    serialized inside one process even when a caller builds several services.
    """

    with _ENGINE_LOCKS_GUARD:
        lock = _ENGINE_LOCKS.get(engine)
        if lock is None:
            lock = threading.RLock()
            _ENGINE_LOCKS[engine] = lock
        return lock


class AnchorPolicyError(KnowUError):
    """Stable {code, message, details} error raised by AnchorPolicyService."""

    def __init__(self, code: str, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(code, message, details=details)


class StructuralEdgeError(KnowUError):
    """Stable {code, message, details} error raised by StructuralEdgeService."""

    def __init__(self, code: str, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(code, message, details=details)


# --------------------------------------------------------------------------- paths / scope keys
_PYTEST_SEGMENT_RE = re.compile(r"^(pytest-of-|pytest-|\.pytest_cache$|__pycache__$)")
_TEMP_SEGMENTS = {"tmp", "temp", ".tmp", ".temp"}


def _temp_roots() -> tuple[str, ...]:
    raw = {tempfile.gettempdir()}
    for name in ("TEMP", "TMP", "TMPDIR"):
        value = os.environ.get(name)
        if value:
            raw.add(value)
    if os.name != "nt":
        raw.update({"/tmp", "/var/tmp"})
    roots: set[str] = set()
    for root in raw:
        if not root:
            continue
        try:
            real = os.path.realpath(root)
            roots.add(normalize_workspace_path(real))
        except (OSError, ValueError):
            continue
    return tuple(sorted(roots))


def _under(path: str, root: str) -> bool:
    if path == root:
        return True
    separator = "/" if not root.endswith("/") else ""
    return path.startswith(root + separator)


def is_temporary_or_test_workspace(normalized_path: str) -> bool:
    """Return True for temp roots, pytest segments and obvious placeholder names."""

    if not isinstance(normalized_path, str) or not normalized_path:
        return True
    folded = normalized_path.casefold()
    # POSIX temp prefixes are rejected even when evaluated on Windows so a
    # hand-crafted "/tmp/x" binding can never become an anchor.
    if folded == "/tmp" or folded.startswith("/tmp/"):
        return True
    if folded == "/var/tmp" or folded.startswith("/var/tmp/"):
        return True
    for root in _temp_roots():
        if _under(folded, root.casefold()):
            return True
    for segment in folded.split("/"):
        if not segment:
            continue
        if segment in _TEMP_SEGMENTS:
            return True
        if segment.endswith(".tmp") or segment.endswith(".temp"):
            return True
        if _PYTEST_SEGMENT_RE.match(segment):
            return True
    return False


def normalize_scope_key(kind: str, scope_key: Any) -> str:
    """Normalize a scope key deterministically for one anchor kind."""

    if kind not in ANCHOR_KINDS:
        raise ValueError(f"unknown anchor kind: {kind}")
    if kind == "scene":
        return normalize_workspace_path(scope_key)
    if not isinstance(scope_key, str):
        raise ValueError("scope_key must be a non-empty string")
    text = unicodedata.normalize("NFC", scope_key).strip()
    if not text:
        raise ValueError("scope_key must be a non-empty string")
    return text


def anchor_id_for(kind: str, scope_key: Any) -> str:
    return anchor_id(kind, normalize_scope_key(kind, scope_key))


def program_anchor_bind_evidence(child_anchor_id: str, parent_anchor_id: str) -> list[dict[str, Any]]:
    """Program evidence for automatic anchor structural edges (5738)."""

    return [
        {
            "kind": "event",
            "event_id": f"program:anchor_bind:{child_anchor_id}->{parent_anchor_id}",
        }
    ]


# --------------------------------------------------------------------------- anchor_bindings index
_BINDING_COLUMNS = (
    "anchor_id",
    "anchor_kind",
    "scope_key",
    "parent_anchor_id",
    "last_activated_at",
    "created_at",
)


class AnchorBindingStore:
    """Small access layer for the mutable ``anchor_bindings`` lookup table.

    Migration 0005 defines the table without a dedicated write operation, and
    T-1826 must not edit ``m1_memory_core/storage/**``.  Writes therefore use a
    short-lived SQLite connection with ``BEGIN IMMEDIATE`` (the database stays
    in WAL mode and the engine's busy timeout is honoured); the scene-bind hook
    instead writes through the engine's own transaction connection so binding
    and scene/anchor rows commit atomically.
    """

    def __init__(self, engine: Any) -> None:
        self._engine = engine

    # -- connections -----------------------------------------------------
    def _connect_ro(self) -> sqlite3.Connection:
        path = Path(self._engine.db_path)
        uri = path.resolve().as_uri() + "?mode=ro"
        timeout = self._engine.storage_limits.busy_timeout_ms / 1000.0
        conn = sqlite3.connect(uri, uri=True, timeout=timeout, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {int(self._engine.storage_limits.busy_timeout_ms)}")
        return conn

    def _connect_rw(self) -> sqlite3.Connection:
        timeout = self._engine.storage_limits.busy_timeout_ms / 1000.0
        conn = sqlite3.connect(str(self._engine.db_path), timeout=timeout, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(f"PRAGMA busy_timeout = {int(self._engine.storage_limits.busy_timeout_ms)}")
        return conn

    # -- reads -----------------------------------------------------------
    def get(self, anchor_id_value: str) -> dict[str, Any] | None:
        conn = self._connect_ro()
        try:
            row = conn.execute(
                "SELECT * FROM anchor_bindings WHERE anchor_id = ?", (anchor_id_value,)
            ).fetchone()
        finally:
            conn.close()
        return dict(row) if row is not None else None

    def list(self, *, kind: str | None = None) -> list[dict[str, Any]]:
        conn = self._connect_ro()
        try:
            sql = (
                "SELECT b.*, n.status AS node_status FROM anchor_bindings b"
                " LEFT JOIN nodes n ON n.id = b.anchor_id"
            )
            params: list[Any] = []
            if kind is not None:
                if kind not in ANCHOR_KINDS:
                    raise ValueError(f"unknown anchor kind: {kind}")
                sql += " WHERE b.anchor_kind = ?"
                params.append(kind)
            sql += " ORDER BY b.created_at, b.anchor_id"
            rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
        return [dict(row) for row in rows]

    def count_active(self, kind: str) -> int:
        conn = self._connect_ro()
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM anchor_bindings b JOIN nodes n ON n.id = b.anchor_id"
                " WHERE b.anchor_kind = ? AND n.status = 'active'",
                (kind,),
            ).fetchone()
        finally:
            conn.close()
        return int(row["c"])

    def count_created_between(self, start_iso: str, end_iso: str) -> int:
        """Count anchor nodes actually created in ``[start_iso, end_iso)``.

        The source of truth is ``nodes`` (``anchor:v1:`` prefix, UTC creation
        timestamp), not the derived ``anchor_bindings`` index: a failed binding
        write must never hide a real creation, and reconcile/restore (which keep
        the original ``created_at``) must never be counted as new.
        """

        conn = self._connect_ro()
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM nodes WHERE id GLOB 'anchor:v1:*'"
                " AND created_at >= ? AND created_at < ?",
                (start_iso, end_iso),
            ).fetchone()
        finally:
            conn.close()
        return int(row["c"])

    def count_active_layer_nodes(self, kind: str) -> int:
        """Count active anchor nodes of one layered kind directly from ``nodes``."""

        if kind not in LAYER_KINDS:
            raise ValueError(f"unknown layer kind: {kind}")
        conn = self._connect_ro()
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM nodes WHERE status = 'active' AND id GLOB ?",
                (f"anchor:v1:{kind}:*",),
            ).fetchone()
        finally:
            conn.close()
        return int(row["c"])

    def lru_active(self, kind: str, *, exclude_anchor_id: str | None = None) -> dict[str, Any] | None:
        conn = self._connect_ro()
        try:
            if exclude_anchor_id is None:
                row = conn.execute(
                    "SELECT b.* FROM anchor_bindings b JOIN nodes n ON n.id = b.anchor_id"
                    " WHERE b.anchor_kind = ? AND n.status = 'active'"
                    " ORDER BY b.last_activated_at ASC, b.anchor_id ASC LIMIT 1",
                    (kind,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT b.* FROM anchor_bindings b JOIN nodes n ON n.id = b.anchor_id"
                    " WHERE b.anchor_kind = ? AND n.status = 'active' AND b.anchor_id != ?"
                    " ORDER BY b.last_activated_at ASC, b.anchor_id ASC LIMIT 1",
                    (kind, exclude_anchor_id),
                ).fetchone()
        finally:
            conn.close()
        return dict(row) if row is not None else None

    # -- writes ----------------------------------------------------------
    def upsert(
        self,
        *,
        anchor_id_value: str,
        anchor_kind: str,
        scope_key: str,
        parent_anchor_id: str | None,
        last_activated_at: str,
        created_at: str,
    ) -> dict[str, Any]:
        conn = self._connect_rw()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                _upsert_binding_row(
                    conn,
                    anchor_id_value=anchor_id_value,
                    anchor_kind=anchor_kind,
                    scope_key=scope_key,
                    parent_anchor_id=parent_anchor_id,
                    last_activated_at=last_activated_at,
                    created_at=created_at,
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            row = conn.execute(
                "SELECT * FROM anchor_bindings WHERE anchor_id = ?", (anchor_id_value,)
            ).fetchone()
        finally:
            conn.close()
        return dict(row)


def _upsert_binding_row(
    conn: Any,
    *,
    anchor_id_value: str,
    anchor_kind: str,
    scope_key: str,
    parent_anchor_id: str | None,
    last_activated_at: str,
    created_at: str,
) -> None:
    existing = conn.execute(
        "SELECT anchor_id, scope_key, parent_anchor_id, created_at FROM anchor_bindings WHERE anchor_id = ?",
        (anchor_id_value,),
    ).fetchone()
    if existing is None:
        conn.execute(
            "INSERT INTO anchor_bindings(anchor_id, anchor_kind, scope_key, parent_anchor_id,"
            " last_activated_at, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                anchor_id_value,
                anchor_kind,
                scope_key,
                parent_anchor_id,
                last_activated_at,
                created_at,
            ),
        )
        return
    row = dict(existing)
    if row["scope_key"] != scope_key:
        raise AnchorPolicyError(
            "E_ANCHOR_BINDING_CONFLICT",
            "anchor_bindings scope_key does not match the existing binding",
            details={"anchor_id": anchor_id_value},
        )
    new_parent = (
        parent_anchor_id if parent_anchor_id is not None else row["parent_anchor_id"]
    )
    conn.execute(
        "UPDATE anchor_bindings SET last_activated_at = ?, parent_anchor_id = ? WHERE anchor_id = ?",
        (last_activated_at, new_parent, anchor_id_value),
    )


# --------------------------------------------------------------------------- audit
class AnchorAuditLog:
    """Append-only JSONL audit/alert sink (tokens and secrets are never written)."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        return self._path

    def append(self, record: Mapping[str, Any]) -> bool:
        line = json.dumps(dict(record), ensure_ascii=False, sort_keys=True) + "\n"
        with self._lock:
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with open(self._path, "a", encoding="utf-8", newline="\n") as handle:
                    handle.write(line)
                    handle.flush()
                    os.fsync(handle.fileno())
                return True
            except OSError:
                # Audit/alert persistence must never break retrieval/injection.
                return False

    def read(self) -> list[dict[str, Any]]:
        with self._lock:
            try:
                raw = self._path.read_text(encoding="utf-8")
            except OSError:
                return []
        records: list[dict[str, Any]] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                records.append(value)
        return records


# --------------------------------------------------------------------------- anchor policy service
def _norm_corr_text(value: str) -> str:
    return value.strip()


class AnchorPolicyService:
    """Anchor generation guard-rails and layered anchor governance (5715/5738)."""

    def __init__(
        self,
        engine: Any,
        *,
        parameters: Any | None = None,
        audit: AnchorAuditLog | None = None,
        edge_writer: Callable[..., Any] | None = None,
    ) -> None:
        self._engine = engine
        self._parameters = parameters
        self._bindings = AnchorBindingStore(engine)
        self._audit = audit or AnchorAuditLog(Path(engine.bank_dir) / "logs" / "anchor-policy-audit.jsonl")
        self._edge_writer = edge_writer
        self._lock = _engine_anchor_lock(engine)
        self._legacy_overflow_warned = False
        # Layers where a newly created anchor could not yet be brought back to
        # its cap because an archive failed; the next ensure retries eviction.
        self._pending_evictions: set[str] = set()

    # ------------------------------------------------------------- parameters
    def _params(self) -> Any:
        if self._parameters is None:
            self._parameters = ParameterStore()
        return self._parameters

    def _layer_limit(self, kind: str) -> int:
        key = {
            "session": "anchor.max_per_session",
            "ide": "anchor.max_per_ide",
            "global": "anchor.max_per_global",
        }[kind]
        return self._param_int(key)

    def _rate_limit(self) -> int:
        return self._param_int("anchor.create_rate_per_day")

    def _overflow_policy(self) -> str:
        value = self._param_str("anchor.overflow_policy")
        if value == "reject_new":
            # Legacy explicit configuration is mapped to archive_lru in memory
            # (never hard-reject); persistent rewrite is owned by SettingsService.
            # Record one warning per service instance so hot paths stay quiet.
            if not self._legacy_overflow_warned:
                self._legacy_overflow_warned = True
                self._record(
                    "anchor_overflow_policy_legacy_mapped",
                    "warning",
                    {"configured": value, "effective": "archive_lru", "policy": "archive_lru"},
                )
            return "archive_lru"
        if value not in OVERFLOW_POLICIES:
            raise AnchorPolicyError(
                "E_ANCHOR_POLICY_INVALID",
                "unsupported anchor.overflow_policy",
                details={"value": value, "allowed": list(OVERFLOW_POLICIES)},
            )
        return value

    def _auto_maintain_enabled(self) -> bool:
        return self._param_bool("edge.structural.auto_maintain_enabled")

    def _host_auto_create_enabled(self) -> bool:
        return self._param_bool("anchor.host_auto_create_enabled")

    def _param_int(self, key: str) -> int:
        try:
            return int(self._params().get_int(key))
        except AnchorPolicyError:
            raise
        except Exception as exc:  # noqa: BLE001 - structured policy boundary
            raise AnchorPolicyError(
                "E_ANCHOR_POLICY_UNAVAILABLE",
                f"parameter {key} is unavailable",
                details={"key": key, "reason": type(exc).__name__},
            ) from exc

    def _param_str(self, key: str) -> str:
        try:
            return str(self._params().get_str(key))
        except AnchorPolicyError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise AnchorPolicyError(
                "E_ANCHOR_POLICY_UNAVAILABLE",
                f"parameter {key} is unavailable",
                details={"key": key, "reason": type(exc).__name__},
            ) from exc

    def _param_bool(self, key: str) -> bool:
        try:
            return bool(self._params().get_bool(key))
        except AnchorPolicyError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise AnchorPolicyError(
                "E_ANCHOR_POLICY_UNAVAILABLE",
                f"parameter {key} is unavailable",
                details={"key": key, "reason": type(exc).__name__},
            ) from exc

    # ------------------------------------------------------------- helpers
    def now_iso(self) -> str:
        return self._engine.now_rfc3339()

    def _context(self, actor: Actor | None, operation_id: str | None) -> Any:
        chosen = actor or Actor("program", "program:anchor-policy")
        return self._engine.issue_context(
            operation_id=operation_id or self._engine.id_factory.new("op"),
            actor=chosen,
        )

    def _record(self, kind: str, severity: str, details: Mapping[str, Any]) -> bool:
        return self._audit.append(
            {
                "ts": self.now_iso(),
                "kind": kind,
                "severity": severity,
                "details": dict(details),
            }
        )

    def _degraded(self, kind: str, exc: Exception, **extra: Any) -> None:
        self._record(
            kind,
            "warning",
            {
                "reason": type(exc).__name__,
                "error_code": getattr(exc, "code", None),
                "message": str(exc)[:400],
                **extra,
            },
        )

    def _day_bounds(self, now_iso: str) -> tuple[str, str]:
        moment = parse_rfc3339_utc(now_iso)
        start = moment.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        return to_rfc3339_millis(start), to_rfc3339_millis(end)

    def _warn_if_daily_threshold_exceeded(
        self,
        *,
        now_iso: str,
        kind: str,
        scope_key: str,
        anchor_id_value: str,
        warnings: list[dict[str, Any]],
    ) -> None:
        """Append a warning audit when today's bank-wide creation count exceeds the threshold.

        Called only after an anchor node was actually created (``created=True``).
        The threshold never blocks, rolls back or raises; bookkeeping failures
        only degrade to a warning.
        """

        try:
            limit = self._rate_limit()
            start, end = self._day_bounds(now_iso)
            used = self._bindings.count_created_between(start, end)
        except Exception as exc:  # noqa: BLE001 - alerting must never break creation
            self._degraded(
                "anchor_threshold_degraded",
                exc,
                anchor_kind=kind,
                anchor_id=anchor_id_value,
            )
            warnings.append(
                {
                    "code": "anchor_threshold_degraded",
                    "reason": type(exc).__name__,
                    "error_code": getattr(exc, "code", None),
                }
            )
            return
        if used <= limit:
            return
        details = {
            "limit_key": "anchor.create_rate_per_day",
            "limit": limit,
            "used_today": used,
            "day_start": start,
            "day_end": end,
            "anchor_kind": kind,
            "anchor_id": anchor_id_value,
            "scope_key": scope_key,
            "created": True,
            "warned": True,
        }
        recorded = self._record("anchor_create_threshold_warning", "warning", details)
        warnings.append(
            {
                "code": "anchor_create_threshold_warning",
                "limit": limit,
                "used_today": used,
                "anchor_kind": kind,
                "anchor_id": anchor_id_value,
                "audit_written": bool(recorded),
            }
        )

    # ------------------------------------------------------------- public queries
    def get_binding(self, anchor_id_value: str) -> dict[str, Any] | None:
        return self._bindings.get(anchor_id_value)

    def list_bindings(self, *, kind: str | None = None) -> list[dict[str, Any]]:
        return self._bindings.list(kind=kind)

    def count_anchors(self, kind: str, *, active_only: bool = True) -> int:
        if kind not in ANCHOR_KINDS:
            raise ValueError(f"unknown anchor kind: {kind}")
        if active_only:
            return self._bindings.count_active(kind)
        return sum(1 for item in self._bindings.list(kind=kind))

    def audit_records(self) -> list[dict[str, Any]]:
        return self._audit.read()

    def anchor_id_for(self, kind: str, scope_key: Any) -> str:
        return anchor_id_for(kind, scope_key)

    def scene_anchor_for(self, workspace_path: str) -> str | None:
        try:
            normalized = normalize_workspace_path(workspace_path)
        except ValueError:
            return None
        scene = self._engine.scenes.get_by_workspace_path(normalized)
        return None if scene is None else scene.scene_anchor_id

    # ------------------------------------------------------------- scene anchors
    def ensure_scene_anchor(
        self,
        workspace_path: str,
        *,
        actor: Actor | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """Ensure the deterministic scene anchor and its binding for one workspace.

        Temporary/test paths are skipped without creating rows (5715).
        """

        try:
            normalized = normalize_workspace_path(workspace_path)
        except (TypeError, ValueError) as exc:
            raise AnchorPolicyError(
                "E_ANCHOR_INVALID_PATH",
                "workspace path must be an absolute path",
                details={"workspace_path": str(workspace_path)[:400]},
            ) from exc
        if is_temporary_or_test_workspace(normalized):
            return {
                "ok": True,
                "anchor_kind": "scene",
                "created": False,
                "reused": False,
                "restored": False,
                "skipped": True,
                "skip_reason": "temp_test_path",
                "workspace_path": normalized,
                "anchor_id": None,
                "scene_id": None,
            }

        with self._lock:
            now_iso = self.now_iso()
            scene = self._engine.scenes.get_by_workspace_path(normalized)
            if scene is not None:
                anchor_id_value = scene.scene_anchor_id
                node = self._engine.nodes.get(anchor_id_value)
                if node is None:
                    raise AnchorPolicyError(
                        "E_ANCHOR_NODE_MISSING",
                        "scene anchor node is missing for an existing scene",
                        details={"scene_id": scene.scene_id, "anchor_id": anchor_id_value},
                    )
                restored = False
                if node.status == "rejected":
                    raise AnchorPolicyError(
                        "E_ANCHOR_STATUS_CONFLICT",
                        "rejected anchor cannot be reused",
                        details={"anchor_id": anchor_id_value},
                    )
                if node.status == "archived":
                    self._restore_node(anchor_id_value, actor=actor)
                    restored = True
                    node = self._engine.nodes.get(anchor_id_value) or node
                binding_written, warnings = self._write_binding_safely(
                    anchor_id_value=anchor_id_value,
                    anchor_kind="scene",
                    scope_key=normalized,
                    parent_anchor_id=None,
                    last_activated_at=now_iso,
                    created_at=node.created_at,
                    warnings=[],
                )
                return {
                    "ok": True,
                    "anchor_kind": "scene",
                    "created": False,
                    "reused": True,
                    "restored": restored,
                    "skipped": False,
                    "anchor_id": anchor_id_value,
                    "scene_id": scene.scene_id,
                    "workspace_path": normalized,
                    "anchor_status": "active",
                    "binding_written": binding_written,
                    "degraded": bool(warnings),
                    "warnings": warnings,
                }

            # New scene + anchor: the daily threshold is warning-only and is
            # evaluated after the node actually committed (never blocks).
            prospective_id = anchor_id_for("scene", normalized)
            anchor_existed = self._engine.nodes.get(prospective_id) is not None
            ctx = self._context(actor, operation_id)
            scene = self._engine.scenes.bind_workspace(normalized, ctx)
            anchor_id_value = scene.scene_anchor_id
            node = self._engine.nodes.get(anchor_id_value)
            created_at = node.created_at if node is not None else now_iso
            created = node is not None and not anchor_existed
            warnings: list[dict[str, Any]] = []
            binding_written, warnings = self._write_binding_safely(
                anchor_id_value=anchor_id_value,
                anchor_kind="scene",
                scope_key=normalized,
                parent_anchor_id=None,
                last_activated_at=now_iso,
                created_at=created_at,
                warnings=warnings,
            )
            if created:
                self._record(
                    "anchor_created",
                    "info",
                    {
                        "anchor_kind": "scene",
                        "anchor_id": anchor_id_value,
                        "scene_id": scene.scene_id,
                        "scope_key": normalized,
                    },
                )
                self._warn_if_daily_threshold_exceeded(
                    now_iso=created_at,
                    kind="scene",
                    scope_key=normalized,
                    anchor_id_value=anchor_id_value,
                    warnings=warnings,
                )
            return {
                "ok": True,
                "anchor_kind": "scene",
                "created": created,
                "reused": not created,
                "restored": False,
                "skipped": False,
                "anchor_id": anchor_id_value,
                "scene_id": scene.scene_id,
                "workspace_path": normalized,
                "anchor_status": "active",
                "binding_written": binding_written,
                "degraded": bool(warnings),
                "warnings": warnings,
            }

    def _restore_node(self, node_id: str, *, actor: Actor | None) -> None:
        ctx = self._context(actor, None)
        self._engine.nodes.restore(node_id, ctx)

    def _write_binding_safely(
        self,
        *,
        anchor_id_value: str,
        anchor_kind: str,
        scope_key: str,
        parent_anchor_id: str | None,
        last_activated_at: str,
        created_at: str,
        warnings: list[dict[str, Any]],
    ) -> tuple[bool, list[dict[str, Any]]]:
        try:
            self._write_binding(
                anchor_id_value=anchor_id_value,
                anchor_kind=anchor_kind,
                scope_key=scope_key,
                parent_anchor_id=parent_anchor_id,
                last_activated_at=last_activated_at,
                created_at=created_at,
            )
            return True, warnings
        except Exception as exc:  # noqa: BLE001 - anchor_bindings is a derived index
            warning = {
                "code": "anchor_binding_degraded",
                "reason": type(exc).__name__,
                "error_code": getattr(exc, "code", None),
                "message": str(exc)[:400],
            }
            warnings.append(warning)
            self._degraded(
                "anchor_binding_degraded",
                exc,
                anchor_kind=anchor_kind,
                anchor_id=anchor_id_value,
                scope_key=scope_key,
            )
            return False, warnings

    def _write_binding(self, **kwargs: Any) -> dict[str, Any]:
        """Single write point for anchor_bindings (overridable in fault tests)."""

        return self._bindings.upsert(**kwargs)

    # ------------------------------------------------------------- layered anchors
    def ensure_layer_anchor(
        self,
        kind: str,
        scope_key: Any,
        *,
        parent_anchor_id: str | None = None,
        scene_id: str | None = None,
        actor: Actor | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """Ensure one ``session``/``ide``/``global`` anchor plus binding/parent edge.

        Creation order is "insert node first, then archive": the new anchor is
        committed before any LRU eviction, so a failed archive never loses the
        replacement and never rejects the new anchor (zero-delete ``archive_lru``
        only).  Reuse/restore keep the original ``created_at`` and never count
        as new creations or trigger default-lowering cleanup.
        """

        if kind not in LAYER_KINDS:
            raise ValueError("layer kind must be session, ide or global")
        if kind == "global":
            # Canonical global scope is a constant; a caller supplied automatic
            # key is ignored (never creates a second automatic global anchor).
            normalized = GLOBAL_ANCHOR_SCOPE_KEY
            parent_anchor_id = None
        else:
            try:
                normalized = normalize_scope_key(kind, scope_key)
            except ValueError as exc:
                raise AnchorPolicyError(
                    "E_ANCHOR_INVALID_SCOPE",
                    str(exc),
                    details={"anchor_kind": kind},
                ) from exc
        anchor_id_value = anchor_id(kind, normalized)

        with self._lock:
            now_iso = self.now_iso()
            node = self._engine.nodes.get(anchor_id_value)
            binding = self._bindings.get(anchor_id_value)
            if node is not None:
                if node.status == "rejected":
                    raise AnchorPolicyError(
                        "E_ANCHOR_STATUS_CONFLICT",
                        "rejected anchor cannot be reused",
                        details={"anchor_id": anchor_id_value},
                    )
                restored = False
                if node.status == "archived":
                    self._restore_node(anchor_id_value, actor=actor)
                    restored = True
                    node = self._engine.nodes.get(anchor_id_value) or node
                created_at = binding["created_at"] if binding is not None else node.created_at
                warnings: list[dict[str, Any]] = []
                binding_written, warnings = self._write_binding_safely(
                    anchor_id_value=anchor_id_value,
                    anchor_kind=kind,
                    scope_key=normalized,
                    parent_anchor_id=parent_anchor_id,
                    last_activated_at=now_iso,
                    created_at=created_at,
                    warnings=warnings,
                )
                effective_parent = parent_anchor_id
                if effective_parent is None and binding is not None:
                    effective_parent = binding.get("parent_anchor_id")
                edge_info = self._ensure_parent_edge_safely(
                    child_id=anchor_id_value,
                    parent_id=effective_parent,
                    operation_id=operation_id,
                    warnings=warnings,
                )
                if restored:
                    self._record(
                        "anchor_restored",
                        "info",
                        {"anchor_kind": kind, "anchor_id": anchor_id_value, "scope_key": normalized},
                    )
                evicted: list[str] = []
                if kind in self._pending_evictions:
                    # Retry a previously failed eviction.  This is only armed by
                    # an actual archive failure, never by lowering a default, so
                    # a plain reuse after a default change archives nothing.
                    limit = self._layer_limit(kind)
                    self._overflow_policy()
                    evicted, _capacity_failed = self._enforce_layer_capacity(
                        kind=kind,
                        limit=limit,
                        exclude_anchor_id=anchor_id_value,
                        warnings=warnings,
                    )
                return {
                    "ok": True,
                    "anchor_kind": kind,
                    "created": False,
                    "reused": True,
                    "restored": restored,
                    "skipped": False,
                    "anchor_id": anchor_id_value,
                    "scope_key": normalized,
                    "parent_anchor_id": effective_parent,
                    "anchor_status": "active",
                    "evicted_anchor_id": evicted[-1] if evicted else None,
                    "evicted_anchor_ids": evicted,
                    "binding_written": binding_written,
                    **edge_info,
                    "degraded": bool(warnings),
                    "warnings": warnings,
                }

            # New layered anchor: read hot parameters first, then insert the
            # node, and only afterwards enforce the layer cap (archive_lru).
            limit = self._layer_limit(kind)
            self._overflow_policy()
            if kind in ("ide", "global") and not self._host_auto_create_enabled():
                # Single hot kill switch: stops new IDE/global anchors only;
                # existing anchors are untouched and session/scene still work.
                return {
                    "ok": True,
                    "anchor_kind": kind,
                    "created": False,
                    "reused": False,
                    "restored": False,
                    "skipped": True,
                    "skip_reason": "host_auto_create_disabled",
                    "anchor_id": None,
                    "scope_key": normalized,
                    "parent_anchor_id": parent_anchor_id,
                    "anchor_status": None,
                    "binding_written": False,
                    "degraded": False,
                    "warnings": [],
                }

            ctx = self._context(actor, operation_id)
            node_create = NodeCreate(
                title=ANCHOR_TITLES[kind],
                body=canonical_json(
                    {
                        "kind": kind,
                        "scope_key": normalized,
                        "parent_anchor_id": parent_anchor_id,
                    }
                ),
                source_kind="system",
                source_refs=(
                    {"kind": "uri", "uri": f"knowu-anchor:{kind}:{normalized}"},
                ),
                evidence=(
                    {"kind": "observation", "note": f"{kind} 锚点由 AnchorPolicyService 创建"},
                ),
                scene_id=scene_id,
                id=anchor_id_value,
                type=None,
            )
            try:
                inserted = self._engine.nodes.insert(node_create, ctx)
            except StorageError as exc:
                if getattr(exc, "code", None) == "E_NODE_ALREADY_EXISTS":
                    # Lost a race with another creator: reuse and repair, never
                    # evict anything (the winner owns capacity governance).
                    return self.ensure_layer_anchor(
                        kind,
                        scope_key,
                        parent_anchor_id=parent_anchor_id,
                        scene_id=scene_id,
                        actor=actor,
                        operation_id=operation_id,
                    )
                self._degraded("anchor_create_failed", exc, anchor_kind=kind, anchor_id=anchor_id_value)
                raise AnchorPolicyError(
                    "E_ANCHOR_CREATE_FAILED",
                    "anchor node creation failed",
                    details={"anchor_kind": kind, "engine_code": getattr(exc, "code", None)},
                ) from exc

            created_at = getattr(inserted, "created_at", None) or now_iso
            warnings = []
            evicted, capacity_failed = self._enforce_layer_capacity(
                kind=kind,
                limit=limit,
                exclude_anchor_id=anchor_id_value,
                warnings=warnings,
            )
            binding_written, warnings = self._write_binding_safely(
                anchor_id_value=anchor_id_value,
                anchor_kind=kind,
                scope_key=normalized,
                parent_anchor_id=parent_anchor_id,
                last_activated_at=now_iso,
                created_at=created_at,
                warnings=warnings,
            )
            edge_info = self._ensure_parent_edge_safely(
                child_id=anchor_id_value,
                parent_id=parent_anchor_id,
                operation_id=operation_id,
                warnings=warnings,
            )
            self._record(
                "anchor_created",
                "info",
                {
                    "anchor_kind": kind,
                    "anchor_id": anchor_id_value,
                    "scope_key": normalized,
                    "parent_anchor_id": parent_anchor_id,
                    "limit": limit,
                    "evicted_anchor_ids": evicted,
                },
            )
            self._warn_if_daily_threshold_exceeded(
                now_iso=created_at,
                kind=kind,
                scope_key=normalized,
                anchor_id_value=anchor_id_value,
                warnings=warnings,
            )
            return {
                "ok": True,
                "anchor_kind": kind,
                "created": True,
                "reused": False,
                "restored": False,
                "skipped": False,
                "anchor_id": anchor_id_value,
                "scope_key": normalized,
                "parent_anchor_id": parent_anchor_id,
                "anchor_status": "active",
                "evicted_anchor_id": evicted[-1] if evicted else None,
                "evicted_anchor_ids": evicted,
                "capacity_degraded": capacity_failed,
                "binding_written": binding_written,
                **edge_info,
                "degraded": bool(warnings),
                "warnings": warnings,
            }

    def _enforce_layer_capacity(
        self,
        *,
        kind: str,
        limit: int,
        exclude_anchor_id: str,
        warnings: list[dict[str, Any]],
    ) -> tuple[list[str], bool]:
        """Archive LRU active anchors of one layer until ``active <= limit``.

        Never raises: a read/archive failure records ``anchor_evict_failed``,
        stops further eviction and leaves the new anchor in place; the layer is
        remembered so the next ensure retries eviction.
        """

        evicted: list[str] = []
        failed = False
        active_count: int | None = None
        try:
            active_count = self._bindings.count_active_layer_nodes(kind)
            while active_count > limit:
                victim = self._bindings.lru_active(kind, exclude_anchor_id=exclude_anchor_id)
                if victim is None:
                    break
                victim_id = victim["anchor_id"]
                try:
                    self._archive_lru_victim(
                        victim_id, kind=kind, limit=limit, active_count=active_count
                    )
                except Exception as exc:  # noqa: BLE001 - degrade, never raise
                    engine_code = (getattr(exc, "details", None) or {}).get("engine_code")
                    self._degraded(
                        "anchor_evict_failed",
                        exc,
                        anchor_kind=kind,
                        anchor_id=exclude_anchor_id,
                        archived_anchor_id=victim_id,
                        engine_code=engine_code,
                    )
                    warnings.append(
                        {
                            "code": "anchor_evict_failed",
                            "anchor_kind": kind,
                            "anchor_id": exclude_anchor_id,
                            "victim_anchor_id": victim_id,
                            "limit": limit,
                            "reason": type(exc).__name__,
                            "error_code": engine_code or getattr(exc, "code", None),
                            "message": str(exc)[:400],
                        }
                    )
                    failed = True
                    break
                evicted.append(victim_id)
                active_count -= 1
        except Exception as exc:  # noqa: BLE001 - capacity bookkeeping never blocks creation
            self._degraded(
                "anchor_evict_failed",
                exc,
                anchor_kind=kind,
                anchor_id=exclude_anchor_id,
            )
            warnings.append(
                {
                    "code": "anchor_evict_failed",
                    "anchor_kind": kind,
                    "anchor_id": exclude_anchor_id,
                    "victim_anchor_id": None,
                    "limit": limit,
                    "reason": type(exc).__name__,
                    "error_code": getattr(exc, "code", None),
                    "message": str(exc)[:400],
                }
            )
            failed = True
        if failed:
            self._pending_evictions.add(kind)
        elif active_count is not None and active_count <= limit and kind in self._pending_evictions:
            self._pending_evictions.discard(kind)
        return evicted, failed

    def _archive_lru_victim(self, victim_id: str, *, kind: str, limit: int, active_count: int) -> str:
        ctx = self._context(Actor("migration", "program:anchor-policy"), None)
        audit = ArchiveAudit(
            batch_id=ctx.batch_id or ctx.operation_id,
            operation_id=ctx.operation_id,
            reason_code="anchor_overflow_archive_lru",
        )
        try:
            self._engine.nodes.archive(victim_id, ctx, audit)
        except Exception as exc:  # noqa: BLE001 - structured policy error
            raise AnchorPolicyError(
                "E_ANCHOR_EVICT_FAILED",
                "archive_lru could not archive the least-recently-activated anchor",
                details={
                    "anchor_kind": kind,
                    "victim_anchor_id": victim_id,
                    "engine_code": getattr(exc, "code", None),
                    "reason": type(exc).__name__,
                },
            ) from exc
        self._record(
            "anchor_archived_lru",
            "warning",
            {
                "anchor_kind": kind,
                "archived_anchor_id": victim_id,
                "limit_key": f"anchor.max_per_{kind}",
                "limit": limit,
                "active_count_before": active_count,
                "policy": "archive_lru",
                "rows_deleted": 0,
                "recoverable": True,
            },
        )
        return victim_id

    def ensure_session_anchor(
        self,
        session_key: Any,
        *,
        workspace_path: str | None = None,
        scene_id: str | None = None,
        actor: Actor | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """Ensure a session anchor and its automatic ``session -> scene`` structural edge."""

        scene_anchor: str | None = None
        resolved_scene_id = scene_id
        scene_result: dict[str, Any] | None = None
        if scene_id is not None:
            scene = self._engine.scenes.get(scene_id)
            if scene is None:
                raise AnchorPolicyError(
                    "E_SCENE_NOT_FOUND", "scene does not exist", details={"scene_id": scene_id}
                )
            scene_anchor = scene.scene_anchor_id
        elif workspace_path is not None:
            scene_result = self.ensure_scene_anchor(workspace_path, actor=actor, operation_id=operation_id)
            if scene_result.get("skipped"):
                result = dict(scene_result)
                result.update(
                    {
                        "anchor_kind": "session",
                        "anchor_id": None,
                        "session_key": _norm_corr_text(str(session_key)),
                    }
                )
                return result
            scene_anchor = scene_result["anchor_id"]
            resolved_scene_id = scene_result["scene_id"]
        else:
            raise AnchorPolicyError(
                "E_ANCHOR_PARENT_REQUIRED",
                "session anchor requires workspace_path or scene_id to resolve its scene anchor",
            )
        result = self.ensure_layer_anchor(
            "session",
            session_key,
            parent_anchor_id=scene_anchor,
            scene_id=resolved_scene_id,
            actor=actor,
            operation_id=operation_id,
        )
        if scene_result is not None:
            result["scene"] = {
                "created": bool(scene_result.get("created")),
                "reused": bool(scene_result.get("reused")),
                "scene_id": scene_result.get("scene_id"),
                "anchor_id": scene_result.get("anchor_id"),
            }
        return result

    def ensure_ide_anchor(
        self,
        ide_key: Any,
        *,
        parent_anchor_id: str | None = None,
        scene_id: str | None = None,
        actor: Actor | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        return self.ensure_layer_anchor(
            "ide",
            ide_key,
            parent_anchor_id=parent_anchor_id,
            scene_id=scene_id,
            actor=actor,
            operation_id=operation_id,
        )

    def ensure_global_anchor(
        self,
        scope_key: Any = GLOBAL_ANCHOR_SCOPE_KEY,
        *,
        parent_anchor_id: str | None = None,
        scene_id: str | None = None,
        actor: Actor | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """Ensure the one canonical ``global`` anchor (scope key is a constant).

        A caller supplied automatic key is ignored; legacy non-canonical global
        anchors are left untouched (never merged or deleted).
        """

        return self.ensure_layer_anchor(
            "global",
            GLOBAL_ANCHOR_SCOPE_KEY,
            parent_anchor_id=None,
            scene_id=scene_id,
            actor=actor,
            operation_id=operation_id,
        )

    def safe_ensure_host_anchors(
        self,
        host_kind: Any = None,
        host_instance: Any = None,
        *,
        scene_id: str | None = None,
        actor: Actor | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """Best-effort automatic creation of host-layer anchors (global then IDE).

        Only a trusted caller host identity (normalized ``host_kind`` +
        ``host_instance`` from the authenticated caller context) triggers it.
        Missing/partial/malformed identity, the hot kill switch, or an
        unresolved scene skip quietly (no guessing from session/workspace/agent).
        A global failure skips the IDE anchor for this call.  Never raises and
        never blocks retrieval/injection.
        """

        result: dict[str, Any] = {
            "ok": True,
            "anchor_kind": "host",
            "host_kind": None,
            "host_instance": None,
            "host_scope_key": None,
            "created": False,
            "skipped": False,
            "skip_reason": None,
            "global": None,
            "ide": None,
            "degraded": False,
            "warnings": [],
            "error": None,
        }
        try:
            kind_provided = host_kind not in (None, "")
            instance_provided = host_instance not in (None, "")
            identity = normalize_host_identity(host_kind, host_instance)
            if identity is None:
                result["skipped"] = True
                if not kind_provided and not instance_provided:
                    result["skip_reason"] = "no_host_identity"
                else:
                    result["skip_reason"] = "invalid_host_identity"
                    self._record(
                        "anchor_host_skipped",
                        "warning",
                        {
                            "reason": "invalid_host_identity",
                            "host_kind_present": bool(kind_provided),
                            "host_instance_present": bool(instance_provided),
                        },
                    )
                return result
            kind, instance = identity
            scope_key = f"{kind}:{instance}"
            result["host_kind"] = kind
            result["host_instance"] = instance
            result["host_scope_key"] = scope_key
            if not self._host_auto_create_enabled():
                result["skipped"] = True
                result["skip_reason"] = "host_auto_create_disabled"
                return result
            if not isinstance(scene_id, str) or not scene_id.strip():
                result["skipped"] = True
                result["skip_reason"] = "scene_not_resolved"
                return result
            if self._engine.scenes.get(scene_id) is None:
                result["skipped"] = True
                result["skip_reason"] = "scene_not_resolved"
                return result
            try:
                # The host anchors are attached to the triggering scene so the
                # scene-scoped memory_status view counts all four anchor kinds
                # (anchor_count) while keeping card_count+anchor_count=active_total.
                global_result = self.ensure_global_anchor(
                    scene_id=scene_id, actor=actor, operation_id=operation_id
                )
            except Exception as exc:  # noqa: BLE001 - host layers degrade silently
                self._degraded(
                    "anchor_ensure_degraded",
                    exc,
                    anchor_kind="global",
                    host_scope_key=scope_key,
                )
                result.update(
                    {
                        "ok": False,
                        "created": False,
                        "skipped": True,
                        "skip_reason": "global_ensure_failed",
                        "degraded": True,
                        "error": {
                            "code": getattr(exc, "code", None) or type(exc).__name__,
                            "message": str(exc)[:400],
                        },
                    }
                )
                return result
            result["global"] = global_result
            global_id = global_result.get("anchor_id")
            if not isinstance(global_id, str) or not global_id:
                result.update(
                    {
                        "ok": False,
                        "created": bool(global_result.get("created")),
                        "skipped": True,
                        "skip_reason": global_result.get("skip_reason") or "global_unavailable",
                        "degraded": bool(global_result.get("degraded")) or bool(global_result.get("skipped")),
                        "warnings": list(global_result.get("warnings") or []),
                    }
                )
                return result
            try:
                ide_result = self.ensure_layer_anchor(
                    "ide",
                    scope_key,
                    parent_anchor_id=global_id,
                    scene_id=scene_id,
                    actor=actor,
                    operation_id=operation_id,
                )
            except Exception as exc:  # noqa: BLE001
                self._degraded(
                    "anchor_ensure_degraded",
                    exc,
                    anchor_kind="ide",
                    host_scope_key=scope_key,
                )
                result.update(
                    {
                        "ok": False,
                        "created": bool(global_result.get("created")),
                        "skipped": False,
                        "skip_reason": "ide_ensure_failed",
                        "degraded": True,
                        "warnings": list(global_result.get("warnings") or []),
                        "error": {
                            "code": getattr(exc, "code", None) or type(exc).__name__,
                            "message": str(exc)[:400],
                        },
                    }
                )
                return result
            result["ide"] = ide_result
            result["created"] = bool(global_result.get("created") or ide_result.get("created"))
            result["degraded"] = bool(global_result.get("degraded") or ide_result.get("degraded"))
            warnings: list[dict[str, Any]] = []
            warnings.extend(global_result.get("warnings") or [])
            warnings.extend(ide_result.get("warnings") or [])
            result["warnings"] = warnings
            if ide_result.get("skipped"):
                result["skipped"] = True
                result["skip_reason"] = ide_result.get("skip_reason")
            return result
        except Exception as exc:  # noqa: BLE001 - retrieval/injection must never fail here
            self._degraded("anchor_ensure_degraded", exc, anchor_kind="host")
            result.update(
                {
                    "ok": False,
                    "skipped": True,
                    "skip_reason": "degraded",
                    "degraded": True,
                    "error": {
                        "code": getattr(exc, "code", None) or type(exc).__name__,
                        "message": str(exc)[:400],
                    },
                }
            )
            return result

    def safe_ensure_session_anchor(self, session_key: Any, **kwargs: Any) -> dict[str, Any]:
        """Best-effort variant for request pipelines: never raises (5738 degradation)."""

        try:
            return self.ensure_session_anchor(session_key, **kwargs)
        except Exception as exc:  # noqa: BLE001 - retrieval/injection must not 500
            self._degraded(
                "anchor_ensure_degraded",
                exc,
                anchor_kind="session",
                session_key=str(session_key)[:200],
            )
            return {
                "ok": False,
                "anchor_kind": "session",
                "created": False,
                "reused": False,
                "skipped": True,
                "skip_reason": "degraded",
                "degraded": True,
                "error": {
                    "code": getattr(exc, "code", None) or type(exc).__name__,
                    "message": str(exc)[:400],
                },
                "warnings": [],
            }

    def restore_anchor(self, anchor_id_value: str, *, actor: Actor | None = None) -> dict[str, Any]:
        """Restore an archived anchor (zero-delete recovery path)."""

        binding = self._bindings.get(anchor_id_value)
        node = self._engine.nodes.get(anchor_id_value)
        if binding is None or node is None:
            raise AnchorPolicyError(
                "E_ANCHOR_NOT_FOUND",
                "anchor binding or node not found",
                details={"anchor_id": anchor_id_value},
            )
        restored = False
        if node.status == "archived":
            self._restore_node(anchor_id_value, actor=actor)
            restored = True
            node = self._engine.nodes.get(anchor_id_value) or node
        now_iso = self.now_iso()
        warnings: list[dict[str, Any]] = []
        binding_written, warnings = self._write_binding_safely(
            anchor_id_value=anchor_id_value,
            anchor_kind=binding["anchor_kind"],
            scope_key=binding["scope_key"],
            parent_anchor_id=binding.get("parent_anchor_id"),
            last_activated_at=now_iso,
            created_at=binding["created_at"],
            warnings=warnings,
        )
        edge_info = self._ensure_parent_edge_safely(
            child_id=anchor_id_value,
            parent_id=binding.get("parent_anchor_id"),
            operation_id=None,
            warnings=warnings,
        )
        if restored:
            self._record(
                "anchor_restored",
                "info",
                {
                    "anchor_kind": binding["anchor_kind"],
                    "anchor_id": anchor_id_value,
                    "scope_key": binding["scope_key"],
                },
            )
        return {
            "ok": True,
            "anchor_kind": binding["anchor_kind"],
            "anchor_id": anchor_id_value,
            "scope_key": binding["scope_key"],
            "restored": restored,
            "reused": not restored,
            "anchor_status": "active",
            "binding_written": binding_written,
            **edge_info,
            "degraded": bool(warnings),
            "warnings": warnings,
        }

    # ------------------------------------------------------------- legacy library reconcile
    @staticmethod
    def _parse_anchor_body(body: Any) -> dict[str, Any] | None:
        if not isinstance(body, str) or not body.strip():
            return None
        try:
            value = json.loads(body)
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def _reconcile_note(
        self,
        summary: dict[str, Any],
        kind: str,
        *,
        exc: Exception | None = None,
        **details: Any,
    ) -> None:
        payload = dict(details)
        if exc is not None:
            payload.update(
                {
                    "reason": type(exc).__name__,
                    "error_code": getattr(exc, "code", None),
                    "message": str(exc)[:400],
                }
            )
        self._record(kind, "warning", payload)
        summary["warnings"].append({"kind": kind, **payload})

    def reconcile_anchor_bindings(self, *, actor: Actor | None = None) -> dict[str, Any]:
        """Idempotent repair of the derived binding index and parent edges.

        Startup/upgrade repair only touches already existing data: it fills
        missing ``anchor_bindings`` rows from the ``scenes`` table / anchor node
        bodies and repairs missing parent structural edges.  It never creates
        anchor nodes, never changes ``nodes.status``, never archives or deletes,
        never counts as new creations and never emits daily-threshold warnings.
        Historical IDE/global anchors are not invented (no host identity exists
        in old data); a library simply gains canonical ones lazily on the first
        normal v5.1.2 query.  Legacy non-canonical global bindings are kept.
        """

        summary: dict[str, Any] = {
            "ok": True,
            "bindings_created": 0,
            "bindings_existing": 0,
            "bindings_skipped": 0,
            "bindings_conflict": 0,
            "edges_created": 0,
            "edges_restored": 0,
            "edges_existing": 0,
            "edges_skipped": 0,
            "edges_degraded": 0,
            "warnings": [],
        }
        with self._lock:
            now_iso = self.now_iso()
            try:
                existing_bindings: dict[str, dict[str, Any]] = {
                    row["anchor_id"]: row for row in self._bindings.list()
                }
            except Exception as exc:  # noqa: BLE001 - startup repair never blocks
                summary["ok"] = False
                self._reconcile_note(summary, "anchor_reconcile_degraded", exc=exc, stage="read_bindings")
                return summary
            try:
                scenes = list(self._engine.scenes.list())
                scene_workspace_by_anchor = {
                    scene.scene_anchor_id: scene.workspace_path for scene in scenes
                }

                # 1. scenes table rows whose derived binding is missing.
                for scene in scenes:
                    anchor_id_value = scene.scene_anchor_id
                    existing = existing_bindings.get(anchor_id_value)
                    if existing is not None:
                        if (
                            existing.get("anchor_kind") != "scene"
                            or existing.get("scope_key") != scene.workspace_path
                        ):
                            summary["bindings_conflict"] += 1
                            self._reconcile_note(
                                summary,
                                "anchor_binding_conflict",
                                anchor_id=anchor_id_value,
                                anchor_kind="scene",
                                reason="scope_mismatch",
                                existing_kind=existing.get("anchor_kind"),
                                existing_scope=existing.get("scope_key"),
                            )
                        else:
                            summary["bindings_existing"] += 1
                        continue
                    node = self._engine.nodes.get(anchor_id_value)
                    if node is None:
                        summary["bindings_skipped"] += 1
                        self._reconcile_note(
                            summary,
                            "anchor_reconcile_skipped",
                            anchor_id=anchor_id_value,
                            anchor_kind="scene",
                            reason="node_missing",
                        )
                        continue
                    try:
                        self._write_binding(
                            anchor_id_value=anchor_id_value,
                            anchor_kind="scene",
                            scope_key=scene.workspace_path,
                            parent_anchor_id=None,
                            last_activated_at=now_iso,
                            created_at=node.created_at,
                        )
                    except Exception as exc:  # noqa: BLE001 - per-row degradation
                        if getattr(exc, "code", None) == "E_ANCHOR_BINDING_CONFLICT":
                            summary["bindings_conflict"] += 1
                            self._reconcile_note(
                                summary,
                                "anchor_binding_conflict",
                                anchor_id=anchor_id_value,
                                anchor_kind="scene",
                                reason="scope_mismatch",
                            )
                        else:
                            summary["bindings_skipped"] += 1
                            self._reconcile_note(
                                summary,
                                "anchor_reconcile_degraded",
                                exc=exc,
                                anchor_id=anchor_id_value,
                                anchor_kind="scene",
                            )
                        continue
                    summary["bindings_created"] += 1
                    existing_bindings[anchor_id_value] = {
                        "anchor_id": anchor_id_value,
                        "anchor_kind": "scene",
                        "scope_key": scene.workspace_path,
                        "parent_anchor_id": None,
                        "created_at": node.created_at,
                    }

                # 2. existing anchor nodes whose derived binding is missing.
                for node in self._engine.nodes.list():
                    node_id = str(node.id)
                    if not node_id.startswith("anchor:v1:") or node_id in existing_bindings:
                        continue
                    parts = node_id.split(":")
                    if len(parts) != 4 or parts[2] not in ANCHOR_KINDS:
                        continue
                    kind = parts[2]
                    parent: str | None = None
                    if kind == "scene":
                        scope_key = scene_workspace_by_anchor.get(node_id)
                        if scope_key is None:
                            parsed = self._parse_anchor_body(getattr(node, "body", None))
                            if parsed is not None:
                                candidate = parsed.get("scope_key") or parsed.get("workspace_path")
                                if isinstance(candidate, str) and candidate.strip():
                                    scope_key = candidate
                        if not isinstance(scope_key, str) or not scope_key.strip():
                            summary["bindings_skipped"] += 1
                            self._reconcile_note(
                                summary,
                                "anchor_reconcile_skipped",
                                anchor_id=node_id,
                                anchor_kind="scene",
                                reason="scope_unresolved",
                            )
                            continue
                    else:
                        parsed = self._parse_anchor_body(getattr(node, "body", None))
                        if parsed is None:
                            summary["bindings_skipped"] += 1
                            self._reconcile_note(
                                summary,
                                "anchor_reconcile_skipped",
                                anchor_id=node_id,
                                anchor_kind=kind,
                                reason="body_unparsable",
                            )
                            continue
                        body_kind = parsed.get("kind")
                        if body_kind is not None and body_kind != kind:
                            summary["bindings_skipped"] += 1
                            self._reconcile_note(
                                summary,
                                "anchor_reconcile_skipped",
                                anchor_id=node_id,
                                anchor_kind=kind,
                                reason="kind_mismatch",
                            )
                            continue
                        raw_scope = parsed.get("scope_key")
                        if not isinstance(raw_scope, str) or not raw_scope.strip():
                            summary["bindings_skipped"] += 1
                            self._reconcile_note(
                                summary,
                                "anchor_reconcile_skipped",
                                anchor_id=node_id,
                                anchor_kind=kind,
                                reason="scope_missing",
                            )
                            continue
                        try:
                            scope_key = normalize_scope_key(kind, raw_scope)
                        except ValueError:
                            summary["bindings_skipped"] += 1
                            self._reconcile_note(
                                summary,
                                "anchor_reconcile_skipped",
                                anchor_id=node_id,
                                anchor_kind=kind,
                                reason="scope_invalid",
                            )
                            continue
                        raw_parent = parsed.get("parent_anchor_id")
                        if kind == "global":
                            parent = None
                        elif isinstance(raw_parent, str) and raw_parent.strip():
                            parent = raw_parent.strip()
                    try:
                        self._write_binding(
                            anchor_id_value=node_id,
                            anchor_kind=kind,
                            scope_key=scope_key,
                            parent_anchor_id=parent,
                            last_activated_at=now_iso,
                            created_at=node.created_at,
                        )
                    except Exception as exc:  # noqa: BLE001 - per-row degradation
                        if getattr(exc, "code", None) == "E_ANCHOR_BINDING_CONFLICT":
                            summary["bindings_conflict"] += 1
                            self._reconcile_note(
                                summary,
                                "anchor_binding_conflict",
                                anchor_id=node_id,
                                anchor_kind=kind,
                                reason="scope_mismatch",
                            )
                        else:
                            summary["bindings_skipped"] += 1
                            self._reconcile_note(
                                summary,
                                "anchor_reconcile_degraded",
                                exc=exc,
                                anchor_id=node_id,
                                anchor_kind=kind,
                            )
                        continue
                    summary["bindings_created"] += 1
                    existing_bindings[node_id] = {
                        "anchor_id": node_id,
                        "anchor_kind": kind,
                        "scope_key": scope_key,
                        "parent_anchor_id": parent,
                        "created_at": node.created_at,
                    }
            except Exception as exc:  # noqa: BLE001 - startup repair never blocks
                summary["ok"] = False
                self._reconcile_note(summary, "anchor_reconcile_degraded", exc=exc, stage="bindings")

            # 3. Missing parent structural edges (only when auto-maintain is on).
            try:
                edges_enabled = self._auto_maintain_enabled()
            except Exception as exc:  # noqa: BLE001 - degrade to bindings only
                edges_enabled = False
                summary["edges_skipped"] += 1
                self._reconcile_note(summary, "anchor_edge_degraded", exc=exc, stage="reconcile")
            if edges_enabled:
                for binding in sorted(existing_bindings.values(), key=lambda row: str(row.get("anchor_id"))):
                    child_id = binding.get("anchor_id")
                    parent_id = binding.get("parent_anchor_id")
                    if not isinstance(child_id, str) or not isinstance(parent_id, str) or not parent_id:
                        continue
                    if parent_id == child_id:
                        continue
                    edge_warnings: list[dict[str, Any]] = []
                    info = self._ensure_parent_edge_safely(
                        child_id=child_id,
                        parent_id=parent_id,
                        operation_id=None,
                        warnings=edge_warnings,
                    )
                    if info.get("edge_created"):
                        summary["edges_created"] += 1
                    elif info.get("edge_restored"):
                        summary["edges_restored"] += 1
                    elif info.get("edge_degraded"):
                        summary["edges_degraded"] += 1
                    elif info.get("edge_id") is not None:
                        summary["edges_existing"] += 1
                    else:
                        summary["edges_skipped"] += 1
                    if edge_warnings:
                        summary["warnings"].extend(edge_warnings)
        return summary

    # ------------------------------------------------------------- automatic structural edges
    def _ensure_parent_edge_safely(
        self,
        *,
        child_id: str,
        parent_id: str | None,
        operation_id: str | None,
        warnings: list[dict[str, Any]],
    ) -> dict[str, Any]:
        info: dict[str, Any] = {
            "edge_id": None,
            "edge_created": False,
            "edge_restored": False,
            "edge_skipped": None,
            "edge_degraded": False,
        }
        if not parent_id or parent_id == child_id:
            info["edge_skipped"] = "no_parent"
            return info
        try:
            enabled = self._auto_maintain_enabled()
        except Exception as exc:  # noqa: BLE001 - parameter hiccup degrades to no new edge
            info["edge_skipped"] = "parameter_unavailable"
            info["edge_degraded"] = True
            warnings.append(
                {
                    "code": "anchor_edge_degraded",
                    "reason": type(exc).__name__,
                    "error_code": getattr(exc, "code", None),
                }
            )
            self._degraded(
                "anchor_edge_degraded", exc, child_anchor_id=child_id, parent_anchor_id=parent_id
            )
            return info
        if not enabled:
            info["edge_skipped"] = "auto_maintain_disabled"
            return info
        evidence = program_anchor_bind_evidence(child_id, parent_id)
        existed = self._find_active_parent_edge(child_id, parent_id)
        ctx = self._context(Actor("program", "program:anchor-policy"), operation_id)
        try:
            edge = self._write_parent_edge(
                src_id=child_id,
                dst_id=parent_id,
                evidence=evidence,
                created_by="program:anchor-policy",
                ctx=ctx,
            )
            restored_edge = False
            if edge is not None and getattr(edge, "status", "active") != "active":
                restore_ctx = self._context(Actor("program", "program:anchor-policy"), operation_id)
                edge = self._engine.edges.restore_edge(
                    edge.id, evidence=evidence, ctx=restore_ctx
                )
                restored_edge = True
            info["edge_id"] = getattr(edge, "id", None)
            info["edge_created"] = bool(existed is None and not restored_edge)
            info["edge_restored"] = bool(restored_edge)
            return info
        except Exception as exc:  # noqa: BLE001 - structural maintenance degrades silently
            info["edge_degraded"] = True
            warnings.append(
                {
                    "code": "anchor_edge_degraded",
                    "reason": type(exc).__name__,
                    "error_code": getattr(exc, "code", None),
                    "message": str(exc)[:400],
                }
            )
            self._degraded(
                "anchor_edge_degraded", exc, child_anchor_id=child_id, parent_anchor_id=parent_id
            )
            return info

    def _find_active_parent_edge(self, child_id: str, parent_id: str) -> EdgeRecord | None:
        rows = self._engine.edges.list(
            edge_type="structural", status="active", src_id=child_id, dst_id=parent_id
        )
        return rows[0] if rows else None

    def _write_parent_edge(
        self,
        *,
        src_id: str,
        dst_id: str,
        evidence: Sequence[Mapping[str, Any]],
        created_by: str,
        ctx: Any,
    ) -> EdgeRecord:
        if self._edge_writer is not None:
            return self._edge_writer(
                src_id=src_id,
                dst_id=dst_id,
                evidence=evidence,
                created_by=created_by,
                ctx=ctx,
            )
        return self._engine.edges.create_structural(
            src_id,
            dst_id,
            evidence,
            Actor("program", created_by),
            ctx,
        )

    def ensure_parent_edge_in_tx(
        self,
        env: Any,
        *,
        child_anchor_id: str,
        parent_anchor_id: str,
        created_by: str = "program:anchor-policy",
    ) -> tuple[EdgeRecord, list[Any]]:
        """Reuse T-1824's public ``ensure_structural_edge_in_tx`` inside a write transaction.

        Intended for scene_bind hooks (and for T-1834 handlers that already hold a
        transaction environment).  Evidence is the deterministic program binding
        record; the call is idempotent and emits store-log drafts for a new edge.
        """

        evidence = program_anchor_bind_evidence(child_anchor_id, parent_anchor_id)
        return ensure_structural_edge_in_tx(
            env,
            src_id=child_anchor_id,
            dst_id=parent_anchor_id,
            evidence=evidence,
            created_by=created_by,
        )

    # ------------------------------------------------------------- scene_bind hook
    def scene_bind_hook(self, env: Any, scene: Any, anchor: Any) -> list[Any]:
        """N3 hook registered via ``engine.register_scene_bind_hook``.

        Runs inside the scene-bind transaction: records/activates the scene
        anchor binding through the same connection.  Any failure is reported as
        a degraded store-log draft instead of raising, so scene binding and
        later retrieval/injection never fail because of anchor bookkeeping.
        """

        from m1_memory_core.storage import StoreLogDraft, state_hash

        drafts: list[Any] = []
        try:
            now_iso = env.now or self.now_iso()
            scope_key = scene.workspace_path
            existing = env.conn.execute(
                "SELECT created_at, scope_key FROM anchor_bindings WHERE anchor_id = ?",
                (anchor.id,),
            ).fetchone()
            if existing is not None and existing["scope_key"] != scope_key:
                raise AnchorPolicyError(
                    "E_ANCHOR_BINDING_CONFLICT",
                    "anchor_bindings scope_key does not match the existing binding",
                    details={"anchor_id": anchor.id},
                )
            created_at = (
                existing["created_at"]
                if existing is not None
                else (anchor.created_at or now_iso)
            )
            _upsert_binding_row(
                env.conn,
                anchor_id_value=anchor.id,
                anchor_kind="scene",
                scope_key=scope_key,
                parent_anchor_id=None,
                last_activated_at=now_iso,
                created_at=created_at,
            )
            binding_state = {
                "anchor_id": anchor.id,
                "anchor_kind": "scene",
                "scope_key": scope_key,
                "parent_anchor_id": None,
                "last_activated_at": now_iso,
                "created_at": created_at,
            }
            drafts.append(
                StoreLogDraft(
                    event_type="anchor_bind",
                    object_kind="anchor",
                    object_id=anchor.id,
                    before=None,
                    after={"version": 1, "hash": state_hash(binding_state)},
                    extra={
                        "anchor_kind": "scene",
                        "scope_key": scope_key,
                        "scene_id": scene.scene_id,
                        "binding_created": existing is None,
                    },
                )
            )
            # Reconcile any existing child (session/ide/global) anchors already
            # bound to this scene anchor: missing structural edges are repaired in
            # the same transaction through T-1824's ensure_structural_edge_in_tx.
            try:
                auto_enabled = self._auto_maintain_enabled()
            except Exception as exc:  # noqa: BLE001 - degrade to binding-only
                auto_enabled = False
                drafts.append(
                    StoreLogDraft(
                        event_type="anchor_edge_degraded",
                        object_kind="anchor",
                        object_id=anchor.id,
                        extra={
                            "hook": "AnchorPolicyService.scene_bind_hook",
                            "reason": type(exc).__name__,
                            "error_code": getattr(exc, "code", None),
                        },
                    )
                )
            if auto_enabled:
                children = env.conn.execute(
                    "SELECT b.anchor_id AS anchor_id FROM anchor_bindings b"
                    " JOIN nodes n ON n.id = b.anchor_id"
                    " WHERE b.parent_anchor_id = ? AND n.status = 'active'"
                    " ORDER BY b.anchor_id",
                    (anchor.id,),
                ).fetchall()
                for row in children:
                    try:
                        _edge, edge_drafts = self.ensure_parent_edge_in_tx(
                            env,
                            child_anchor_id=row["anchor_id"],
                            parent_anchor_id=anchor.id,
                        )
                        drafts.extend(edge_drafts or [])
                    except Exception as exc:  # noqa: BLE001 - per-child degradation
                        drafts.append(
                            StoreLogDraft(
                                event_type="anchor_edge_degraded",
                                object_kind="anchor",
                                object_id=row["anchor_id"],
                                extra={
                                    "hook": "AnchorPolicyService.scene_bind_hook",
                                    "parent_anchor_id": anchor.id,
                                    "reason": type(exc).__name__,
                                    "error_code": getattr(exc, "code", None),
                                },
                            )
                        )
        except Exception as exc:  # noqa: BLE001 - hook faults degrade, never block bind
            drafts.append(
                StoreLogDraft(
                    event_type="anchor_bind_degraded",
                    object_kind="scene",
                    object_id=getattr(scene, "scene_id", ""),
                    before=None,
                    after=None,
                    extra={
                        "anchor_id": getattr(anchor, "id", None),
                        "hook": "AnchorPolicyService.scene_bind_hook",
                        "reason": type(exc).__name__,
                        "error_code": getattr(exc, "code", None),
                    },
                )
            )
        return drafts


def register_anchor_policy_hooks(
    engine: Any,
    policy: AnchorPolicyService | None = None,
    *,
    parameters: Any | None = None,
) -> AnchorPolicyService:
    """Create (if needed) and register the scene_bind hook on the engine."""

    chosen = policy or AnchorPolicyService(engine, parameters=parameters)
    engine.register_scene_bind_hook(chosen.scene_bind_hook)
    return chosen


# --------------------------------------------------------------------------- structural edge creation service
def _validate_evidence_input(evidence: Any) -> list[dict[str, Any]]:
    if isinstance(evidence, (str, bytes)) or not isinstance(evidence, Sequence) or len(evidence) < 1:
        raise StructuralEdgeError(
            "E_EDGE_VALIDATION", "structural edge requires at least one evidence entry"
        )
    normalized: list[dict[str, Any]] = []
    for item in evidence:
        if not isinstance(item, Mapping):
            raise StructuralEdgeError("E_EDGE_VALIDATION", "evidence items must be objects")
        normalized.append(dict(item))
    return normalized


class StructuralEdgeService:
    """Explicit preview -> confirm -> apply flow plus programmatic creation (5737)."""

    def __init__(
        self,
        engine: Any,
        *,
        parameters: Any | None = None,
        ttl_seconds: float = 600.0,
        ledger_path: str | Path | None = None,
    ) -> None:
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)) or ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be a number > 0")
        self._engine = engine
        self._parameters = parameters
        self._ttl_seconds = float(ttl_seconds)
        self._ledger_path = (
            Path(ledger_path)
            if ledger_path is not None
            else Path(engine.bank_dir) / "logs" / "structural-confirmations.jsonl"
        )
        self._lock = threading.RLock()
        self._previews: dict[str, dict[str, Any]] = {}
        self._applied: dict[str, dict[str, Any]] = {}
        self._load_ledger()

    # ------------------------------------------------------------- ledger
    def _append_ledger(self, record: Mapping[str, Any]) -> None:
        try:
            self._ledger_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._ledger_path, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(dict(record), ensure_ascii=False, sort_keys=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        except OSError:
            # The in-memory confirmation still works; durability is best effort.
            pass

    def _load_ledger(self) -> None:
        try:
            raw = self._ledger_path.read_text(encoding="utf-8")
        except OSError:
            return
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, Mapping):
                continue
            kind = record.get("kind")
            preview_id = record.get("preview_id")
            if kind == "preview" and isinstance(preview_id, str):
                self._previews[preview_id] = {
                    key: record.get(key)
                    for key in (
                        "preview_id",
                        "token_hash",
                        "src_id",
                        "dst_id",
                        "evidence",
                        "evidence_hash",
                        "actor_id",
                        "reason",
                        "created_at",
                        "expires_at",
                    )
                }
            elif kind == "applied" and isinstance(preview_id, str):
                self._applied[preview_id] = {
                    "token_hash": record.get("token_hash"),
                    "confirmed_by": record.get("confirmed_by"),
                    "receipt": record.get("receipt"),
                }

    # ------------------------------------------------------------- helpers
    def _now(self) -> tuple[datetime, str]:
        now_iso = self._engine.now_rfc3339()
        return parse_rfc3339_utc(now_iso), now_iso

    def _edge_payload(self, edge: EdgeRecord) -> dict[str, Any]:
        payload = edge.to_dict()
        payload["edge_id"] = edge.id
        payload["effective_state"] = edge.effective_state
        return {
            **payload,
            "evidence": [dict(item) for item in edge.evidence],
        }

    # ------------------------------------------------------------- preview/apply
    def preview_create(
        self,
        src_id: str,
        dst_id: str,
        evidence: Sequence[Mapping[str, Any]],
        *,
        actor_id: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        evidence_list = _validate_evidence_input(evidence)
        if not isinstance(src_id, str) or not src_id.strip() or not isinstance(dst_id, str) or not dst_id.strip():
            raise StructuralEdgeError("E_EDGE_VALIDATION", "src_id and dst_id are required")
        if src_id == dst_id:
            raise StructuralEdgeError("E_EDGE_VALIDATION", "structural self-loop is not allowed")
        if self._engine.nodes.get(src_id) is None:
            raise StructuralEdgeError("E_NODE_NOT_FOUND", "src node does not exist", details={"node_id": src_id})
        if self._engine.nodes.get(dst_id) is None:
            raise StructuralEdgeError("E_NODE_NOT_FOUND", "dst node does not exist", details={"node_id": dst_id})
        now_dt, now_iso = self._now()
        expires_at = to_rfc3339_millis(now_dt + timedelta(seconds=self._ttl_seconds))
        preview_id = f"preview:{uuid.uuid4().hex[:16]}"
        raw_token = secrets.token_urlsafe(32)
        token_hash = sha256_hex(raw_token)
        evidence_hash = sha256_hex(canonical_json(evidence_list))
        existing = self._engine.edges.list(
            edge_type="structural", src_id=src_id, dst_id=dst_id
        )
        preview = {
            "preview_id": preview_id,
            "action": "structural_create",
            "src_id": src_id,
            "dst_id": dst_id,
            "evidence": evidence_list,
            "evidence_hash": evidence_hash,
            "actor_id": actor_id,
            "reason": reason,
            "created_at": now_iso,
            "expires_at": expires_at,
            "existing_edge_id": existing[0].id if existing else None,
        }
        with self._lock:
            self._previews[preview_id] = {**preview, "token_hash": token_hash}
            self._append_ledger(
                {
                    "kind": "preview",
                    "preview_id": preview_id,
                    "token_hash": token_hash,
                    "src_id": src_id,
                    "dst_id": dst_id,
                    "evidence": evidence_list,
                    "evidence_hash": evidence_hash,
                    "actor_id": actor_id,
                    "reason": reason,
                    "created_at": now_iso,
                    "expires_at": expires_at,
                }
            )
        return {
            "ok": True,
            "status": "preview",
            "preview": preview,
            "confirm_token": f"{preview_id}.{raw_token}",
            "expires_at": expires_at,
        }

    def apply_create(
        self,
        confirm_token: str,
        *,
        confirm: bool = False,
        confirmed_by: str | None = None,
    ) -> dict[str, Any]:
        if confirm is not True or not isinstance(confirmed_by, str) or not confirmed_by.startswith("user:") or len(confirmed_by) <= 5:
            raise StructuralEdgeError(
                "E_STRUCTURAL_CONFIRMATION_REQUIRED",
                "explicit confirm=true and confirmed_by=user:<id> are required",
            )
        if not isinstance(confirm_token, str) or "." not in confirm_token:
            raise StructuralEdgeError("E_STRUCTURAL_TOKEN_INVALID", "confirmation token is invalid")
        preview_id, raw_token = confirm_token.split(".", 1)
        with self._lock:
            preview = self._previews.get(preview_id)
            if preview is None or not raw_token:
                raise StructuralEdgeError("E_STRUCTURAL_TOKEN_INVALID", "unknown confirmation token")
            expected = str(preview.get("token_hash") or "")
            if not hmac.compare_digest(sha256_hex(raw_token), expected):
                raise StructuralEdgeError("E_STRUCTURAL_TOKEN_INVALID", "confirmation token does not match")
            applied = self._applied.get(preview_id)
            if applied is not None:
                if applied.get("token_hash") != expected or applied.get("confirmed_by") != confirmed_by:
                    raise StructuralEdgeError(
                        "E_STRUCTURAL_CONFIRMATION_CONFLICT",
                        "confirmation token was already consumed with a different binding",
                    )
                receipt = dict(applied.get("receipt") or {})
                receipt["replayed"] = True
                return receipt
            now_dt, now_iso = self._now()
            expires = parse_rfc3339_utc(str(preview["expires_at"]))
            if now_dt > expires:
                raise StructuralEdgeError(
                    "E_STRUCTURAL_TOKEN_EXPIRED",
                    "confirmation token has expired; create a new preview",
                    details={"expires_at": preview["expires_at"]},
                )
            src_id = str(preview["src_id"])
            dst_id = str(preview["dst_id"])
            evidence = [dict(item) for item in preview["evidence"]]
            before = self._engine.edges.list(edge_type="structural", status="active", src_id=src_id, dst_id=dst_id)
            ctx = self._engine.issue_context(
                operation_id=self._engine.id_factory.new("op"),
                actor=Actor("user", confirmed_by),
            )
            try:
                edge = self._engine.edges.create_structural(
                    src_id, dst_id, evidence, Actor("user", confirmed_by), ctx
                )
            except StorageError as exc:
                raise StructuralEdgeError(
                    str(getattr(exc, "code", None) or "E_EDGE_VALIDATION"),
                    str(exc),
                    details=dict(getattr(exc, "details", {}) or {}),
                ) from exc
            receipt = {
                "ok": True,
                "status": "reused" if before else "applied",
                "preview_id": preview_id,
                "edge": self._edge_payload(edge),
                "edge_id": edge.id,
                "src_id": src_id,
                "dst_id": dst_id,
                "evidence": evidence,
                "confirmed_by": confirmed_by,
                "applied_at": now_iso,
                "replayed": False,
            }
            self._applied[preview_id] = {
                "token_hash": expected,
                "confirmed_by": confirmed_by,
                "receipt": receipt,
            }
            self._append_ledger(
                {
                    "kind": "applied",
                    "preview_id": preview_id,
                    "token_hash": expected,
                    "confirmed_by": confirmed_by,
                    "receipt": receipt,
                }
            )
            return receipt

    def create_programmatic(
        self,
        src_id: str,
        dst_id: str,
        evidence: Sequence[Mapping[str, Any]],
        *,
        created_by: str = "program:anchor-policy",
        actor: Actor | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        """Programmatic creation path: evidence required, no human confirmation."""

        evidence_list = _validate_evidence_input(evidence)
        if not isinstance(created_by, str) or not created_by.strip():
            raise StructuralEdgeError("E_EDGE_VALIDATION", "created_by must be non-empty")
        if not isinstance(src_id, str) or not isinstance(dst_id, str) or src_id == dst_id:
            raise StructuralEdgeError("E_EDGE_VALIDATION", "structural edge requires distinct src_id/dst_id")
        before = self._engine.edges.list(edge_type="structural", status="active", src_id=src_id, dst_id=dst_id)
        chosen_actor = actor or Actor("program", created_by.strip())
        ctx = self._engine.issue_context(
            operation_id=operation_id or self._engine.id_factory.new("op"),
            actor=chosen_actor,
        )
        try:
            edge = self._engine.edges.create_structural(
                src_id, dst_id, evidence_list, chosen_actor, ctx
            )
        except StorageError as exc:
            raise StructuralEdgeError(
                str(getattr(exc, "code", None) or "E_EDGE_VALIDATION"),
                str(exc),
                details=dict(getattr(exc, "details", {}) or {}),
            ) from exc
        return {
            "ok": True,
            "status": "reused" if before else "created",
            "edge": self._edge_payload(edge),
            "edge_id": edge.id,
        }
