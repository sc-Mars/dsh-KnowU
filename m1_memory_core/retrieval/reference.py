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


# ---------------------------------------------------------------------- pointer readback (T-1833)
def read_pointer_slice(
    pointer: Mapping[str, Any],
    host_reader: Any | None,
    *,
    timeout_ms: int | None = None,
) -> str:
    """Read one host slice for an arbitrary validated pointer (never fabricates text).

    Raises ``RetrievalError`` with the frozen reference_* codes on missing reader,
    missing location, out-of-range/read failure and timeout.  Hash verification is
    performed by :func:`verify_pointer_readback`.
    """

    validated = validate_pointer(pointer)
    if host_reader is None:
        raise RetrievalError(
            "reference_host_unavailable",
            "host original reader is not configured; cannot verify host originals",
            {"pointer_id": build_original_index_ref(validated)},
        )
    try:
        if timeout_ms is not None:
            raw = call_with_timeout(
                lambda: host_reader.read_slice(validated), timeout_ms
            )
        else:
            raw = host_reader.read_slice(validated)
    except RetrievalError:
        raise
    except TimeoutError as exc:
        raise RetrievalError(
            "reference_host_unavailable",
            "host original readback timed out",
            {"pointer_id": build_original_index_ref(validated)},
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
            {"pointer_id": build_original_index_ref(validated)},
        )
    if not isinstance(raw, str):
        raise RetrievalError(
            "reference_readback_failed", "host original reader returned a non-text value"
        )
    return raw


def verify_pointer_readback(
    pointer: Mapping[str, Any],
    host_reader: Any | None,
    *,
    timeout_ms: int | None = None,
) -> dict[str, Any]:
    """Read a host slice by pointer and verify its offset span and sha256."""

    validated = validate_pointer(pointer)
    text = read_pointer_slice(validated, host_reader, timeout_ms=timeout_ms)
    span = validated["offset"]["end"] - validated["offset"]["start"]
    if len(text) != span:
        raise RetrievalError(
            "reference_pointer_out_of_range",
            "host slice length does not match the pointer offset span",
            {"pointer_id": build_original_index_ref(validated)},
        )
    if sha256_hex(text) != validated["sha256"]:
        raise RetrievalError(
            "reference_hash_mismatch",
            "host slice sha256 does not match the pointer sha256",
            {"pointer_id": build_original_index_ref(validated)},
        )
    return {
        "pointer": validated,
        "text": text,
        "verified": True,
        "ref_id": build_original_index_ref(validated),
    }


def probe_pointer_readback(
    pointer: Mapping[str, Any],
    host_reader: Any | None,
    *,
    timeout_ms: int | None = None,
    include_text: bool = False,
) -> dict[str, Any]:
    """Non-raising readback status for provenance / audit callers (no fabrication).

    ``status`` is one of ``verified`` / ``failed`` / ``unavailable`` / ``invalid``.
    Original text is never included unless ``include_text=True``.
    """

    try:
        validated = validate_pointer(pointer)
        ref_id = build_original_index_ref(validated)
    except RetrievalError as exc:
        return {
            "status": "invalid",
            "verified": False,
            "code": exc.code,
            "message": exc.message,
            "pointer": None,
            "ref_id": None,
        }
    try:
        result = verify_pointer_readback(
            validated, host_reader, timeout_ms=timeout_ms
        )
    except RetrievalError as exc:
        status = "unavailable" if exc.code in (
            "reference_host_unavailable",
        ) else "failed"
        return {
            "status": status,
            "verified": False,
            "code": exc.code,
            "message": exc.message,
            "pointer": validated,
            "ref_id": ref_id,
        }
    payload: dict[str, Any] = {
        "status": "verified",
        "verified": True,
        "code": None,
        "message": None,
        "pointer": result["pointer"],
        "ref_id": ref_id,
    }
    if include_text:
        payload["text"] = result["text"]
    return payload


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


