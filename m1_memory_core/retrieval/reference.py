"""Reference-original chain: validated attach, pointer readback and derived index entries."""

from __future__ import annotations

import sqlite3
from typing import Any, Mapping, Sequence

from ..storage import StorageError, canonical_json, sha256_hex
from .cache import DerivedCache
from .errors import RetrievalError
from .search import eligible_nodes, model_row_matches
from .settings import RetrievalSettings
from .text import (
    build_original_index_ref,
    canonical_pointer,
    validate_pointer,
)
from .timeout import call_with_timeout

_HOST_ERROR_CODES = (
    "reference_pointer_not_found",
    "reference_pointer_out_of_range",
    "reference_host_unavailable",
    "reference_readback_failed",
)
_BACKGROUND_LABEL = "用户原文的对话背景"


class ReferenceChain:
    """V1 node-level reference chain (single pointer on write; read supports imports)."""

    def __init__(
        self,
        engine: Any,
        settings: RetrievalSettings,
        cache: DerivedCache,
        host_reader: Any | None,
        clock: Any,
    ) -> None:
        self._engine = engine
        self._settings = settings
        self._cache = cache
        self._host_reader = host_reader
        self._clock = clock

    # ------------------------------------------------------------------ readback
    def _read_host_slice(self, pointer: Mapping[str, Any]) -> str:
        if self._host_reader is None:
            raise RetrievalError(
                "reference_host_unavailable",
                "host original reader is not configured; cannot verify host originals",
                {"pointer_id": build_original_index_ref(pointer)},
            )
        try:
            raw = call_with_timeout(
                lambda: self._host_reader.read_slice(pointer),
                self._settings.host_timeout_ms,
            )
        except RetrievalError:
            raise
        except TimeoutError as exc:
            raise RetrievalError(
                "reference_host_unavailable",
                "host original readback timed out",
                {"pointer_id": build_original_index_ref(pointer)},
            ) from exc
        except Exception as exc:  # noqa: BLE001 - map host adapter failures to frozen codes
            code = getattr(exc, "code", None)
            if code in _HOST_ERROR_CODES:
                raise RetrievalError(str(code), str(exc) or "host readback failed") from exc
            raise RetrievalError(
                "reference_readback_failed",
                "host original readback failed",
                {"engine_code": type(exc).__name__},
            ) from exc
        if raw is None:
            raise RetrievalError(
                "reference_pointer_not_found",
                "host original location was not found",
                {"pointer_id": build_original_index_ref(pointer)},
            )
        if not isinstance(raw, str):
            raise RetrievalError(
                "reference_readback_failed", "host original reader returned a non-text value"
            )
        return raw

    def _verify_host_slices(self, pointers: Sequence[Mapping[str, Any]], archive: str) -> None:
        host_slices: list[str] = []
        for pointer in pointers:
            slice_text = self._read_host_slice(pointer)
            span = pointer["offset"]["end"] - pointer["offset"]["start"]
            if len(slice_text) != span:
                raise RetrievalError(
                    "reference_pointer_out_of_range",
                    "host slice length does not match the pointer offset span",
                    {"pointer_id": build_original_index_ref(pointer)},
                )
            if sha256_hex(slice_text) != pointer["sha256"]:
                raise RetrievalError(
                    "reference_hash_mismatch",
                    "host slice sha256 does not match the pointer sha256",
                    {"pointer_id": build_original_index_ref(pointer)},
                )
            host_slices.append(slice_text)
        if "".join(host_slices) != archive:
            raise RetrievalError(
                "reference_archive_mismatch",
                "archived reference_text does not match the verified host slice",
            )

    def verify_and_read(
        self,
        node_id: str,
        pointer: Mapping[str, Any] | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        try:
            node = self._engine.nodes.get(node_id)
        except Exception as exc:  # noqa: BLE001 - store failure maps to retrieval_unavailable
            raise RetrievalError(
                "retrieval_unavailable",
                "memory store is unavailable",
                {"engine_code": type(exc).__name__},
            ) from exc
        if node is None or node.status != "active":
            raise RetrievalError("node_not_found", "node does not exist or is not readable", {"node_id": node_id})
        if expected_revision is not None:
            if (
                isinstance(expected_revision, bool)
                or not isinstance(expected_revision, int)
                or expected_revision != node.revision
            ):
                raise RetrievalError(
                    "E_NODE_REVISION_CONFLICT",
                    "node revision mismatch",
                    {"node_id": node_id, "expected_revision": expected_revision, "actual_revision": node.revision},
                )
        if node.reference_text is None:
            raise RetrievalError(
                "reference_not_attached", "node has no reference_text", {"node_id": node_id}
            )
        if not node.reference_text.strip():
            raise RetrievalError(
                "reference_text_empty", "reference_text is empty", {"node_id": node_id}
            )
        raw_pointers = list(node.reference_pointers)
        if len(raw_pointers) < 1:
            raise RetrievalError(
                "reference_pointer_invalid", "reference_text requires at least one pointer", {"node_id": node_id}
            )
        pointers = [validate_pointer(item) for item in raw_pointers]
        selected: dict[str, Any] | None = None
        if pointer is not None:
            selected = validate_pointer(pointer)
            if selected not in pointers:
                raise RetrievalError(
                    "reference_pointer_not_found",
                    "pointer does not belong to this node",
                    {"node_id": node_id},
                )
        archive = node.reference_text
        archive_sha = sha256_hex(archive)
        refs = list(node.original_index_refs)
        expected_ids = [build_original_index_ref(item) for item in pointers]
        if len(pointers) == 1:
            single = pointers[0]
            if archive_sha != single["sha256"]:
                raise RetrievalError(
                    "reference_archive_mismatch",
                    "archived reference_text sha256 does not match the pointer sha256",
                    {"node_id": node_id},
                )
            if refs and expected_ids[0] not in refs:
                raise RetrievalError(
                    "reference_archive_mismatch",
                    "original_index_refs does not contain the pointer-derived reference id",
                    {"node_id": node_id},
                )
        else:
            cursor = 0
            for item in pointers:
                span = item["offset"]["end"] - item["offset"]["start"]
                segment = archive[cursor : cursor + span]
                if len(segment) != span or sha256_hex(segment) != item["sha256"]:
                    raise RetrievalError(
                        "reference_archive_mismatch",
                        "archived reference_text segments do not match pointer hashes",
                        {"node_id": node_id},
                    )
                cursor += span
            if cursor != len(archive):
                raise RetrievalError(
                    "reference_archive_mismatch",
                    "archived reference_text length does not match pointer spans",
                    {"node_id": node_id},
                )
            if refs:
                for ref_id in expected_ids:
                    if ref_id not in refs:
                        raise RetrievalError(
                            "reference_archive_mismatch",
                            "original_index_refs is missing a pointer-derived reference id",
                            {"node_id": node_id},
                        )
        if not self._settings.verify_host:
            if len(pointers) > 1:
                raise RetrievalError(
                    "reference_archive_unverifiable",
                    "multi-pointer archive cannot be verified while host readback is disabled",
                    {"node_id": node_id},
                )
        else:
            self._verify_host_slices(pointers, archive)
        chosen = selected if selected is not None else pointers[0]
        return {
            "node_id": node_id,
            "reference_text": archive,
            "pointer": chosen,
            "pointers": tuple(pointers),
            "verified": True,
            "ref_ids": tuple(expected_ids),
        }

    @staticmethod
    def build_background(pointer: Mapping[str, Any]) -> dict[str, Any]:
        validated = validate_pointer(pointer)
        offset = validated["offset"]
        summary = (
            f"该片段来自宿主 {validated['host']} 的会话 {validated['session']}，"
            f"轮次 {validated['turn']}，码点偏移 [{offset['start']},{offset['end']})。"
        )
        return {
            "label": _BACKGROUND_LABEL,
            "summary": summary,
            "host": validated["host"],
            "session": validated["session"],
            "turn": validated["turn"],
            "pointer": canonical_pointer(validated),
        }

    # ------------------------------------------------------------------ attach
    @staticmethod
    def _normalize_pointer_input(pointers: Any) -> list[dict[str, Any]]:
        if isinstance(pointers, Mapping):
            pointers = [pointers]
        if isinstance(pointers, (str, bytes)) or not isinstance(pointers, (list, tuple)):
            raise RetrievalError("reference_pointer_invalid", "pointers must be an array")
        if len(pointers) < 1:
            raise RetrievalError("reference_pointer_invalid", "at least one pointer is required")
        if len(pointers) > 1:
            raise RetrievalError(
                "reference_pointer_multiple_unsupported",
                "V1 attach accepts exactly one pointer",
            )
        return [validate_pointer(pointers[0])]

    def attach(
        self,
        node_id: str,
        text: str,
        pointers: Any,
        expected_revision: int,
        ctx: Any,
    ) -> Any:
        try:
            node = self._engine.nodes.get(node_id)
        except Exception as exc:  # noqa: BLE001 - store failure maps to retrieval_unavailable
            raise RetrievalError(
                "retrieval_unavailable",
                "memory store is unavailable",
                {"engine_code": type(exc).__name__},
            ) from exc
        if node is None or node.status != "active":
            raise RetrievalError("node_not_found", "node does not exist or is not writable", {"node_id": node_id})
        if (
            isinstance(expected_revision, bool)
            or not isinstance(expected_revision, int)
            or expected_revision != node.revision
        ):
            raise RetrievalError(
                "E_NODE_REVISION_CONFLICT",
                "node revision mismatch",
                {"node_id": node_id, "expected_revision": expected_revision, "actual_revision": node.revision},
            )
        if not isinstance(text, str) or not text.strip():
            raise RetrievalError("reference_text_empty", "reference_text must be non-empty", {"node_id": node_id})
        if len(text) > self._settings.reference_slice_max_chars:
            raise RetrievalError(
                "reference_text_too_long",
                "reference_text exceeds reference.slice.max_chars code points",
                {"node_id": node_id, "max_chars": self._settings.reference_slice_max_chars},
            )
        if text == node.body:
            raise RetrievalError(
                "reference_text_equals_body",
                "reference_text must differ from the node body",
                {"node_id": node_id},
            )
        pointer_list = self._normalize_pointer_input(pointers)
        pointer = pointer_list[0]
        archive_sha = sha256_hex(text)
        if archive_sha != pointer["sha256"]:
            raise RetrievalError(
                "reference_archive_mismatch",
                "reference_text sha256 does not match the pointer sha256",
                {"node_id": node_id},
            )
        if self._settings.verify_host:
            host_slice = self._read_host_slice(pointer)
            span = pointer["offset"]["end"] - pointer["offset"]["start"]
            if len(host_slice) != span:
                raise RetrievalError(
                    "reference_pointer_out_of_range",
                    "host slice length does not match the pointer offset span",
                    {"node_id": node_id},
                )
            if sha256_hex(host_slice) != pointer["sha256"]:
                raise RetrievalError(
                    "reference_hash_mismatch",
                    "host slice sha256 does not match the pointer sha256",
                    {"node_id": node_id},
                )
            if host_slice != text:
                raise RetrievalError(
                    "reference_archive_mismatch",
                    "reference_text does not match the verified host slice",
                    {"node_id": node_id},
                )
        ref_id = build_original_index_ref(pointer)
        try:
            record = self._engine.nodes.attach_reference_text(
                node_id, text, [pointer], [ref_id], expected_revision, ctx
            )
        except StorageError as exc:
            details: dict[str, Any] = {"node_id": node_id}
            code = "node_not_found" if exc.code == "E_NODE_NOT_FOUND" else exc.code
            raise RetrievalError(code, exc.message, details) from exc
        self._sync_after_attach(record)
        return record

    # ------------------------------------------------------------------ derived index entries
    def _now_iso(self) -> str:
        return self._clock.now().isoformat()

    def _upsert_node_entries(self, conn: sqlite3.Connection, node: Any, now_iso: str) -> set[str]:
        expected: set[str] = set()
        archive = node.reference_text
        if not archive:
            return expected
        archive_sha = sha256_hex(archive)
        for raw_pointer in node.reference_pointers:
            try:
                pointer = validate_pointer(raw_pointer)
                ref_id = build_original_index_ref(pointer)
            except RetrievalError:
                continue
            expected.add(ref_id)
            pointer_text = canonical_json(canonical_pointer(pointer))
            row = conn.execute(
                "SELECT * FROM reference_index WHERE node_id = ? AND id = ?",
                (node.id, ref_id),
            ).fetchone()
            keep_vector = None
            if (
                row is not None
                and row["ref_sha256"] == archive_sha
                and row["vector"]
                and model_row_matches(row, self._settings)
            ):
                keep_vector = row["vector"]
            if row is None:
                conn.execute(
                    "INSERT INTO reference_index(node_id, id, scene_id, ref_sha256, pointer, model_id, "
                    "revision, precision, dim, vector, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        node.id,
                        ref_id,
                        node.scene_id,
                        archive_sha,
                        pointer_text,
                        self._settings.model_id,
                        self._settings.model_revision,
                        self._settings.model_precision,
                        self._settings.model_dim,
                        keep_vector,
                        now_iso,
                    ),
                )
            else:
                conn.execute(
                    "UPDATE reference_index SET scene_id = ?, ref_sha256 = ?, pointer = ?, model_id = ?, "
                    "revision = ?, precision = ?, dim = ?, vector = ?, updated_at = ? "
                    "WHERE node_id = ? AND id = ?",
                    (
                        node.scene_id,
                        archive_sha,
                        pointer_text,
                        self._settings.model_id,
                        self._settings.model_revision,
                        self._settings.model_precision,
                        self._settings.model_dim,
                        keep_vector,
                        now_iso,
                        node.id,
                        ref_id,
                    ),
                )
        return expected

    def sync_index(
        self,
        conn: sqlite3.Connection,
        nodes: Sequence[Any],
        now_iso: str | None = None,
        batch_size: int | None = None,
    ) -> None:
        moment = now_iso or self._now_iso()
        expected_all: set[tuple[str, str]] = set()
        eligible = eligible_nodes(nodes, self._settings)
        step = batch_size if batch_size and batch_size > 0 else len(eligible)
        if step < 1:
            step = len(eligible) + 1
        for start in range(0, len(eligible), step):
            for node in eligible[start : start + step]:
                expected = self._upsert_node_entries(conn, node, moment)
                expected_all.update((node.id, ref_id) for ref_id in expected)
        rows = conn.execute("SELECT node_id, id FROM reference_index").fetchall()
        for row in rows:
            if (row["node_id"], row["id"]) not in expected_all:
                conn.execute(
                    "DELETE FROM reference_index WHERE node_id = ? AND id = ?",
                    (row["node_id"], row["id"]),
                )

    def _sync_after_attach(self, record: Any) -> None:
        try:
            connection = self._cache.connect()
        except Exception:  # noqa: BLE001 - derived index failure must not change the main write
            return
        try:
            with connection:
                expected = self._upsert_node_entries(connection, record, self._now_iso())
                rows = connection.execute(
                    "SELECT id FROM reference_index WHERE node_id = ?", (record.id,)
                ).fetchall()
                for row in rows:
                    if row["id"] not in expected:
                        connection.execute(
                            "DELETE FROM reference_index WHERE node_id = ? AND id = ?",
                            (record.id, row["id"]),
                        )
        except Exception:  # noqa: BLE001 - cache is rebuildable and never blocks attach
            pass
        finally:
            connection.close()
