"""Expand `{data_root}` path templates coming from the M2 parameter source."""

from __future__ import annotations

from pathlib import Path

_DATA_ROOT_PLACEHOLDER = "{data_root}"


def expand_data_root_path(template: str, data_root: str | Path) -> Path:
    """Resolve a parameter path template against the external data root.

    The only supported placeholder is ``{data_root}``. A template without the
    placeholder is treated as an already concrete path; relative results are
    anchored at the data root so callers never depend on the process cwd.
    """

    if not isinstance(template, str) or not template.strip():
        raise ValueError("path template must be a non-empty string")
    root = Path(data_root)
    expanded = template.replace(_DATA_ROOT_PLACEHOLDER, str(root))
    path = Path(expanded)
    if not path.is_absolute() and _DATA_ROOT_PLACEHOLDER not in template:
        path = root / path
    return path
