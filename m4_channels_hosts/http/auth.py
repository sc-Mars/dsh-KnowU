"""External internal-token file: first-run random generation, constant-time verification."""

from __future__ import annotations

import hmac
import os
import secrets
import threading
import uuid
from enum import Enum
from pathlib import Path

from m4_channels_hosts.runtime import RuntimeChannelError

_LEGACY_LITERAL = "1"
_TOKEN_LABEL = "<data_root>/internal_token"


class _TokenFileSettings(Enum):
    """File-format constants (protocol/crypto fixed sizes, not tunable business parameters)."""

    TOKEN_BYTES = 32
    OWNER_ONLY_MODE = 0o600


class InternalTokenStore:
    """Owns ``{data_root}/internal_token``; the token never appears in logs or responses."""

    def __init__(self, token_file: str | Path) -> None:
        self._path = Path(token_file)
        self._lock = threading.Lock()
        self._token: str | None = None

    @property
    def path(self) -> Path:
        return self._path

    def ensure_token(self) -> str:
        with self._lock:
            if self._token is not None:
                return self._token
            if self._path.exists():
                try:
                    token = self._path.read_text(encoding="utf-8").strip()
                except OSError as exc:
                    raise RuntimeChannelError(
                        "internal_token_invalid",
                        f"内部 token 文件 {_TOKEN_LABEL} 无法读取",
                    ) from exc
                if not token:
                    raise RuntimeChannelError(
                        "internal_token_invalid",
                        f"内部 token 文件 {_TOKEN_LABEL} 为空；请删除后由引擎重新生成",
                    )
                if token == _LEGACY_LITERAL:
                    raise RuntimeChannelError(
                        "internal_token_invalid",
                        f"内部 token 文件 {_TOKEN_LABEL} 仍是旧版固定字面值；请删除后由引擎重新生成随机 token",
                    )
                self._token = token
                return token
            token = secrets.token_urlsafe(_TokenFileSettings.TOKEN_BYTES.value)
            self._write_new_token(token)
            self._token = token
            return token

    def _write_new_token(self, token: str) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            temp = self._path.parent / f".{self._path.name}.{uuid.uuid4().hex}.tmp"
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            descriptor = os.open(temp, flags, _TokenFileSettings.OWNER_ONLY_MODE.value)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write(token + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp, self._path)
            except BaseException:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            try:
                os.chmod(self._path, _TokenFileSettings.OWNER_ONLY_MODE.value)
            except OSError:
                pass
        except OSError as exc:
            raise RuntimeChannelError(
                "internal_token_invalid",
                f"无法创建内部 token 文件 {_TOKEN_LABEL}",
                details={"reason": type(exc).__name__},
            ) from exc

    def matches(self, candidate: str) -> bool:
        token = self.ensure_token()
        return hmac.compare_digest(candidate.encode("utf-8"), token.encode("utf-8"))
