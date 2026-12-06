"""Build the base `regents-cli` wheel and enforce size and packaging invariants.

In 2.0.0 the base `regents-cli` wheel must stay tiny (< 500 KB), carry `passkey.html`,
and contain ZERO static platform JSON/YAML contracts, ZERO `techtree` files, and ZERO
`testdata/*.in` benchmark fixtures.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAX_WHEEL_BYTES = 500 * 1024


def main() -> int:
    with tempfile.TemporaryDirectory() as out:
        subprocess.run(["uv", "build", "--wheel", "--out-dir", out, "-q"], cwd=ROOT, check=True)
        [wheel] = Path(out).glob("*.whl")
        size = wheel.stat().st_size
        members = set(zipfile.ZipFile(wheel).namelist())

    problems: list[str] = []
    if size > MAX_WHEEL_BYTES:
        problems.append(f"wheel size {size:,} bytes exceeds {MAX_WHEEL_BYTES:,} byte cap")
    if "regents_cli/passkey.html" not in members:
        problems.append("wheel lacks regents_cli/passkey.html")
    forbidden = sorted(
        m
        for m in members
        if "/platforms/" in m
        or "/techtree/" in m
        or m.endswith(".in")
        or "commands.json" in m
        or "openapi" in m
    )
    if forbidden:
        problems.append(
            f"wheel contains forbidden legacy/plugin files: {', '.join(forbidden[:10])}"
        )

    if problems:
        for problem in problems:
            print(f"check_wheel: {problem}", file=sys.stderr)
        return 1
    print(f"check_wheel: OK — {len(members)} files, {size:,} bytes (< {MAX_WHEEL_BYTES:,} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
