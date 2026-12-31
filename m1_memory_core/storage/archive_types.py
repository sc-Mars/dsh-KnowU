"""Archive value objects owned by M1 (MS-API-03); orchestration lives in M3."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence


@dataclass(frozen=True)
class ConfirmationRef:
    """Engine-issued confirmation reference (never contains the raw token)."""

    preview_id: str
    confirmed_by: str
    confirmed_at: str
    token_ref: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "preview_id": self.preview_id,
            "confirmed_by": self.confirmed_by,
            "confirmed_at": self.confirmed_at,
            "token_ref": self.token_ref,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ConfirmationRef":
        return cls(
            preview_id=str(value.get("preview_id", "")),
            confirmed_by=str(value.get("confirmed_by", "")),
            confirmed_at=str(value.get("confirmed_at", "")),
            token_ref=str(value.get("token_ref", "")),
        )


@dataclass(frozen=True)
class ArchiveRequest:
    target_kind: str
    target_ids: Sequence[str]
    operation_id: str
    batch_id: str
    reason_code: str | None = None
    confirmation: ConfirmationRef | Mapping[str, Any] | None = None

    def confirmation_ref(self) -> ConfirmationRef | None:
        if self.confirmation is None:
            return None
        if isinstance(self.confirmation, ConfirmationRef):
            return self.confirmation
        if isinstance(self.confirmation, Mapping):
            return ConfirmationRef.from_dict(self.confirmation)
        raise ValueError("confirmation must be ConfirmationRef, mapping or None")


@dataclass(frozen=True)
class ArchivePreview:
    preview_id: str
    action: str
    target_kind: str
    targets: tuple[dict[str, Any], ...]
    target_ids: tuple[str, ...]
    reversible: bool
    effects: tuple[str, ...]
    restore_hint: str
    unchanged: tuple[str, ...]
    expires_at: str
    confirmation_token: str
    confirmation_token_ref: str | None = None

    def to_dict(self, *, include_token: bool = True) -> dict[str, Any]:
        result: dict[str, Any] = {
            "preview_id": self.preview_id,
            "action": self.action,
            "target_kind": self.target_kind,
            "targets": [dict(item) for item in self.targets],
            "target_ids": list(self.target_ids),
            "reversible": self.reversible,
            "effects": list(self.effects),
            "restore_hint": self.restore_hint,
            "unchanged": list(self.unchanged),
            "expires_at": self.expires_at,
            "confirmation_token_ref": self.confirmation_token_ref,
        }
        if include_token:
            result["confirmation_token"] = self.confirmation_token
        return result


@dataclass(frozen=True)
class ArchiveItemReceipt:
    object_kind: str
    object_id: str
    status: str
    idempotent: bool
    warnings: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "object_kind": self.object_kind,
            "object_id": self.object_id,
            "status": self.status,
            "idempotent": self.idempotent,
            "warnings": [dict(item) for item in self.warnings],
        }


@dataclass(frozen=True)
class ArchiveReceipt:
    object_kind: str
    object_id: str | None
    status: str | None
    batch_id: str
    operation_id: str
    idempotent: bool
    warnings: tuple[dict[str, Any], ...] = ()
    items: tuple[ArchiveItemReceipt, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "object_kind": self.object_kind,
            "object_id": self.object_id,
            "status": self.status,
            "batch_id": self.batch_id,
            "operation_id": self.operation_id,
            "idempotent": self.idempotent,
            "warnings": [dict(item) for item in self.warnings],
            "items": [item.to_dict() for item in self.items],
        }


RestoreReceipt = ArchiveReceipt


@dataclass(frozen=True)
class BatchRollbackItem:
    object_kind: str
    object_id: str
    result: str
    error: Mapping[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "object_kind": self.object_kind,
            "object_id": self.object_id,
            "result": self.result,
            "error": dict(self.error) if self.error is not None else None,
        }


@dataclass(frozen=True)
class BatchRollbackReceipt:
    batch_id: str
    rollback_batch_id: str
    rollback_of_batch_id: str
    items: tuple[BatchRollbackItem, ...]
    counts: Mapping[str, int]
    warnings: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "rollback_batch_id": self.rollback_batch_id,
            "rollback_of_batch_id": self.rollback_of_batch_id,
            "items": [item.to_dict() for item in self.items],
            "counts": dict(self.counts),
            "warnings": [dict(item) for item in self.warnings],
        }
