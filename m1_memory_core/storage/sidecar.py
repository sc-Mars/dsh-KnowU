"""Append-only JSONL sidecar metadata with defaults, tolerant reads and log-based rebuild."""

from __future__ import annotations

import json
import os
import shutil
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from .clock import Clock, SystemClock, parse_rfc3339_utc, to_rfc3339_millis
from .errors import StorageError
from .pure import ANCHOR_TITLES, canonical_json
from .validation import POLARITIES, SHA256_HEX_RE

DEFAULT_SCOPE = "general"
DEFAULT_POLARITY = "none"
_COMMON_RECORD_FIELDS = ("v", "object_id", "meta_version", "updated_at", "updated_by", "op_id")
_NODE_META_FIELDS = ("scope", "valid_from", "valid_until", "polarity", "anchor")
_EDGE_META_FIELDS = ("scope", "valid_from", "valid_until", "polarity")


@dataclass(frozen=True)
class NodeMetaWrite:
    object_id: str
    scope: str = DEFAULT_SCOPE
    valid_from: str | None = None
    valid_until: str | None = None
    polarity: str = DEFAULT_POLARITY
    anchor: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class EdgeMetaWrite:
    object_id: str
    scope: str = DEFAULT_SCOPE
    valid_from: str | None = None
    valid_until: str | None = None
    polarity: str = DEFAULT_POLARITY


@dataclass(frozen=True)
class NodeMetaResolved:
    object_id: str
    meta_version: int
    scope: str
    valid_from: str | None
    valid_until: str | None
    polarity: str
    anchor: Mapping[str, Any] | None
    warnings: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "object_id": self.object_id,
            "meta_version": self.meta_version,
            "scope": self.scope,
            "valid_from": self.valid_from,
            "valid_until": self.valid_until,
            "polarity": self.polarity,
            "anchor": dict(self.anchor) if self.anchor is not None else None,
            "warnings": [dict(item) for item in self.warnings],
        }


@dataclass(frozen=True)
class EdgeMetaResolved:
    object_id: str
    meta_version: int
    scope: str
    valid_from: str | None
    valid_until: str | None
    polarity: str
    warnings: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "object_id": self.object_id,
            "meta_version": self.meta_version,
            "scope": self.scope,
            "valid_from": self.valid_from,
            "valid_until": self.valid_until,
            "polarity": self.polarity,
            "warnings": [dict(item) for item in self.warnings],
        }


@dataclass(frozen=True)
class SidecarRebuildReport:
    status: str
    rebuilt_records: int
    objects: Mapping[str, Any]
    dropped_invalid: int
    defaulted_objects: int
    quarantined_path: str | None
    generated_at: str
    warnings: tuple[dict[str, Any], ...] = ()
    recovered_scene_anchors: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "rebuilt_records": self.rebuilt_records,
            "objects": dict(self.objects),
            "dropped_invalid": self.dropped_invalid,
            "defaulted_objects": self.defaulted_objects,
            "quarantined_path": self.quarantined_path,
            "generated_at": self.generated_at,
            "warnings": [dict(item) for item in self.warnings],
            "recovered_scene_anchors": self.recovered_scene_anchors,
        }


