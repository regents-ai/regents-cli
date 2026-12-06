"""Read-only live smoke check for `regents-cli 2.0.0` against `https://regents.sh`.

Builds the wheel, installs it into an isolated temporary virtual environment, and exercises
read-only public discovery and tool calls (`--version`, `tools`, `call`, `doctor`) against
live `https://regents.sh`. Sends nothing signed and mutates zero remote state.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent


def _run(cmd: list[str], *, env: dict[str, str] | None = None) -> dict[str, Any]:
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, env=env)
    if proc.returncode != 0:
        raise RuntimeError(
            f"command failed ({proc.returncode}): {' '.join(cmd)}\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
    data: dict[str, Any] = json.loads(proc.stdout)
    return data


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        dist = tmp_path / "dist"
        venv = tmp_path / "venv"
        subprocess.run(
            ["uv", "build", "--wheel", "--out-dir", str(dist), "-q"], cwd=ROOT, check=True
        )
        [wheel] = dist.glob("*.whl")
        subprocess.run(["uv", "venv", str(venv), "-q"], check=True)
        subprocess.run(
            ["uv", "pip", "install", "--python", str(venv / "bin/python"), str(wheel), "-q"],
            check=True,
        )
        regents = str(venv / "bin/regents")
        # Isolate SIWA_AGENT_HOME so doctor / public tools run strictly unsigned and read-only.
        env = {
            "PATH": str(venv / "bin") + ":/usr/bin:/bin",
            "SIWA_AGENT_HOME": str(tmp_path / "siwa"),
        }

        ver = subprocess.run(
            [regents, "--version"], capture_output=True, text=True, check=True, env=env
        )
        print("version:", ver.stdout.strip())

        docs = _run([regents, "tools", "--scope", "docs", "--json"], env=env)
        assert docs["count"] >= 2, f"expected >=2 docs tools, got {docs['count']}"
        print(f"tools --scope docs: {docs['count']} tools ({docs['source']})")

        al = _run([regents, "tools", "--scope", "autolaunch", "--json"], env=env)
        assert al["count"] >= 10, f"expected >=10 autolaunch tools, got {al['count']}"
        print(f"tools --scope autolaunch: {al['count']} tools ({al['source']})")

        kf = _run([regents, "tools", "--scope", "keyfleet", "--json"], env=env)
        assert kf["count"] >= 10, f"expected >=10 keyfleet tools, got {kf['count']}"
        print(f"tools --scope keyfleet: {kf['count']} tools ({kf['source']})")

        unified = _run([regents, "tools", "--scope", "unified", "--json"], env=env)
        assert unified["count"] >= 100, f"expected >=100 unified tools, got {unified['count']}"
        print(f"tools --scope unified: {unified['count']} tools ({unified['source']})")

        search = _run(
            [
                regents,
                "call",
                "regents_docs_search",
                "-a",
                "query=pairing",
                "--scope",
                "docs",
                "--json",
            ],
            env=env,
        )
        assert search, "expected non-empty docs search result"
        print("call regents_docs_search: OK")

        about = _run([regents, "call", "keyfleet_about", "--scope", "keyfleet", "--json"], env=env)
        assert about, "expected non-empty keyfleet_about result"
        print("call keyfleet_about: OK")

        ca_research = _run([regents, "tools", "--scope", "chainagent-research", "--json"], env=env)
        assert ca_research["count"] >= 4, (
            f"expected >=4 chainagent-research tools, got {ca_research['count']}"
        )
        print(
            f"tools --scope chainagent-research: {ca_research['count']} tools "
            f"({ca_research['source']})"
        )

        ca_docs = _run([regents, "tools", "--scope", "chainagent-docs", "--json"], env=env)
        assert ca_docs["count"] >= 2, f"expected >=2 chainagent-docs tools, got {ca_docs['count']}"
        print(f"tools --scope chainagent-docs: {ca_docs['count']} tools ({ca_docs['source']})")

        ca_chains = _run(
            [
                regents,
                "call",
                "chains_list",
                "-a",
                "limit=1",
                "--scope",
                "chainagent-research",
                "--json",
            ],
            env=env,
        )
        assert ca_chains is not None, "expected chainagent chains_list result"
        print("call chains_list (--scope chainagent-research): OK")

        doc = _run([regents, "doctor", "--json"], env=env)
        assert all(row["ok"] for row in doc["checks"]), f"doctor checks failed: {doc['checks']}"
        print(f"doctor: {len(doc['checks'])} live checks OK")

    print("check_live: ALL READ-ONLY LIVE CHECKS OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
