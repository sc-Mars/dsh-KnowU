"""Append-only archive operation ledger for operation_id payload binding and receipt replay."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Mapping

from m1_memory_core.storage import canonical_json


class OperationLedger:
    def __init__(self, bank_dir: str | Path) -> None:
        self._path = Path(bank_dir) / "logs" / "archive-operations.jsonl"
        self._lock = threading.RLock()
        self._records: dict[str, dict[str, Any]] = {}
        self._load()

    @property
    def path(self) -> Path:
        return self._path

    def get(self, operation_id: str) -> dict[str, Any] | None:
        with self._lock:
            record = self._records.get(operation_id)
            return dict(record) if record is not None else None

    def append(
        self,
        *,
        operation_id: str,
        action: str,
        payload_hash: str,
        receipt: Mapping[str, Any],
        at: str,
    ) -> None:
        record = {
            "operation_id": operation_id,
            "action": action,
            "payload_hash": payload_hash,
            "receipt": dict(receipt),
            "at": at,
        }
        line = (canonical_json(record) + "\n").encode("utf-8")
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._path, "ab") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
            self._records[operation_id] = record

    def _load(self) -> None:
        if not self._path.is_file():
            return
        try:
            data = self._path.read_bytes()
        except OSError:
            return
        for raw_line in data.splitlines():
            try:
                record = json.loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if isinstance(record, dict) and isinstance(record.get("operation_id"), str):
                self._records[record["operation_id"]] = record