class SidecarFiles:
    """File-level sidecar store used inside the engine worker and by read facades."""

    def __init__(
        self,
        sidecar_dir: str | Path,
        *,
        scope_max_chars: int,
        clock: Clock | None = None,
    ) -> None:
        if isinstance(scope_max_chars, bool) or not isinstance(scope_max_chars, int) or scope_max_chars < 1:
            raise ValueError("scope_max_chars must be a positive integer")
        self._dir = Path(sidecar_dir)
        self._scope_max_chars = scope_max_chars
        self._clock = clock or SystemClock()
        self._write_lock = threading.RLock()

    @property
    def directory(self) -> Path:
        return self._dir

    @property
    def node_meta_path(self) -> Path:
        return self._dir / "node_meta.jsonl"

    @property
    def edge_meta_path(self) -> Path:
        return self._dir / "edge_meta.jsonl"

    # ------------------------------------------------------------------ reads
    def read_node_meta(self, node_id: str) -> NodeMetaResolved:
        effective, warnings, _ = self._scan_target("node_meta")
        record = effective.get(node_id)
        if record is None:
            return NodeMetaResolved(node_id, 0, DEFAULT_SCOPE, None, None, DEFAULT_POLARITY, None, tuple(warnings))
        return NodeMetaResolved(
            object_id=node_id,
            meta_version=int(record["meta_version"]),
            scope=str(record["scope"]),
            valid_from=record.get("valid_from"),
            valid_until=record.get("valid_until"),
            polarity=str(record["polarity"]),
            anchor=record.get("anchor"),
            warnings=tuple(warnings),
        )

    def read_edge_meta(self, edge_id: str) -> EdgeMetaResolved:
        effective, warnings, _ = self._scan_target("edge_meta")
        record = effective.get(edge_id)
        if record is None:
            return EdgeMetaResolved(edge_id, 0, DEFAULT_SCOPE, None, None, DEFAULT_POLARITY, tuple(warnings))
        return EdgeMetaResolved(
            object_id=edge_id,
            meta_version=int(record["meta_version"]),
            scope=str(record["scope"]),
            valid_from=record.get("valid_from"),
            valid_until=record.get("valid_until"),
            polarity=str(record["polarity"]),
            warnings=tuple(warnings),
        )

    # ------------------------------------------------------------------ validation
    def validate_node_meta(
        self,
        record: NodeMetaWrite,
        *,
        is_anchor: bool,
        anchor_kind: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(record, NodeMetaWrite):
            raise StorageError("E_SIDECAR_INVALID", "node meta must be a NodeMetaWrite")
        fields = self._validate_meta_values(
            object_id=record.object_id,
            scope=record.scope,
            valid_from=record.valid_from,
            valid_until=record.valid_until,
            polarity=record.polarity,
        )
        anchor = record.anchor
        if anchor is not None:
            if not is_anchor:
                raise StorageError("E_SIDECAR_INVALID", "anchor metadata is only allowed on anchor nodes")
            fields["anchor"] = self._validate_anchor(anchor, anchor_kind)
        else:
            fields["anchor"] = None
        return fields

    def validate_edge_meta(self, record: EdgeMetaWrite) -> dict[str, Any]:
        if not isinstance(record, EdgeMetaWrite):
            raise StorageError("E_SIDECAR_INVALID", "edge meta must be an EdgeMetaWrite")
        return self._validate_meta_values(
            object_id=record.object_id,
            scope=record.scope,
            valid_from=record.valid_from,
            valid_until=record.valid_until,
            polarity=record.polarity,
        )

    def _validate_meta_values(
        self,
        *,
        object_id: str,
        scope: Any,
        valid_from: Any,
        valid_until: Any,
        polarity: Any,
    ) -> dict[str, Any]:
        if not isinstance(object_id, str) or not object_id.strip():
            raise StorageError("E_SIDECAR_INVALID", "sidecar object_id must be a non-empty string")
        if not isinstance(scope, str) or not scope.strip() or len(scope.strip()) > self._scope_max_chars:
            raise StorageError(
                "E_SIDECAR_INVALID",
                "scope must be a non-empty string within node.scope.max_chars",
                details={"field": "scope", "max_chars": self._scope_max_chars},
            )
        from_dt = None
        until_dt = None
        try:
            if valid_from is not None:
                from_dt = parse_rfc3339_utc(valid_from)
            if valid_until is not None:
                until_dt = parse_rfc3339_utc(valid_until)
        except ValueError as exc:
            raise StorageError("E_SIDECAR_INVALID", str(exc)) from exc
        if from_dt is not None and until_dt is not None and not (from_dt < until_dt):
            raise StorageError("E_SIDECAR_INVALID", "valid_from must be earlier than valid_until")
        if polarity not in POLARITIES:
            raise StorageError(
                "E_SIDECAR_INVALID", f"polarity must be one of {POLARITIES}", details={"field": "polarity"}
            )
        return {
            "scope": scope.strip(),
            "valid_from": valid_from,
            "valid_until": valid_until,
            "polarity": polarity,
        }

    def _validate_anchor(self, anchor: Any, anchor_kind: str | None) -> dict[str, Any]:
        if not isinstance(anchor, Mapping):
            raise StorageError("E_SIDECAR_INVALID", "anchor metadata must be an object")
        allowed = {"kind", "bind_key", "binding"}
        unknown = sorted(set(anchor) - allowed)
        if unknown:
            raise StorageError("E_SIDECAR_INVALID", "anchor metadata has unknown keys", details={"keys": unknown})
        kind = anchor.get("kind")
        if kind not in ANCHOR_TITLES:
            raise StorageError("E_SIDECAR_INVALID", "anchor.kind is invalid", details={"field": "anchor.kind"})
        if anchor_kind is not None and kind != anchor_kind:
            raise StorageError(
                "E_SIDECAR_INVALID",
                "anchor.kind does not match the anchor node id",
                details={"expected": anchor_kind, "actual": kind},
            )
        bind_key = anchor.get("bind_key")
        if not isinstance(bind_key, str) or not bind_key.strip():
            raise StorageError("E_SIDECAR_INVALID", "anchor.bind_key must be a non-empty string")
        binding = anchor.get("binding")
        if not isinstance(binding, Mapping):
            raise StorageError("E_SIDECAR_INVALID", "anchor.binding must be an object")
        return {"kind": kind, "bind_key": bind_key, "binding": dict(binding)}

    # ------------------------------------------------------------------ writes (worker only)
    def next_node_meta_version(self, node_id: str) -> int:
        effective, _, _ = self._scan_target("node_meta")
        record = effective.get(node_id)
        return int(record["meta_version"]) + 1 if record else 1

    def next_edge_meta_version(self, edge_id: str) -> int:
        effective, _, _ = self._scan_target("edge_meta")
        record = effective.get(edge_id)
        return int(record["meta_version"]) + 1 if record else 1

    def append_node_meta_record(self, record: Mapping[str, Any]) -> None:
        self._append_line(self.node_meta_path, record)

    def append_edge_meta_record(self, record: Mapping[str, Any]) -> None:
        self._append_line(self.edge_meta_path, record)

    def _append_line(self, path: Path, record: Mapping[str, Any]) -> None:
        line = (canonical_json(dict(record)) + "\n").encode("utf-8")
        with self._write_lock:
            self._dir.mkdir(parents=True, exist_ok=True)
            prefix = b""
            if path.is_file() and path.stat().st_size > 0:
                with open(path, "rb") as reader:
                    reader.seek(-1, os.SEEK_END)
                    if reader.read(1) != b"\n":
                        prefix = b"\n"
            with open(path, "ab") as handle:
                if prefix:
                    handle.write(prefix)
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())

    # ------------------------------------------------------------------ rebuild
    def rebuild(
        self,
        store_log: Any,
        *,
        bank_dir: Path,
        node_ids: Sequence[str],
        edge_ids: Sequence[str],
        scenes: Sequence[Any],
    ) -> SidecarRebuildReport:
        generated = self._clock.now()
        generated_at = to_rfc3339_millis(generated)
        stamp = generated.strftime("%Y%m%dT%H%M%S%fZ")
        chain = store_log.verify_chain()
        existing_invalid = 0
        existing_warnings: list[dict[str, Any]] = []
        for target in ("node_meta", "edge_meta"):
            _, warnings, invalid = self._scan_target(target)
            existing_invalid += invalid
            existing_warnings.extend(warnings)
        if not store_log.logs_dir.is_dir() or not chain.ok:
            warning = {
                "code": "store_log_unavailable",
                "message": "store_log is unavailable or its hash chain is invalid; sidecar files left untouched",
            }
            return SidecarRebuildReport(
                status="degraded",
                rebuilt_records=0,
                objects={"node_meta": 0, "edge_meta": 0},
                dropped_invalid=existing_invalid,
                defaulted_objects=len(node_ids) + len(edge_ids),
                quarantined_path=None,
                generated_at=generated_at,
                warnings=tuple([warning] + existing_warnings),
                recovered_scene_anchors=0,
            )
        node_map: dict[str, dict[str, Any]] = {}
        edge_map: dict[str, dict[str, Any]] = {}
        node_rank: dict[str, tuple[int, int]] = {}
        edge_rank: dict[str, tuple[int, int]] = {}
        dropped_invalid = existing_invalid
        warnings: list[dict[str, Any]] = []
        for entry in store_log.read_all():
            if entry.event_type != "sidecar_meta_write":
                continue
            target = entry.extra.get("target")
            record = entry.extra.get("record")
            if target not in ("node_meta", "edge_meta") or not isinstance(record, Mapping):
                dropped_invalid += 1
                warnings.append({"code": "sidecar_log_record_invalid", "seq": entry.seq, "reason": "shape"})
                continue
            try:
                normalized, _ = self._validate_record(record, "node_meta" if target == "node_meta" else "edge_meta")
            except ValueError as exc:
                dropped_invalid += 1
                warnings.append(
                    {"code": "sidecar_log_record_invalid", "seq": entry.seq, "reason": str(exc)}
                )
                continue
            object_id = normalized["object_id"]
            version = int(normalized["meta_version"])
            if target == "node_meta":
                rank = (version, entry.seq)
                if object_id not in node_rank or rank >= node_rank[object_id]:
                    node_map[object_id] = normalized
                    node_rank[object_id] = rank
            else:
                rank = (version, entry.seq)
                if object_id not in edge_rank or rank >= edge_rank[object_id]:
                    edge_map[object_id] = normalized
                    edge_rank[object_id] = rank
        recovered_anchors = 0
        for scene in scenes:
            scene_id = _scene_field(scene, "scene_id")
            anchor_id = _scene_field(scene, "scene_anchor_id")
            workspace_path = _scene_field(scene, "workspace_path")
            updated_at = _scene_field(scene, "updated_at") or generated_at
            if not anchor_id:
                continue
            existing = node_map.get(anchor_id)
            if existing is not None and existing.get("anchor") is not None:
                continue
            base = existing or {
                "v": 1,
                "object_id": anchor_id,
                "meta_version": 0,
                "scope": DEFAULT_SCOPE,
                "valid_from": None,
                "valid_until": None,
                "polarity": DEFAULT_POLARITY,
                "updated_at": updated_at,
                "updated_by": "system:rebuild",
                "op_id": f"rebuild:scene:{scene_id}",
            }
            synthesized = dict(base)
            synthesized["meta_version"] = int(base.get("meta_version", 0)) + 1
            synthesized["anchor"] = {
                "kind": "scene",
                "bind_key": workspace_path,
                "binding": {"scene_id": scene_id, "workspace_path": workspace_path},
            }
            synthesized["updated_at"] = updated_at
            synthesized["updated_by"] = "system:rebuild"
            synthesized["op_id"] = f"rebuild:scene:{scene_id}"
            node_map[anchor_id] = synthesized
            recovered_anchors += 1
        quarantined_path: str | None = None
        existing_files = [path for path in (self.node_meta_path, self.edge_meta_path) if path.exists()]
        if existing_files:
            quarantine_root = bank_dir / "quarantine" / f"sidecar-{stamp}"
            suffix = 1
            while quarantine_root.exists():
                quarantine_root = bank_dir / "quarantine" / f"sidecar-{stamp}-{suffix}"
                suffix += 1
            quarantine_root.mkdir(parents=True, exist_ok=True)
            for path in existing_files:
                destination = quarantine_root / path.name
                shutil.move(str(path), str(destination))
            quarantined_path = quarantine_root.relative_to(bank_dir).as_posix()
        self._dir.mkdir(parents=True, exist_ok=True)
        self._write_rebuilt(self.node_meta_path, node_map)
        self._write_rebuilt(self.edge_meta_path, edge_map)
        node_id_set = set(node_ids)
        edge_id_set = set(edge_ids)
        defaulted = sum(1 for node_id in node_id_set if node_id not in node_map) + sum(
            1 for edge_id in edge_id_set if edge_id not in edge_map
        )
        return SidecarRebuildReport(
            status="ok",
            rebuilt_records=len(node_map) + len(edge_map),
            objects={"node_meta": len(node_map), "edge_meta": len(edge_map)},
            dropped_invalid=dropped_invalid,
            defaulted_objects=defaulted,
            quarantined_path=quarantined_path,
            generated_at=generated_at,
            warnings=tuple(warnings + existing_warnings),
            recovered_scene_anchors=recovered_anchors,
        )

    def _write_rebuilt(self, path: Path, records: Mapping[str, Mapping[str, Any]]) -> None:
        temp = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
        with open(temp, "w", encoding="utf-8", newline="\n") as handle:
            for object_id in sorted(records):
                handle.write(canonical_json(dict(records[object_id])) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)

    # ------------------------------------------------------------------ internals
    def _scan_target(
        self, target: str
    ) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], int]:
        path = self.node_meta_path if target == "node_meta" else self.edge_meta_path
        warnings: list[dict[str, Any]] = []
        effective: dict[str, dict[str, Any]] = {}
        if not path.is_file():
            return effective, warnings, 0
        try:
            data = path.read_bytes()
        except OSError as exc:
            warnings.append({"code": "sidecar_unreadable", "file": path.name, "reason": type(exc).__name__})
            return effective, warnings, 0
        invalid = 0
        offset = 0
        for line_no, raw_line in enumerate(data.splitlines(keepends=True), start=1):
            line_offset = offset
            offset += len(raw_line)
            if not raw_line.endswith(b"\n"):
                warnings.append(
                    {
                        "code": "sidecar_partial_tail",
                        "file": path.name,
                        "line_no": line_no,
                        "offset": line_offset,
                        "reason": "line without trailing newline",
                    }
                )
                continue
            try:
                payload = json.loads(raw_line.decode("utf-8"))
                record, unknown = self._validate_record(payload, target)
            except (UnicodeDecodeError, ValueError, TypeError) as exc:
                invalid += 1
                warnings.append(
                    {
                        "code": "sidecar_corrupt_line",
                        "file": path.name,
                        "line_no": line_no,
                        "offset": line_offset,
                        "reason": str(exc),
                    }
                )
                continue
            if unknown:
                warnings.append(
                    {
                        "code": "sidecar_unknown_key",
                        "file": path.name,
                        "line_no": line_no,
                        "object_id": record["object_id"],
                        "keys": unknown,
                    }
                )
            object_id = record["object_id"]
            existing = effective.get(object_id)
            if existing is None or int(record["meta_version"]) >= int(existing["meta_version"]):
                effective[object_id] = record
        return effective, warnings, invalid

    def _validate_record(self, payload: Any, target: str) -> tuple[dict[str, Any], list[str]]:
        if not isinstance(payload, Mapping):
            raise ValueError("record must be an object")
        for key in _COMMON_RECORD_FIELDS:
            if key not in payload:
                raise ValueError(f"missing field {key}")
        if payload.get("v") != 1:
            raise ValueError("unsupported sidecar format version")
        object_id = payload.get("object_id")
        if not isinstance(object_id, str) or not object_id.strip():
            raise ValueError("object_id must be a non-empty string")
        meta_version = payload.get("meta_version")
        if isinstance(meta_version, bool) or not isinstance(meta_version, int) or meta_version < 1:
            raise ValueError("meta_version must be a positive integer")
        for key in ("updated_at", "updated_by", "op_id"):
            if not isinstance(payload.get(key), str) or not payload[key].strip():
                raise ValueError(f"{key} must be a non-empty string")
        allowed = _NODE_META_FIELDS if target == "node_meta" else _EDGE_META_FIELDS
        unknown = sorted(
            key for key in payload if key not in _COMMON_RECORD_FIELDS and key not in allowed
        )
        scope = payload.get("scope", DEFAULT_SCOPE)
        if not isinstance(scope, str) or not scope.strip() or len(scope.strip()) > self._scope_max_chars:
            raise ValueError("scope is invalid")
        valid_from = payload.get("valid_from")
        valid_until = payload.get("valid_until")
        try:
            from_dt = parse_rfc3339_utc(valid_from) if valid_from is not None else None
            until_dt = parse_rfc3339_utc(valid_until) if valid_until is not None else None
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        if from_dt is not None and until_dt is not None and not (from_dt < until_dt):
            raise ValueError("valid_from must be earlier than valid_until")
        polarity = payload.get("polarity", DEFAULT_POLARITY)
        if polarity not in POLARITIES:
            raise ValueError("polarity is invalid")
        record: dict[str, Any] = {
            "v": 1,
            "object_id": object_id,
            "meta_version": int(meta_version),
            "scope": scope.strip(),
            "valid_from": valid_from,
            "valid_until": valid_until,
            "polarity": polarity,
            "updated_at": payload["updated_at"],
            "updated_by": payload["updated_by"],
            "op_id": payload["op_id"],
        }
        if target == "node_meta":
            anchor = payload.get("anchor")
            if anchor is None:
                record["anchor"] = None
            else:
                validated = self._validate_anchor(anchor, None)
                if not object_id.startswith("anchor:v1:"):
                    raise ValueError("anchor metadata is only allowed on anchor nodes")
                record["anchor"] = validated
        return record, unknown


def _scene_field(scene: Any, name: str) -> Any:
    if isinstance(scene, Mapping):
        return scene.get(name)
    return getattr(scene, name, None)
