"""Append-only segmented JSONL operation log with a sha256 hash chain."""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

from .clock import Clock, SystemClock, to_rfc3339_millis
from .errors import StorageError
from .pure import GENESIS_PREV_HASH, canonical_json, sha256_hex

_SEGMENT_RE = re.compile(r"^store-(\d{6})\.jsonl$")


@dataclass(frozen=True)
class StoreLogEntry:
    seq: int
    op_id: str
    tx_id: str
    event_type: str
    object_kind: str
    object_id: str
    before: Mapping[str, Any] | None
    after: Mapping[str, Any] | None
    actor_kind: str
    actor_id: str
    at: str
    extra: Mapping[str, Any]
    prev_hash: str
    entry_hash: str
    pointer_refs: tuple[str, ...] | None = None

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "seq": self.seq,
            "op_id": self.op_id,
            "tx_id": self.tx_id,
            "event_type": self.event_type,
            "object_kind": self.object_kind,
            "object_id": self.object_id,
            "before": dict(self.before) if self.before is not None else None,
            "after": dict(self.after) if self.after is not None else None,
            "actor_kind": self.actor_kind,
            "actor_id": self.actor_id,
            "at": self.at,
            "extra": dict(self.extra),
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
        }
        if self.pointer_refs is not None:
            result["pointer_refs"] = list(self.pointer_refs)
        return result


@dataclass(frozen=True)
class LogVerificationReport:
    ok: bool
    entries: int
    last_seq: int
    last_hash: str
    issues: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class StoreLogDraft:
    """One pending audit entry produced inside a write transaction."""

    event_type: str
    object_kind: str
    object_id: str
    before: Mapping[str, Any] | None = None
    after: Mapping[str, Any] | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)
    pointer_refs: tuple[str, ...] | None = None
    actor_kind: str | None = None
    actor_id: str | None = None


