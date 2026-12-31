"""M4 settings tool channel (CE-03) over the M2 parameter registry + override file.

Reads/list/history are served from the single M2 registry and the effective
ParameterStore. Writes always validate against the registry (via a throwaway
ParameterStore over a candidate override file), back up and atomically replace
the external override file, append an audit line, and reload hot values.
Switch-like / safety-relevant keys require a one-time confirmation token
(preview -> settings_confirm) per the frozen runtime contract M-52.
"""

from __future__ import annotations

import json
import os
import secrets
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from m2_memory_policy.parameters import ParameterError, ParameterStore, load_registry_document
from m4_channels_hosts.mcp import ToolError

_DANGEROUS_EXACT = {
    "reference.readback.verify_host",
    "inject.visible_enabled",
    "inject.source_allow",
    "gate.fail_open.enabled",
    "mcp.tools.memory_feedback.enabled",
}
_DANGEROUS_SUBSTRINGS = ("capture", "verify_host", "fail_open", ".enabled")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _backup_stamp() -> str:
    now = datetime.now(timezone.utc)
    iso = now.isoformat(timespec="milliseconds").split("+")[0]
    return iso.replace("-", "").replace(":", "").replace(".", "") + "Z"


def _is_sensitive(key: str) -> bool:
    lowered = key.lower()
    return any(token in lowered for token in ("token", "secret", "password", "apikey", "api_key"))


def _requires_confirmation(key: str) -> bool:
    if key in _DANGEROUS_EXACT:
        return True
    return any(part in key for part in _DANGEROUS_SUBSTRINGS)


