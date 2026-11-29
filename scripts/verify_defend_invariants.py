"""Verify allowlisted Repair Record invariants, leakage rules, digest tamper detection,
and clean-environment reproduction for `regents defend`.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from pydantic import ValidationError

from regents_cli.defend.recipes import (
    apply_container_nonroot_runtime,
    check_container_nonroot_runtime,
)
from regents_cli.defend.record import (
    PostureState,
    RecordedCheck,
    RepairRecord,
    build_repair_record,
    scan_for_leakage,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def test_allowlist_and_leakage_rules() -> None:
    base_check = RecordedCheck(
        recipe_id="container-nonroot-runtime",
        target_repo="regents-ai/example",
        target_file="hub/Dockerfile",
        base_commit="a1b2c3d4e5f60",
        repaired_commit="0f1e2d3c4b5a6",
        check_kind="dockerfile-final-stage-user",
        before_status="fail",
        after_status="pass",
        before_findings=1,
        after_findings=0,
        summary="Final runtime stage drops privileges with USER node across 2 stage(s).",
        observed_at="2026-11-29T18:00:00Z",
    )
    posture = PostureState(
        implemented=True,
        released=False,
        active=False,
        enforced=False,
        note="Implemented in source; image rebuild still required to enforce.",
    )
    record = build_repair_record(recorded_check=base_check, posture=posture)
    assert record.verify_integrity() == []

    # 1. Unknown fields MUST fail closed (strict allowlisted schema).
    raw = record.model_dump(mode="json")
    raw["raw_prompt"] = "do not allow raw prompts"
    try:
        RepairRecord.model_validate(raw)
    except ValidationError:
        pass
    else:
        raise AssertionError("Expected ValidationError on extra allowlist field")

    # 2. Tampering with a single field MUST fail record_digest verification.
    tampered = record.model_dump(mode="json")
    tampered["posture"]["enforced"] = True
    tampered_model = RepairRecord.model_validate(tampered)
    issues = tampered_model.verify_integrity()
    assert any("record_digest mismatch" in issue for issue in issues), issues

    # 3. Specified leakage classes MUST be caught across every class.
    leakage_samples = [
        ("aws", "AKIAIOSFODNN7EXAMPLE"),
        ("anthropic", "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789"),
        ("github", "ghp_abcdefghijklmnopqrstuvwxyz123456"),
        ("cloak", "cloak-" + "ab" * 16),
        ("fly", "fm1r_abcdefghijklmnopqrstuvwxyz1234"),
        ("pem", "-----BEGIN RSA PRIVATE KEY-----"),
        ("auth", "Bearer secret-token-12345678"),
        ("private_ip", "reached 10.42.0.15 over mesh"),
        ("ipv6_mesh", "connected to fdaa:4c:ea45:a7b::2"),
        ("internal_host", "spoke to graph.keyfleet.internal"),
        ("fly_dev", "probed sentinel-regent.fly.dev"),
        ("local_path", "read /Users/alice/project/Dockerfile"),
        ("email", "contact ops@example.com"),
        ("env_var", "FLY_API_TOKEN=supersecretvalue"),
    ]
    for label, sample in leakage_samples:
        hits = scan_for_leakage({"summary": sample})
        assert hits, f"Expected leakage rule hit for class {label}"


def test_dockerfile_recipe_and_clean_reproduction() -> None:
    docker_before = (
        "FROM node:24.22.1-slim AS build\n"
        "RUN npm ci\n"
        "\n"
        "FROM node:24.22.1-slim AS runtime\n"
        "WORKDIR /app\n"
        "COPY --from=build /repo/dist ./dist\n"
        "EXPOSE 3000\n"
        'CMD ["node", "dist/index.mjs"]\n'
    )
    chk_before = check_container_nonroot_runtime(docker_before)
    assert chk_before.status == "fail" and chk_before.findings == 1
    assert chk_before.recommended_user == "node"

    repaired, changed, user = apply_container_nonroot_runtime(docker_before)
    assert changed and user == "node"
    assert "USER node\nEXPOSE 3000" in repaired
    chk_after = check_container_nonroot_runtime(repaired)
    assert chk_after.status == "pass" and chk_after.findings == 0

    # Annotated allow-root Dockerfile passes without modification.
    annotated = (
        "FROM python:3.12-slim\n"
        "# defend:allow-root: drops privileges internally\n"
        "USER root\n"
        'CMD ["python3"]\n'
    )
    assert check_container_nonroot_runtime(annotated).status == "pass"

    # End-to-end CLI flow (run -> preview -> reproduce) on an isolated git repo in /tmp.
    from regents_cli.app import main as cli_main

    with tempfile.TemporaryDirectory(prefix="regents-defend-e2e-") as tmp:
        root = Path(tmp)
        repo = root / "sample-repo"
        repo.mkdir()
        _git(repo, "init", "-q")
        _git(repo, "config", "user.email", "verify@regents.invalid")
        _git(repo, "config", "user.name", "Verifier")
        df = repo / "hub/Dockerfile"
        df.parent.mkdir(parents=True)
        df.write_text(docker_before, encoding="utf-8")
        _git(repo, "add", "hub/Dockerfile")
        _git(repo, "commit", "-q", "-m", "initial")
        base_sha = _git(repo, "rev-parse", "HEAD")

        assert (
            cli_main(
                [
                    "defend",
                    "run",
                    "--target",
                    str(repo),
                    "--recipe",
                    "container-nonroot-runtime",
                    "--file",
                    "hub/Dockerfile",
                    "--repo-slug",
                    "regents-ai/sample-repo",
                    "--apply",
                    "--json",
                ]
            )
            == 0
        )
        _git(repo, "add", "hub/Dockerfile")
        _git(repo, "commit", "-q", "-m", "fix nonroot runtime")
        repaired_sha = _git(repo, "rev-parse", "HEAD")

        record_file = root / "record.json"
        repro_file = root / "record-reproduced.json"
        assert (
            cli_main(
                [
                    "defend",
                    "run",
                    "--target",
                    str(repo),
                    "--recipe",
                    "container-nonroot-runtime",
                    "--file",
                    "hub/Dockerfile",
                    "--repo-slug",
                    "regents-ai/sample-repo",
                    "--base-commit",
                    base_sha,
                    "--repaired-commit",
                    repaired_sha,
                    "--out",
                    str(record_file),
                    "--json",
                ]
            )
            == 0
        )
        assert cli_main(["defend", "preview", str(record_file), "--json"]) == 0
        assert (
            cli_main(
                [
                    "defend",
                    "reproduce",
                    str(record_file),
                    "--repo",
                    str(repo),
                    "--reproduced-by",
                    "clean-env-check",
                    "--out",
                    str(repro_file),
                    "--json",
                ]
            )
            == 0
        )
        final_data = json.loads(repro_file.read_text(encoding="utf-8"))
        assert final_data["reproduction"]["matches_recorded_check"] is True
        assert final_data["reproduction"]["reapply_matches_repaired"] is True


def main() -> int:
    test_allowlist_and_leakage_rules()
    test_dockerfile_recipe_and_clean_reproduction()
    print(
        "defend invariants: 14 leakage classes, allowlist, digest tamper, "
        "and clean reproduction PASS"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
