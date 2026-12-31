"""Filesystem helpers for the platform layer: atomic writes and non-destructive quarantine."""

from __future__ import annotations

import json
import os
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def unique_run_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return f"{stamp}-{uuid.uuid4().hex}"


def atomic_write_text(path: str | Path, text: str) -> None:
    """Write UTF-8 text via a same-directory temp file, fsync, then atomic replace."""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.knowu.tmp")
    try:
        with temp.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
    except BaseException:
        try:
            if temp.exists():
                temp.unlink()
        except OSError:
            pass
        raise


def atomic_write_json(path: str | Path, document: Any) -> None:
    text = json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    atomic_write_text(path, text)


def read_json_object(path: str | Path) -> dict[str, Any] | None:
    source = Path(path)
    if not source.is_file():
        return None
    try:
        loaded = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return loaded if isinstance(loaded, dict) else None


def move_to_quarantine(source: str | Path, quarantine_root: str | Path, relative_hint: str | None = None) -> Path:
    """Move a file or directory into the quarantine area (never physically delete)."""

    origin = Path(source)
    run_dir = Path(quarantine_root) / unique_run_id()
    hint = relative_hint if relative_hint else origin.name
    destination = run_dir / hint
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        destination = destination.with_name(f"{destination.name}.{uuid.uuid4().hex}")
    shutil.move(str(origin), str(destination))
    return destination


def quarantine_extra_files(
    root: str | Path,
    manifest_paths: Iterable[str],
    quarantine_root: str | Path,
    *,
    ignore_suffixes: tuple[str, ...] = (".part",),
) -> tuple[str, ...]:
    """Move files under ``root`` that are not in the manifest into quarantine."""

    base = Path(root)
    if not base.is_dir():
        return ()
    expected = set(manifest_paths)
    moved: list[str] = []
    run_dir = Path(quarantine_root) / unique_run_id()
    for directory, _subdirs, filenames in os.walk(base, followlinks=False):
        for filename in sorted(filenames):
            path = Path(directory) / filename
            relative = path.relative_to(base).as_posix()
            if relative in expected:
                continue
            if any(filename.endswith(suffix) for suffix in ignore_suffixes):
                continue
            destination = run_dir / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                destination = destination.with_name(f"{destination.name}.{uuid.uuid4().hex}")
            shutil.move(str(path), str(destination))
            moved.append(relative)
    return tuple(sorted(moved))