class OriginalChainLinker:
    """5754 original-fragment P linking through injected T-1828/T-1829 public ports.

    A = an already-deposited node written from the original fragment (never a
    fragment string, never auto-created); B = query-side term nodes created/reused
    through the T-1828 terms port (keyword or semantic query terms, never words
    split out of the original fragment).  The P edge is written only through the
    injected p-link port which must delegate to T-1829 ``feedback.p_links`` /
    ``WritePolicyService.apply_retrieval_p_links`` (ordinary related edge, P<=0.3).

    First-round/simple rounds never link: callers pass ``round_kind`` and this
    class refuses any non-drill/full round.  With no deposited A, no B nodes are
    created either (the chain is a no-op).
    """

    P_SOURCE = "query_term_extraction_backlink"
    _LINK_ROUNDS = ("full", "drill")

    def __init__(
        self,
        engine: Any,
        *,
        terms_port: Any | None = None,
        p_link_port: Any | None = None,
        actor: Any | None = None,
    ) -> None:
        self._engine = engine
        self._terms_port = terms_port
        self._p_link_port = p_link_port
        self._actor = actor

    # ------------------------------------------------------------------ helpers
    def _terms_service(self) -> Any:
        if self._terms_port is None:
            raise RetrievalError(
                "reference_link_terms_unavailable",
                "T-1828 terms port is not configured; cannot resolve query-side term nodes",
            )
        terms = getattr(self._terms_port, "terms", None)
        if terms is None:
            terms = self._terms_port
        if not (
            callable(getattr(terms, "extract_terms", None))
            and callable(getattr(terms, "get_or_create_term", None))
        ):
            raise RetrievalError(
                "reference_link_terms_unavailable",
                "terms port must expose extract_terms/get_or_create_term",
            )
        return terms

    def _apply_p_links(
        self,
        query_id: str,
        pairs: Sequence[Sequence[str]],
        *,
        query_round_id: str,
        result_node_ids: Sequence[str],
        query_term_node_ids: Sequence[str],
    ) -> dict[str, Any]:
        port = self._p_link_port
        if port is None:
            raise RetrievalError(
                "reference_link_port_unavailable",
                "T-1829 p-link port is not configured; cannot write P edges",
            )
        if callable(getattr(port, "apply_p_links", None)):
            result = port.apply_p_links(
                query_id,
                list(pairs),
                source=self.P_SOURCE,
                actor=self._actor,
                query_round_id=query_round_id,
                result_node_ids=list(result_node_ids),
                query_term_node_ids=list(query_term_node_ids),
            )
        elif callable(getattr(port, "apply_retrieval_p_links", None)):
            result = port.apply_retrieval_p_links(
                query_id,
                list(pairs),
                actor=self._actor,
                source=self.P_SOURCE,
                query_round_id=query_round_id,
                result_node_ids=list(result_node_ids),
                query_term_node_ids=list(query_term_node_ids),
            )
        else:
            raise RetrievalError(
                "reference_link_port_unavailable",
                "p-link port must expose apply_p_links/apply_retrieval_p_links",
            )
        return dict(result) if isinstance(result, Mapping) else {"result": result}

    def deposited_nodes_for_pointer(self, pointer: Mapping[str, Any]) -> list[str]:
        """Find active deposited nodes whose reference_pointers contain this pointer."""

        target = canonical_pointer(pointer)
        found: list[str] = []
        for node in self._engine.nodes.list(status="active", exclude_anchors=True):
            if not node.reference_text:
                continue
            for raw in node.reference_pointers:
                try:
                    current = canonical_pointer(raw)
                except RetrievalError:
                    continue
                if current == target:
                    if node.id not in found:
                        found.append(node.id)
                    break
        return found

    def _query_terms_for_nodes(
        self,
        query_text: str,
        *,
        scene_id: str,
        query_id: str,
    ) -> tuple[list[str], list[dict[str, Any]]]:
        terms = self._terms_service()
        extracted = terms.extract_terms(query_text)
        source_ref = {"kind": "event", "event_id": query_id}
        node_ids: list[str] = []
        blocked: list[dict[str, Any]] = []
        for item in extracted or ():
            if isinstance(item, Mapping):
                title = item.get("term")
                normalized = item.get("normalized")
            else:
                title, normalized = item, None
            if not isinstance(title, str) or not title.strip():
                continue
            receipt = terms.get_or_create_term(
                title,
                scene_id=scene_id,
                source_refs=[dict(source_ref)],
                evidence=[dict(source_ref)],
                actor=self._actor,
            )
            node_id = receipt.get("node_id") if isinstance(receipt, Mapping) else None
            if isinstance(node_id, str) and node_id:
                if node_id not in node_ids:
                    node_ids.append(node_id)
            else:
                blocked.append(
                    {
                        "term": title,
                        "normalized": normalized,
                        "error": (
                            dict(receipt.get("error") or {})
                            if isinstance(receipt, Mapping)
                            else {"code": "term_node_unavailable"}
                        ),
                    }
                )
        return node_ids, blocked

    def _link(
        self,
        *,
        query_id: Any,
        scene_id: Any,
        a_ids: Sequence[str],
        query_terms: Sequence[str] | str | None,
        round_kind: str,
    ) -> dict[str, Any]:
        base: dict[str, Any] = {
            "linked": False,
            "reason": None,
            "query_id": query_id,
            "scene_id": scene_id,
            "round_kind": round_kind,
            "a_ids": list(a_ids),
            "b_ids": [],
            "pairs": 0,
            "blocked_terms": [],
            "p_result": None,
        }
        if round_kind in ("first", "simple"):
            base["reason"] = "first_round_simple_no_p"
            return base
        if round_kind not in self._LINK_ROUNDS:
            base["reason"] = "round_kind_not_linkable"
            return base
        if not a_ids:
            base["reason"] = "no_deposited_node"
            return base
        if not isinstance(query_id, str) or not query_id.strip():
            base["reason"] = "query_id_required"
            return base
        if not isinstance(scene_id, str) or not scene_id.strip():
            base["reason"] = "scene_required"
            return base
        if isinstance(query_terms, str):
            query_text = query_terms.strip()
        else:
            query_text = " ".join(
                str(term).strip()
                for term in (query_terms or ())
                if isinstance(term, str) and term.strip()
            )
        if not query_text:
            base["reason"] = "no_query_terms"
            return base
        b_ids, blocked = self._query_terms_for_nodes(
            query_text, scene_id=scene_id, query_id=query_id
        )
        base["blocked_terms"] = blocked
        a_set = set(a_ids)
        b_ids = [item for item in b_ids if item not in a_set]
        base["b_ids"] = b_ids
        pairs: list[tuple[str, str]] = [
            (a_id, b_id) for a_id in a_ids for b_id in b_ids if a_id != b_id
        ]
        base["pairs"] = len(pairs)
        if not pairs:
            base["reason"] = "no_pairs"
            return base
        result = self._apply_p_links(
            query_id,
            pairs,
            query_round_id=f"{query_id}:{round_kind}",
            result_node_ids=list(a_ids),
            query_term_node_ids=list(b_ids),
        )
        base["p_result"] = result
        base["linked"] = bool(
            int(result.get("links_created", 0) or 0)
            or int(result.get("links_strengthened", 0) or 0)
        )
        base["reason"] = None if base["linked"] else "no_p_link_applied"
        return base

    # ------------------------------------------------------------------ public API
    def link_fragment(
        self,
        query_id: Any,
        scene_id: Any,
        pointer: Mapping[str, Any],
        *,
        query_text: str | None = None,
        query_terms: Sequence[str] | None = None,
        round_kind: str = "full",
    ) -> dict[str, Any]:
        """Link the deposited node(s) of an original fragment to query-side terms."""

        try:
            a_ids = self.deposited_nodes_for_pointer(pointer)
        except RetrievalError:
            raise
        except Exception as exc:  # noqa: BLE001 - store failure maps to retrieval_unavailable
            raise RetrievalError(
                "retrieval_unavailable",
                "memory store is unavailable",
                {"engine_code": type(exc).__name__},
            ) from exc
        terms: Sequence[str] | str | None = query_text if query_text is not None else query_terms
        result = self._link(
            query_id=query_id,
            scene_id=scene_id,
            a_ids=a_ids,
            query_terms=terms,
            round_kind=round_kind,
        )
        result["fragment_ref_id"] = build_original_index_ref(pointer)
        return result

    def link_existing_node(
        self,
        node_id: str,
        query_id: Any,
        scene_id: Any,
        *,
        query_terms: Sequence[str] | str | None = None,
        round_kind: str = "full",
    ) -> dict[str, Any]:
        """Full-tier drill of an existing node: link only if it is a deposited A."""

        base: dict[str, Any] = {
            "linked": False,
            "reason": None,
            "query_id": query_id,
            "scene_id": scene_id,
            "round_kind": round_kind,
            "a_ids": [],
            "b_ids": [],
            "pairs": 0,
            "blocked_terms": [],
            "p_result": None,
        }
        if round_kind in ("first", "simple"):
            base["reason"] = "first_round_simple_no_p"
            return base
        try:
            node = self._engine.nodes.get(node_id)
        except Exception as exc:  # noqa: BLE001
            raise RetrievalError(
                "retrieval_unavailable",
                "memory store is unavailable",
                {"engine_code": type(exc).__name__},
            ) from exc
        if node is None or node.status != "active" or not node.reference_text:
            base["reason"] = "no_deposited_node"
            return base
        return self._link(
            query_id=query_id,
            scene_id=scene_id,
            a_ids=[node.id],
            query_terms=query_terms,
            round_kind=round_kind,
        )

    def link_from_request(self, request: Any) -> dict[str, Any]:
        """Drop-in ``FullTierLinkPort.request_p_link`` implementation (full tier only)."""

        return self.link_existing_node(
            getattr(request, "source_text_node_id"),
            getattr(request, "query_id"),
            getattr(request, "scene_id"),
            query_terms=getattr(request, "keyword_terms", ()) or (),
            round_kind="full",
        )


class OriginalChainLinkPort:
    """``RetrievalService(link_port=...)`` adapter over :class:`OriginalChainLinker`.

    The service only calls ``request_p_link`` from the full-tier drill path; the
    first-round simple query path never touches this port.
    """

    def __init__(self, linker: OriginalChainLinker) -> None:
        self._linker = linker

    def request_p_link(self, request: Any) -> Mapping[str, Any]:
        return self._linker.link_from_request(request)
