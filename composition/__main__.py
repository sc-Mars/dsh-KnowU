"""Thin startup shell for the foundation composition root (no business logic)."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from .app import create_app
from .errors import StartupError


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m composition",
        description="KnowU v5 foundation startup shell (explicitly wired components).",
    )
    parser.add_argument("--config", required=True, help="path to external app config JSON")
    parser.add_argument("--selfcheck", action="store_true", help="print startup diagnostics as JSON")
    args = parser.parse_args(argv)
    try:
        app = create_app(args.config)
        app.start()
        print(json.dumps(app.selfcheck_summary(), ensure_ascii=True))
        app.stop()
        return 0
    except StartupError as exc:
        print(json.dumps({"ok": False, "error": exc.to_dict()}, ensure_ascii=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
