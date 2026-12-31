"""Host presence/configuration descriptors for the selfcheck (V1 primary host: dsh)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

V1_PRIMARY_HOST = "dsh"
_PLUGIN_MARKERS = ("knowu", "dsh-knowu")


@dataclass(frozen=True)
class HostState:
    host: str
    installed: bool
    configured: bool
    workspace_scoped: bool = False


class DshHostProbe:
    """Read-only DSH presence probe: DSH home exists + a profile patch mentions knowu."""

    def __init__(self, dsh_home: str | Path | None = None) -> None:
        if dsh_home is not None:
            self._home = Path(dsh_home)
        else:
            env_home = os.environ.get("DSH_HOME")
            self._home = Path(env_home) if env_home else Path.home() / ".dsh"

    @property
    def home(self) -> Path:
        return self._home

    def probe(self) -> HostState:
        installed = self._home.is_dir()
        configured = False
        if installed:
            profiles = self._home / "profiles"
            if profiles.is_dir():
                for patch in profiles.glob("*/cordis.patch.yml"):
                    try:
                        text = patch.read_text(encoding="utf-8", errors="ignore")
                    except OSError:
                        continue
                    if any(marker in text for marker in _PLUGIN_MARKERS):
                        configured = True
                        break
        return HostState(host=V1_PRIMARY_HOST, installed=installed, configured=configured)


def default_hosts() -> list[HostState]:
    return [DshHostProbe().probe()]
