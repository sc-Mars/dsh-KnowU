"""Generate/check the M2 parameter reference from the single registry source."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Sequence

from m2_memory_policy.parameters import render_parameter_reference

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "docs" / "reference" / "parameters.md"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail if the committed reference is stale")
    args = parser.parse_args(argv)
    content = render_parameter_reference()
    relative = TARGET.relative_to(ROOT).as_posix()
    if args.check:
        if not TARGET.is_file():
            print(f"STALE: missing {relative}; run python -m scripts.generate_parameter_reference")
            return 1
        if TARGET.read_text(encoding="utf-8") != content:
            print(f"STALE: {relative} differs; run python -m scripts.generate_parameter_reference")
            return 1
        print(f"parameters reference: fresh ({relative})")
        return 0
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    TARGET.write_text(content, encoding="utf-8")
    print(f"wrote {relative} ({len(content)} chars)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
