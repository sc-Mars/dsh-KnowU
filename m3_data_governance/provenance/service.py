"""Read-only source/provenance tracing over memory nodes (5784, T-1833).

This service only reads ``nodes`` (source_refs / reference_pointers /
original_index_refs) and probes host originals through the injected
``HostOriginalReader``.  It never writes node data, source records, edge
events or relation-op records, and never substitutes the node body for a
verified original quote:

* the source/quadruple trace interface is :meth:`ProvenanceService.trace`;
* edge events stay in ``edge_events`` through the separate read-only
  :meth:`ProvenanceService.edge_events`;
* relation operations stay in ``node_relation_ops`` through the separate
  read-only :meth:`ProvenanceService.relation_ops`;
* DSH stores no full source-record table: :meth:`source_records_status` only
  reports the pointer-only policy (no TTL physical deletion anywhere).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Mapping, Sequence

from m1_memory_core.retrieval import (
    RetrievalError,
    build_original_index_ref,
    probe_pointer_readback,
    validate_pointer,
)
from m1_memory_core.storage import sha256_hex

PROVENANCE_QUADRUPLE_KEYS = ("host", "session", "turn", "offset")
POINTER_ONLY_POLICY = "dsh_pointer_only_no_full_text_no_ttl_delete"


class ProvenanceError(Exception):
    """Structured read-only provenance error (metadata only, never raw content)."""

    def __init__(
        self, code: str, message: str, details: Mapping[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details or {})

    def to_error(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": dict(self.details)}


class ProvenanceService:
    """Read-only four-element provenance / source trace API."""

    def __init__(
        self,
        engine: Any,
        host_reader: Any | None = None,
        *,
        timeout_ms: int | None = None,
        verify_host: bool = True,
    ) -> None:
        self._engine = engine
        self._host_reader = host_reader
        self._timeout_ms = timeout_ms
        self._verify_host = bool(verify_host)

    @property
    def engine(self) -> Any:
        return self._engine

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _archive_checks(
        node: Any, pointers: Sequence[Mapping[str, Any]]
    ) -> list[dict[str, Any]]:
        archive = node.reference_text
        if archive is None:
            return [
                {"ok": None, "code": "reference_not_attached"} for _ in pointers
            ]
        checks: list[dict[str, Any]] = []
        if len(pointers) == 1:
            pointer = pointers[0]
            span = pointer["offset"]["end"] - pointer["offset"]["start"]
            ok = len(archive) == span and sha256_hex(archive) == pointer["sha256"]
            checks.append(
                {"ok": bool(ok), "code": None if ok else "reference_archive_mismatch"}
            )
            return checks
        cursor = 0
        for pointer in pointers:
            span = pointer["offset"]["end"] - pointer["offset"]["start"]
            segment = archive[cursor : cursor + span]
            ok = len(segment) == span and sha256_hex(segment) == pointer["sha256"]
            checks.append(
                {"ok": bool(ok), "code": None if ok else "reference_archive_mismatch"}
            )
            cursor += span
        return checks

    def _pointer_reports(self, node: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        raw_pointers = list(node.reference_pointers) if node.reference_text is not None else []
        valid_pointers: list[dict[str, Any]] = []
        reports: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for raw in raw_pointers:
            try:
                pointer = validate_pointer(raw)
            except RetrievalError as exc:
                errors.append({"code": exc.code, "stage": "pointer_validation"})
                reports.append(
                    {
                        "valid": False,
                        "pointer": None,
                        "ref_id": None,
                        "status": "invalid",
                        "code": exc.code,
                    }
                )
                continue
            valid_pointers.append(pointer)
        archive_checks = self._archive_checks(node, valid_pointers)
        valid_index = 0
        for raw in raw_pointers:
            try:
                pointer = validate_pointer(raw)
            except RetrievalError:
                continue
            ref_id = build_original_index_ref(pointer)
            archive_check = archive_checks[valid_index] if valid_index < len(archive_checks) else {"ok": None, "code": None}
            valid_index += 1
            index_listed = ref_id in set(str(item) for item in node.original_index_refs)
            readback: dict[str, Any]
            if self._verify_host:
                probe = probe_pointer_readback(
                    pointer,
                    self._host_reader,
                    timeout_ms=self._timeout_ms,
                    include_text=True,
                )
                readback = {
                    "status": probe["status"],
                    "verified": bool(probe["verified"]),
                    "code": probe.get("code"),
                }
                if probe["status"] == "verified" and node.reference_text is not None:
                    # host content must match the archived reference fragment too
                    text = probe.get("text")
                    if isinstance(text, str):
                        if len(valid_pointers) == 1:
                            expected = node.reference_text
                        else:
                            start = 0
                            for prior in valid_pointers[: valid_index - 1]:
                                start += prior["offset"]["end"] - prior["offset"]["start"]
                            span = pointer["offset"]["end"] - pointer["offset"]["start"]
                            expected = node.reference_text[start : start + span]
                        if text != expected:
                            readback = {
                                "status": "failed",
                                "verified": False,
                                "code": "reference_archive_mismatch",
                            }
            else:
                readback = {
                    "status": "unverified",
                    "verified": False,
                    "code": "reference_host_readback_disabled",
                }
            status = readback["status"]
            code = readback.get("code")
            if archive_check.get("ok") is False:
                status = "failed"
                code = code or archive_check.get("code") or "reference_archive_mismatch"
                if not archive_check.get("ok") and "reference_archive_mismatch" not in [
                    item.get("code") for item in errors
                ]:
                    errors.append(
                        {"code": "reference_archive_mismatch", "stage": "archive", "ref_id": ref_id}
                    )
            if status in ("failed", "invalid") and code:
                if not any(
                    item.get("code") == code and item.get("ref_id") == ref_id
                    for item in errors
                ):
                    errors.append({"code": code, "stage": "readback", "ref_id": ref_id})
            reports.append(
                {
                    "valid": True,
                    "pointer": dict(pointer),
                    "ref_id": ref_id,
                    "quadruple": {
                        "host": pointer["host"],
                        "session": pointer["session"],
                        "turn": pointer["turn"],
                        "offset": {
                            "start": pointer["offset"]["start"],
                            "end": pointer["offset"]["end"],
                        },
                    },
                    "sha256": pointer["sha256"],
                    "extra_keys": sorted(
                        set(pointer) - {"host", "session", "turn", "offset", "sha256"}
                    ),
                    "index_ref_listed": index_listed,
                    "archive_matches_pointer": archive_check.get("ok"),
                    "archive_code": archive_check.get("code"),
                    "readback": readback,
                    "status": status,
                    "code": code,
                }
            )
        return reports, valid_pointers, errors

    @staticmethod
    def _overall_status(reports: Sequence[Mapping[str, Any]], node: Any) -> str:
        if not reports:
            if node.reference_text is not None:
                return "failed"
            return "not_applicable"
        statuses = [str(item.get("status")) for item in reports]
        if any(status in ("failed", "invalid") for status in statuses):
            return "failed"
        if any(status == "unavailable" for status in statuses):
            return "unavailable"
        if any(status == "unverified" for status in statuses):
            return "unverified"
        return "verified" if all(status == "verified" for status in statuses) else "failed"

    # ------------------------------------------------------------------ trace
    def trace(self, node_id: str) -> dict[str, Any]:
        """Read-only source trace: source_refs + pointers + quadruple + verification."""

        if not isinstance(node_id, str) or not node_id.strip():
            raise ProvenanceError("invalid_argument", "node_id must be a non-empty string")
        try:
            node = self._engine.nodes.get(node_id)
        except Exception as exc:  # noqa: BLE001
            raise ProvenanceError(
                "provenance_unavailable",
                "memory store is unavailable",
                {"engine_code": type(exc).__name__},
            ) from exc
        if node is None:
            raise ProvenanceError(
                "node_not_found", "node does not exist", {"node_id": node_id}
            )
        reports, valid_pointers, errors = self._pointer_reports(node)
        archive = node.reference_text
        if archive is not None and not valid_pointers:
            errors.append({"code": "reference_pointer_invalid", "stage": "pointer_validation"})
        overall = self._overall_status(reports, node)
        if archive is not None and not reports:
            overall = "failed"
        source_refs = [dict(item) for item in node.source_refs if isinstance(item, Mapping)]
        return {
            "node_id": node.id,
            "scene_id": node.scene_id,
            "title": node.title,
            "node_status": node.status,
            "source_kind": node.source_kind,
            "source_refs": source_refs,
            "evidence": [dict(item) for item in node.evidence if isinstance(item, Mapping)],
            "reference_pointers": [dict(item) for item in valid_pointers],
            "original_index_refs": [str(item) for item in node.original_index_refs],
            "reference_text_present": archive is not None,
            "reference_text_sha256": sha256_hex(archive) if archive is not None else None,
            "reference_text_chars": len(archive) if archive is not None else 0,
            "body_used_as_original": False,
            "provenance": {
                "kind": "original_source_pointer_only" if valid_pointers else "source_refs_only",
                "quadruple_keys": list(PROVENANCE_QUADRUPLE_KEYS) + ["sha256"],
                "pointers": [
                    {
                        "ref_id": report.get("ref_id"),
                        "host": (report.get("quadruple") or {}).get("host"),
                        "session": (report.get("quadruple") or {}).get("session"),
                        "turn": (report.get("quadruple") or {}).get("turn"),
                        "offset": (report.get("quadruple") or {}).get("offset"),
                        "sha256": report.get("sha256"),
                        "extra_keys": list(report.get("extra_keys") or []),
                    }
                    for report in reports
                    if report.get("valid")
                ],
                "derived_index": "reference_index/log_reference_index (derived cache, rebuildable)",
            },
            "pointers": reports,
            "readback_status": overall,
            "errors": errors,
            "read_only": True,
        }

    def read_memory_provenance(self, node_id: str) -> dict[str, Any]:
        """Additive payload for ``read_memory`` (wired by T-1834, not an MCP tool)."""

        trace = self.trace(node_id)
        status = trace["readback_status"]
        return {
            "provenance": {
                "source_refs": trace["source_refs"],
                "reference_pointers": trace["reference_pointers"],
                "original_index_refs": trace["original_index_refs"],
                "trace": trace,
                "readback_status": status,
            },
            "reference_readback_status": status,
        }

    # ------------------------------------------------------------------ association backtracking
    def nodes_referencing(self, pointer: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Read-only reverse lookup: nodes whose reference_pointers contain this pointer."""

        try:
            target = validate_pointer(pointer)
        except RetrievalError as exc:
            raise ProvenanceError(exc.code, exc.message, exc.details) from exc
        target_ref = build_original_index_ref(target)
        target_canonical = dict(target)
        from m1_memory_core.retrieval import canonical_pointer

        target_canonical = canonical_pointer(target)
        found: list[dict[str, Any]] = []
        try:
            nodes = self._engine.nodes.list()
        except Exception as exc:  # noqa: BLE001
            raise ProvenanceError(
                "provenance_unavailable",
                "memory store is unavailable",
                {"engine_code": type(exc).__name__},
            ) from exc
        for node in nodes:
            if str(node.id).startswith("anchor:"):
                continue
            matched = False
            for raw in node.reference_pointers:
                try:
                    if canonical_pointer(raw) == target_canonical:
                        matched = True
                        break
                except RetrievalError:
                    continue
            if matched or target_ref in set(str(item) for item in node.original_index_refs):
                found.append(
                    {
                        "node_id": node.id,
                        "scene_id": node.scene_id,
                        "status": node.status,
                        "title": node.title,
                    }
                )
        return found

    # ------------------------------------------------------------------ separate read-only interfaces
    def source_records_status(self) -> dict[str, Any]:
        """Report whether the optional full source_records table exists (DSH: pointer-only)."""

        table_exists = False
        record_count: int | None = None
        columns: list[str] = []
        db_path = Path(self._engine.db_path)
        try:
            uri = db_path.resolve().as_uri() + "?mode=ro"
            connection = sqlite3.connect(uri, uri=True)
            try:
                row = connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'source_records'"
                ).fetchone()
                if row is not None:
                    table_exists = True
                    columns = [
                        str(info[1])
                        for info in connection.execute("PRAGMA table_info(source_records)").fetchall()
                    ]
                    record_count = int(
                        connection.execute("SELECT COUNT(*) FROM source_records").fetchone()[0]
                    )
            finally:
                connection.close()
        except sqlite3.Error:
            table_exists = False
        full_text_columns = sorted(
            column
            for column in columns
            if column.lower() in ("content", "text", "body", "full_text", "original_text", "raw_text")
        )
        return {
            "storage": "dsh_pointer_only",
            "policy": POINTER_ONLY_POLICY,
            "table_name": "source_records",
            "table_exists": table_exists,
            "record_count": record_count if table_exists else 0,
            "columns": columns,
            "full_text_columns": full_text_columns,
            "full_text_stored": bool(full_text_columns),
            "ttl_physical_delete": False,
            "derived_original_cache": "original_log_index.sqlite3 (rebuildable; pointers + hashes + vectors only)",
        }

    def relation_ops(self, node_id: str) -> list[dict[str, Any]]:
        """Separate read-only view over ``node_relation_ops`` (never mixed into trace)."""

        store = getattr(self._engine, "relation_ops", None)
        if store is None:
            return []
        result: list[dict[str, Any]] = []
        for record in store.list():
            if node_id in record.source_node_ids or node_id in record.target_node_ids:
                result.append(
                    {
                        "op_id": record.op_id,
                        "action": record.action,
                        "created_at": record.created_at,
                        "basis": record.basis,
                        "reviewer_kind": record.reviewer_kind,
                        "confidence": record.confidence,
                        "batch_id": record.batch_id,
                        "rollback_of_op_id": record.rollback_of_op_id,
                        "source_node_ids": list(record.source_node_ids),
                        "target_node_ids": list(record.target_node_ids),
                    }
                )
        return result

    def edge_events(self, edge_id: str) -> list[dict[str, Any]]:
        """Separate read-only view over ``edge_events`` (never mixed into trace)."""

        ledger = getattr(self._engine, "ledger", None)
        if ledger is None:
            return []
        events: list[dict[str, Any]] = []
        for event in ledger.read_events(edge_id):
            to_dict = getattr(event, "to_dict", None)
            if callable(to_dict):
                events.append(dict(to_dict()))
            else:
                events.append(
                    {
                        "seq": getattr(event, "seq", None),
                        "edge_id": getattr(event, "edge_id", edge_id),
                        "kind": getattr(event, "kind", None),
                    }
                )
        return events


__all__ = [
    "POINTER_ONLY_POLICY",
    "PROVENANCE_QUADRUPLE_KEYS",
    "ProvenanceError",
    "ProvenanceService",
]
