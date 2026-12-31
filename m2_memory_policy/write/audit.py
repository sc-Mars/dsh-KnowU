"""Append-only gate audit log and derived gate_health counters (no store_log enum changes)."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping


def utc_now_rfc3339() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def append_jsonl(path: Path, record: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(record), ensure_ascii=False, separators=(",", ":")) + "\n"
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(line)
        handle.flush()


class GateAuditLog:
    """Per-bank append-only JSONL audit at ``{bank_dir}/logs/gate-audit.jsonl``."""

    def __init__(self, logs_dir: str | Path, *, clock: Callable[[], str] | None = None) -> None:
        self._logs_dir = Path(logs_dir)
        self._path = self._logs_dir / "gate-audit.jsonl"
        self._clock = clock or utc_now_rfc3339
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path

    def _append(self, event: Mapping[str, Any]) -> dict[str, Any]:
        record = dict(event)
        with self._lock:
            append_jsonl(self._path, record)
        return record

    def record_blocked(self, *, operation_id: str, stage: str, rule_ids: list[str]) -> dict[str, Any]:
        event = {
            "kind": "gate_blocked",
            "at": self._clock(),
            "operation_id": operation_id,
            "stage": stage,
            "rule_ids": list(rule_ids),
            "error_code": "E_CARD_GATE_BLOCKED",
            "gate_error": None,
            "warning_id": None,
        }
        return self._append(event)

    def record_fail_open(
        self,
        *,
        operation_id: str,
        stage: str,
        failed_stages: list[str],
        gate_error_code: str,
        gate_error_message: str,
        warning_id: str,
    ) -> dict[str, Any]:
        event = {
            "kind": "gate_fail_open_allowed",
            "at": self._clock(),
            "operation_id": operation_id,
            "stage": stage,
            "rule_ids": [],
            "error_code": None,
            "gate_error": {
                "failed_stages": list(failed_stages),
                "code": gate_error_code,
                "message": gate_error_message,
            },
            "warning_id": warning_id,
        }
        return self._append(event)

    def events(self) -> list[dict[str, Any]]:
        if not self._path.is_file():
            return []
        result: list[dict[str, Any]] = []
        with open(self._path, "r", encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    result.append(json.loads(line))
        return result

    def health(self) -> dict[str, Any]:
        events = self.events()
        blocked = [item for item in events if item.get("kind") == "gate_blocked"]
        fail_open = [item for item in events if item.get("kind") == "gate_fail_open_allowed"]
        last_fail_open = fail_open[-1] if fail_open else None
        last_stages: list[str] = []
        if last_fail_open is not None:
            gate_error = last_fail_open.get("gate_error") or {}
            last_stages = list(gate_error.get("failed_stages") or [])
        return {
            "business_blocked_total": len(blocked),
            "fail_open_allowed_total": len(fail_open),
            "last_fail_open_at": last_fail_open.get("at") if last_fail_open is not None else None,
            "last_failed_stages": last_stages,
        }

    def append_decision(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """Append a duplicate-decision audit record to the sibling decisions JSONL."""

        decision_record = dict(record)
        decision_record.setdefault("at", self._clock())
        target = self._logs_dir / "duplicate-decisions.jsonl"
        with self._lock:
            append_jsonl(target, decision_record)
        return decision_record