class StoreLog:
    """Read/verify facade plus internal append used only by the engine worker thread."""

    def __init__(
        self,
        logs_dir: str | Path,
        *,
        segment_max_bytes: int,
        clock: Clock | None = None,
    ) -> None:
        self._logs_dir = Path(logs_dir)
        if isinstance(segment_max_bytes, bool) or not isinstance(segment_max_bytes, int) or segment_max_bytes < 1:
            raise ValueError("segment_max_bytes must be a positive integer")
        self._segment_max_bytes = segment_max_bytes
        self._clock = clock or SystemClock()
        self._lock = threading.RLock()
        self._next_seq = 1
        self._last_hash = GENESIS_PREV_HASH
        self._current_no = 0
        self._current_size = 0
        self._tail_partial = False
        self._force_new_segment = False
        self._segments: list[Path] = []
        self._load_state()

    # ------------------------------------------------------------------ public (read/verify)
    @property
    def logs_dir(self) -> Path:
        return self._logs_dir

    @property
    def next_seq(self) -> int:
        return self._next_seq

    @property
    def last_hash(self) -> str:
        return self._last_hash

    def segment_paths(self) -> tuple[Path, ...]:
        return tuple(sorted(self._list_segments()))

    def scan(self) -> tuple[list[StoreLogEntry], list[dict[str, Any]]]:
        entries: list[StoreLogEntry] = []
        issues: list[dict[str, Any]] = []
        for path in self._list_segments():
            try:
                data = path.read_bytes()
            except OSError as exc:
                issues.append(
                    {
                        "code": "store_log_unreadable",
                        "segment": path.name,
                        "reason": type(exc).__name__,
                    }
                )
                continue
            offset = 0
            for line_no, raw_line in enumerate(data.splitlines(keepends=True), start=1):
                line_offset = offset
                offset += len(raw_line)
                if not raw_line.endswith(b"\n"):
                    issues.append(
                        {
                            "code": "store_log_partial_tail",
                            "segment": path.name,
                            "line_no": line_no,
                            "offset": line_offset,
                            "reason": "line without trailing newline",
                        }
                    )
                    continue
                try:
                    payload = json.loads(raw_line.decode("utf-8"))
                    entry = self._entry_from_dict(payload)
                except (UnicodeDecodeError, ValueError, KeyError, TypeError) as exc:
                    issues.append(
                        {
                            "code": "store_log_corrupt_line",
                            "segment": path.name,
                            "line_no": line_no,
                            "offset": line_offset,
                            "reason": type(exc).__name__,
                        }
                    )
                    continue
                entries.append(entry)
        return entries, issues

    def read_all(self) -> Iterator[StoreLogEntry]:
        entries, _ = self.scan()
        yield from entries

    def find_by_op(self, operation_id: str) -> list[StoreLogEntry]:
        return [entry for entry in self.read_all() if entry.op_id == operation_id]

    def verify_chain(self) -> LogVerificationReport:
        entries, issues = self.scan()
        previous_hash = GENESIS_PREV_HASH
        expected_seq = 1
        for entry in entries:
            if entry.seq != expected_seq:
                issues.append(
                    {
                        "code": "store_log_seq_gap",
                        "seq": entry.seq,
                        "expected": expected_seq,
                    }
                )
            if entry.prev_hash != previous_hash:
                issues.append(
                    {
                        "code": "store_log_hash_chain_break",
                        "seq": entry.seq,
                        "expected_prev": previous_hash,
                        "actual_prev": entry.prev_hash,
                    }
                )
            payload = entry.to_dict()
            recorded_hash = payload.pop("entry_hash")
            recomputed = sha256_hex(canonical_json(payload))
            if recomputed != recorded_hash:
                issues.append(
                    {
                        "code": "store_log_entry_hash_mismatch",
                        "seq": entry.seq,
                        "recorded": recorded_hash,
                        "recomputed": recomputed,
                    }
                )
            previous_hash = recorded_hash
            expected_seq = entry.seq + 1
        return LogVerificationReport(
            ok=not issues,
            entries=len(entries),
            last_seq=entries[-1].seq if entries else 0,
            last_hash=entries[-1].entry_hash if entries else GENESIS_PREV_HASH,
            issues=tuple(issues),
        )

    # --------------------------------------------------------------- internal (engine worker)
    def append_draft(
        self,
        draft: StoreLogDraft,
        *,
        op_id: str,
        tx_id: str,
        at: str,
        actor_kind: str,
        actor_id: str,
    ) -> StoreLogEntry:
        """Append one complete line (O_APPEND + fsync); only the single writer calls this."""

        with self._lock:
            seq = self._next_seq
            entry_fields: dict[str, Any] = {
                "seq": seq,
                "op_id": op_id,
                "tx_id": tx_id,
                "event_type": draft.event_type,
                "object_kind": draft.object_kind,
                "object_id": draft.object_id,
                "before": dict(draft.before) if draft.before is not None else None,
                "after": dict(draft.after) if draft.after is not None else None,
                "actor_kind": draft.actor_kind or actor_kind,
                "actor_id": draft.actor_id or actor_id,
                "at": at,
                "extra": dict(draft.extra),
                "prev_hash": self._last_hash,
            }
            if draft.pointer_refs is not None:
                entry_fields["pointer_refs"] = list(draft.pointer_refs)
            entry_hash = sha256_hex(canonical_json(entry_fields))
            entry_fields["entry_hash"] = entry_hash
            line = (json.dumps(entry_fields, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode(
                "utf-8"
            )
            self._logs_dir.mkdir(parents=True, exist_ok=True)
            previous_no = self._current_no
            previous_size = self._current_size
            segment_no = self._choose_segment(len(line))
            path = self._segment_path(segment_no)
            try:
                with open(path, "ab") as handle:
                    handle.write(line)
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError:
                self._force_new_segment = True
                raise
            self._current_no = segment_no
            if segment_no == previous_no:
                self._current_size = previous_size + len(line)
            else:
                try:
                    self._current_size = path.stat().st_size
                except OSError:
                    self._current_size = len(line)
            self._tail_partial = False
            self._next_seq = seq + 1
            self._last_hash = entry_hash
            self._segments = self._list_segments()
            return self._entry_from_dict(entry_fields)

    # --------------------------------------------------------------- internals
    def _load_state(self) -> None:
        self._logs_dir.mkdir(parents=True, exist_ok=True)
        entries, _ = self.scan()
        if entries:
            last = entries[-1]
            self._next_seq = last.seq + 1
            self._last_hash = last.entry_hash
        segments = self._list_segments()
        self._segments = segments
        if segments:
            last_path = segments[-1]
            match = _SEGMENT_RE.match(last_path.name)
            self._current_no = int(match.group(1)) if match else 0
            try:
                self._current_size = last_path.stat().st_size
                if self._current_size > 0:
                    with open(last_path, "rb") as handle:
                        handle.seek(-1, os.SEEK_END)
                        self._tail_partial = handle.read(1) != b"\n"
            except OSError:
                self._current_size = 0
                self._tail_partial = False

    def _list_segments(self) -> list[Path]:
        if not self._logs_dir.is_dir():
            return []
        numbered: list[tuple[int, Path]] = []
        for path in self._logs_dir.iterdir():
            if not path.is_file():
                continue
            match = _SEGMENT_RE.match(path.name)
            if match:
                numbered.append((int(match.group(1)), path))
        numbered.sort(key=lambda item: item[0])
        return [path for _, path in numbered]

    def _segment_path(self, number: int) -> Path:
        return self._logs_dir / f"store-{number:06d}.jsonl"

    def _choose_segment(self, line_size: int) -> int:
        if self._current_no == 0:
            self._force_new_segment = False
            return 1
        if (
            self._tail_partial
            or self._force_new_segment
            or (self._current_size > 0 and self._current_size + line_size > self._segment_max_bytes)
        ):
            existing = self._list_segments()
            highest = 0
            for path in existing:
                match = _SEGMENT_RE.match(path.name)
                if match:
                    highest = max(highest, int(match.group(1)))
            self._force_new_segment = False
            self._tail_partial = False
            self._current_size = 0
            self._current_no = highest
            return highest + 1
        return self._current_no

    def _entry_from_dict(self, payload: Mapping[str, Any]) -> StoreLogEntry:
        required = (
            "seq",
            "op_id",
            "tx_id",
            "event_type",
            "object_kind",
            "object_id",
            "actor_kind",
            "actor_id",
            "at",
            "prev_hash",
            "entry_hash",
        )
        for key in required:
            if key not in payload:
                raise KeyError(f"missing store log field {key}")
        pointer_refs = payload.get("pointer_refs")
        return StoreLogEntry(
            seq=int(payload["seq"]),
            op_id=str(payload["op_id"]),
            tx_id=str(payload["tx_id"]),
            event_type=str(payload["event_type"]),
            object_kind=str(payload["object_kind"]),
            object_id=str(payload["object_id"]),
            before=dict(payload["before"]) if payload.get("before") is not None else None,
            after=dict(payload["after"]) if payload.get("after") is not None else None,
            actor_kind=str(payload["actor_kind"]),
            actor_id=str(payload["actor_id"]),
            at=str(payload["at"]),
            extra=dict(payload.get("extra") or {}),
            prev_hash=str(payload["prev_hash"]),
            entry_hash=str(payload["entry_hash"]),
            pointer_refs=tuple(pointer_refs) if pointer_refs is not None else None,
        )