class SettingsService:
    def __init__(
        self,
        parameters: ParameterStore,
        *,
        audit_path: str | Path,
        clock: Any = time.time,
    ) -> None:
        self._parameters = parameters
        self._audit_path = Path(audit_path)
        self._clock = clock
        self._registry = load_registry_document()
        self._specs = {spec["key"]: spec for spec in self._registry["keys"]}
        self._pending: dict[str, dict[str, Any]] = {}
        self._previous: dict[str, Any] = {}

    # ------------------------------------------------------------------ helpers
    @property
    def overrides_path(self) -> Path | None:
        source = self._parameters.source_path
        return Path(source) if source else None

    def _spec(self, key: Any) -> Mapping[str, Any]:
        if not isinstance(key, str) or key not in self._specs:
            raise ToolError("SETTINGS_KEY_NOT_FOUND", f"未外置或未知的设置键：{key}")
        spec = self._specs[key]
        if not spec.get("v1_active"):
            raise ToolError("SETTINGS_KEY_NOT_FOUND", f"设置键 {key} 在 V1 未启用")
        return spec

    def _current(self, key: str) -> Any:
        try:
            return self._parameters.get(key)
        except ParameterError as exc:
            raise ToolError("SETTINGS_KEY_NOT_FOUND", f"设置键 {key} 当前不可读取（{exc.code}）") from exc

    def _read_overrides_document(self) -> dict[str, Any]:
        path = self.overrides_path
        if path is None or not path.exists():
            return {"schema_version": 1, "overrides": {}}
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ToolError("SETTINGS_FILE_INVALID", "外置参数覆盖文件不可读或不是合法 JSON") from exc
        if not isinstance(document, dict) or document.get("schema_version") != 1 or not isinstance(document.get("overrides"), dict):
            raise ToolError("SETTINGS_FILE_INVALID", "外置参数覆盖文件必须是 {schema_version:1, overrides:{...}}")
        return {"schema_version": 1, "overrides": dict(document["overrides"])}

    @staticmethod
    def _validate_candidate(path: Path, overrides: Mapping[str, Any]) -> None:
        document = {"schema_version": 1, "overrides": dict(overrides)}
        candidate = path.parent / f".knowu.tmp.params.{os.getpid()}.{secrets.token_hex(4)}"
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            candidate.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
            ParameterStore(candidate)
        except ParameterError as exc:
            details = dict(exc.details)
            if exc.code == "PARAM_NOT_V1_ACTIVE":
                raise ToolError("SETTINGS_KEY_NOT_FOUND", f"设置键未在 V1 启用：{details.get('key')}") from exc
            if exc.code == "PARAM_READ_ONLY":
                raise ToolError("SETTINGS_READ_ONLY", f"设置键不可通过覆盖写入：{details.get('key')}") from exc
            if exc.code == "PARAM_UNKNOWN_KEY":
                raise ToolError("SETTINGS_KEY_NOT_FOUND", f"未知设置键：{details.get('key')}") from exc
            raise ToolError(
                "SETTINGS_INVALID_VALUE",
                f"设置值不满足参数约束（{exc.code}）",
                details={"key": details.get("key"), "expected": details.get("expected"), "actual": details.get("actual")},
            ) from exc
        finally:
            try:
                candidate.unlink()
            except OSError:
                pass

    def _atomic_write_overrides(self, document: Mapping[str, Any]) -> list[str]:
        path = self.overrides_path
        if path is None:
            raise ToolError("SETTINGS_FILE_INVALID", "当前参数源没有外置覆盖文件路径，无法写入设置")
        backups: list[str] = []
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            backup = path.with_name(f"{path.name}.bak_knowu_{_backup_stamp()}")
            counter = 1
            while backup.exists():
                backup = path.with_name(f"{path.name}.bak_knowu_{_backup_stamp()}-{counter}")
                counter += 1
            backup.write_bytes(path.read_bytes())
            backups.append(str(backup))
        payload = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        fd, temp_name = tempfile.mkstemp(prefix=f".knowu.tmp.{path.name}.", dir=str(path.parent))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, path)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
        return backups

    def _append_audit(self, entry: Mapping[str, Any]) -> None:
        try:
            self._audit_path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(dict(entry), ensure_ascii=False, sort_keys=True) + "\n"
            with open(self._audit_path, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError:
            pass  # audit failure never masks a committed parameter write

    def _item(self, key: str) -> dict[str, Any]:
        spec = self._specs[key]
        sensitive = _is_sensitive(key)
        current = self._current(key)
        if sensitive and current is not None:
            current = "***"
        constraints = spec.get("constraints") or {}
        return {
            "key": key,
            "type": spec["type"],
            "default": "***" if sensitive else spec["default"],
            "current": current,
            "description": spec["description"],
            "constraints": constraints,
            "range": spec.get("contract_constraints") or "",
            "group": spec.get("group"),
            "status": spec.get("status"),
            "reloadable": spec.get("reloadable"),
            "wired": bool(spec.get("wired", True)),
            "writable_by": "mcp:settings_set" if spec.get("overridable") else None,
            "overridable": bool(spec.get("overridable")),
            "access": "controlled-write" if spec.get("overridable") else "read-only",
            "confirm_required": _requires_confirmation(key),
            "sensitive": sensitive,
            "source": self._parameters.source_path or "registry-default",
        }

    def _apply_value(self, key: str, value: Any, *, request_id: str | None, actor: str) -> dict[str, Any]:
        spec = self._spec(key)
        if not spec.get("overridable"):
            raise ToolError("SETTINGS_READ_ONLY", f"设置键 {key} 不可覆盖（只读参数）")
        document = self._read_overrides_document()
        overrides = dict(document["overrides"])
        old = self._current(key)
        rule_version_bump = self._bump_rule_version(overrides, key, old, value)
        overrides[key] = value
        path = self.overrides_path
        if path is None:
            raise ToolError("SETTINGS_FILE_INVALID", "当前参数源没有外置覆盖文件路径")
        self._validate_candidate(path, overrides)
        backups = self._atomic_write_overrides({"schema_version": 1, "overrides": overrides})
        warnings = self._parameters.reload()
        self._previous[key] = old
        restart_required = spec.get("reloadable") != "hot"
        effective = self._current(key)
        entry = {
            "at": _utc_now(),
            "action": "set",
            "key": key,
            "old": old,
            "new": value,
            "actor": actor,
            "request_id": request_id,
            "source": "mcp:settings_set",
            "backups": backups,
            "rule_version_bump": rule_version_bump,
        }
        self._append_audit(entry)
        return {
            "ok": True,
            "key": key,
            "old": old,
            "value": value,
            "effective_current": effective,
            "restart_required": bool(restart_required and effective != value),
            "backups": backups,
            "warnings": [warning.to_dict() for warning in warnings if warning.code == "PARAM_RESTART_REQUIRED"],
            "request_id": request_id,
            "rule_version_after": self._current("note_taking.rule_version"),
            "rule_version_bumped": bool(rule_version_bump),
        }

    def _bump_rule_version(
        self,
        overrides: dict[str, Any],
        key: Any,
        old: Any,
        new: Any,
    ) -> dict[str, Any] | None:
        """Auto-increment note_taking.rule_version when another note_taking.* value changes."""

        if (
            not isinstance(key, str)
            or not key.startswith("note_taking.")
            or key == "note_taking.rule_version"
            or old == new
        ):
            return None
        current = self._current("note_taking.rule_version")
        if isinstance(current, bool) or not isinstance(current, int):
            return None
        overrides["note_taking.rule_version"] = current + 1
        return {"old": current, "new": current + 1}

    def _issue_confirmation(self, key: str, value: Any, current: Any, request_id: str | None) -> dict[str, Any]:
        token = f"setc_{secrets.token_urlsafe(18)}"
        # Tokens are process-local, single-use and bound to key/value/current; restarting the engine
        # invalidates all outstanding confirmations (no fixed TTL policy is hardcoded here).
        self._pending[token] = {"key": key, "value": value, "current": current, "request_id": request_id}
        return {"confirm_token": token, "key": key, "value": value, "requires_confirmation": True}

    # ------------------------------------------------------------------ tool handlers
    def list(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        keys = [spec["key"] for spec in self._registry["keys"] if spec.get("v1_active")]
        return {"items": [self._item(key) for key in keys], "total": len(keys)}

    def get(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        key = arguments.get("key")
        self._spec(key)
        assert isinstance(key, str)
        return {"item": self._item(key), **self._item(key)}

    def history(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        key = arguments.get("key")
        self._spec(key)
        limit = arguments.get("limit", 20)
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ToolError("invalid_argument", "limit 必须是正整数")
        items: list[dict[str, Any]] = []
        try:
            with open(self._audit_path, "r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if entry.get("key") == key:
                        items.append(entry)
        except FileNotFoundError:
            items = []
        except OSError as exc:
            raise ToolError("internal_error", f"设置审计不可读（{type(exc).__name__}）") from exc
        return {"key": key, "items": items[-limit:], "total": len(items)}

    def set(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        key = arguments.get("key")
        spec = self._spec(key)
        assert isinstance(key, str)
        if not spec.get("overridable"):
            raise ToolError("SETTINGS_READ_ONLY", f"设置键 {key} 不可覆盖（只读参数）")
        if "value" not in arguments:
            raise ToolError("invalid_argument", "settings_set 需要 value")
        value = arguments["value"]
        current = self._current(key)
        if "expected_current" in arguments and arguments["expected_current"] is not None:
            if arguments["expected_current"] != current:
                raise ToolError(
                    "CONFLICT",
                    "expected_current 与当前值不一致（未写入）",
                    details={"key": key, "expected": arguments["expected_current"], "actual": current},
                )
        token = arguments.get("confirm_token")
        request_id = arguments.get("request_id")
        if _requires_confirmation(key):
            if not isinstance(token, str) or token not in self._pending:
                if token:
                    raise ToolError("CONFIRMATION_INVALID", "confirm_token 无效、已过期或已使用；零状态变更")
                challenge = self._issue_confirmation(key, value, current, request_id)
                raise ToolError(
                    "confirmation_required",
                    "该设置键需要二次确认：先向用户说明改动、影响与回退，再由用户确认后用 settings_confirm（或带 confirm_token 的 settings_set）执行",
                    details={**challenge, "requires_confirmation": True},
                )
            pending = self._pending.pop(token)
            if pending["key"] != key or pending["value"] != value:
                raise ToolError("CONFIRMATION_INVALID", "confirm_token 绑定的 key/value 与本次请求不一致；零状态变更")
            request_id = pending.get("request_id") or request_id
        return self._apply_value(key, value, request_id=request_id, actor="mcp:settings_set")

    def confirm(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        token = arguments.get("confirm_token")
        if not isinstance(token, str) or token not in self._pending:
            raise ToolError("CONFIRMATION_INVALID", "confirm_token 无效、已过期或已使用；零状态变更")
        pending = self._pending.get(token)
        assert pending is not None
        if "value" in arguments and arguments["value"] is not None and arguments["value"] != pending["value"]:
            raise ToolError("CONFIRMATION_INVALID", "value 与首次写入不一致；零状态变更")
        if arguments.get("request_id") and pending.get("request_id") and arguments["request_id"] != pending["request_id"]:
            raise ToolError("CONFIRMATION_INVALID", "request_id 与首次写入不一致；零状态变更")
        self._pending.pop(token)
        return self._apply_value(pending["key"], pending["value"], request_id=pending.get("request_id"), actor="mcp:settings_confirm")

    def reset(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        key = arguments.get("key")
        spec = self._spec(key)
        assert isinstance(key, str)
        if not spec.get("overridable"):
            raise ToolError("SETTINGS_READ_ONLY", f"设置键 {key} 不可覆盖（只读参数）")
        target = arguments.get("to", "default")
        if target not in ("default", "previous"):
            raise ToolError("invalid_argument", "to 只能是 default 或 previous")
        current = self._current(key)
        document = self._read_overrides_document()
        overrides = dict(document["overrides"])
        if target == "default":
            overrides.pop(key, None)
            target_value = spec.get("default")
        else:
            if key not in self._previous:
                raise ToolError("CONFLICT", "没有可回滚的上一值")
            overrides[key] = self._previous[key]
            target_value = self._previous[key]
        path = self.overrides_path
        if path is None:
            raise ToolError("SETTINGS_FILE_INVALID", "当前参数源没有外置覆盖文件路径")
        rule_version_bump = self._bump_rule_version(overrides, key, current, target_value)
        self._validate_candidate(path, overrides)
        backups = self._atomic_write_overrides({"schema_version": 1, "overrides": overrides})
        warnings = self._parameters.reload()
        effective = self._current(key)
        self._append_audit(
            {"at": _utc_now(), "action": f"reset:{target}", "key": key, "old": current, "new": effective, "actor": "mcp:settings_reset", "source": "mcp:settings_reset", "backups": backups}
        )
        return {
            "ok": True,
            "key": key,
            "old": current,
            "effective_current": effective,
            "reset_to": target,
            "restart_required": spec.get("reloadable") != "hot" and effective != current,
            "backups": backups,
            "warnings": [warning.to_dict() for warning in warnings if warning.code == "PARAM_RESTART_REQUIRED"],
            "rule_version_after": self._current("note_taking.rule_version"),
            "rule_version_bumped": bool(rule_version_bump),
        }


__all__ = ["SettingsService"]
