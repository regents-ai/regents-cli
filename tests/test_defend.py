"""Unit tests for Regents Defend safety, honest reproduction semantics, and leakage rules."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from regents_cli import app
from regents_cli.defend.record import LEAKAGE_RULE_COUNT, LEAKAGE_RULES, scan_for_leakage


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _make_repo(tmp_path: Path, name: str, rel_file: str, content: str) -> tuple[Path, str]:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@regents.invalid")
    _git(repo, "config", "user.name", "Tester")
    target = repo / rel_file
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", rel_file)
    _git(repo, "commit", "-q", "-m", "initial")
    return repo, _git(repo, "rev-parse", "HEAD")


def test_leakage_rule_count_is_dynamic_and_complete() -> None:
    assert LEAKAGE_RULE_COUNT == len(LEAKAGE_RULES) == 15
    assert scan_for_leakage({"x": "xoxb-1234567890-abcdefghij"})
    assert scan_for_leakage({"x": "sk_live_abcdefghijklmnop1234"})
    assert scan_for_leakage(
        {"x": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijk12345"}
    )


def test_defend_separates_reproduction_from_repair_effectiveness(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A fail -> fail pinned commit pair reproduces the check, with repair_effective=False."""
    bad_dockerfile = 'FROM node:24-slim\nWORKDIR /app\nEXPOSE 3000\nCMD ["node", "index.js"]\n'
    repo, base_sha = _make_repo(tmp_path, "still-failing", "Dockerfile", bad_dockerfile)
    # Second commit still omits USER (not fixed!)
    (repo / "Dockerfile").write_text(bad_dockerfile + "# still no user\n", encoding="utf-8")
    _git(repo, "add", "Dockerfile")
    _git(repo, "commit", "-q", "-m", "comment only")
    second_sha = _git(repo, "rev-parse", "HEAD")

    record_path = tmp_path / "record.json"
    repro_path = tmp_path / "repro.json"

    code = app.main(
        [
            "defend",
            "run",
            "--target",
            str(repo),
            "--recipe",
            "container-nonroot-runtime",
            "--file",
            "Dockerfile",
            "--repo-slug",
            "regents-ai/still-failing",
            "--base-commit",
            base_sha,
            "--repaired-commit",
            second_sha,
            "--out",
            str(record_path),
            "--json",
        ]
    )
    assert code == 0
    run_payload = json.loads(capsys.readouterr().out)
    assert run_payload["repair_record"]["recorded_check"]["before_status"] == "fail"
    assert run_payload["repair_record"]["recorded_check"]["after_status"] == "fail"
    assert run_payload["repair_record"]["recorded_check"]["cli_version"]

    repro_code = app.main(
        [
            "defend",
            "reproduce",
            str(record_path),
            "--repo",
            str(repo),
            "--out",
            str(repro_path),
            "--json",
        ]
    )
    assert repro_code == 0
    repro_payload = json.loads(capsys.readouterr().out)
    assert repro_payload["reproduced"] is True
    assert repro_payload["recorded_check_reproduced"] is True
    assert repro_payload["repair_effective"] is False
    receipt = repro_payload["repair_record"]["reproduction"]
    assert receipt["matches_recorded_check"] is True
    assert receipt["recorded_check_reproduced"] is True
    assert receipt["repair_effective"] is False
    assert receipt["repaired_check_status"] == "fail"
    assert receipt["repaired_findings"] == 1


def test_defend_rejects_symlinks_on_both_explicit_and_default_targets(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text('FROM node:24-slim\nCMD ["node"]\n', encoding="utf-8")

    repo = tmp_path / "symlink-repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@regents.invalid")
    _git(repo, "config", "user.name", "Tester")
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "init")

    # Symlink placed at default target name `Dockerfile` pointing outside repo!
    (repo / "Dockerfile").symlink_to(outside)

    # 1. Default file (no --file flag) must refuse symlink!
    code_default = app.main(
        [
            "defend",
            "run",
            "--target",
            str(repo),
            "--recipe",
            "container-nonroot-runtime",
            "--repo-slug",
            "regents-ai/symlink-repo",
            "--apply",
            "--json",
        ]
    )
    assert code_default != 0
    err_default = json.loads(capsys.readouterr().out)
    assert "symlink" in err_default["error"]["message"].lower()
    assert outside.read_text(encoding="utf-8") == 'FROM node:24-slim\nCMD ["node"]\n'

    # 2. Explicit --file pointing to symlink must also refuse!
    code_explicit = app.main(
        [
            "defend",
            "run",
            "--target",
            str(repo),
            "--recipe",
            "container-nonroot-runtime",
            "--file",
            "Dockerfile",
            "--repo-slug",
            "regents-ai/symlink-repo",
            "--apply",
            "--json",
        ]
    )
    assert code_explicit != 0
    err_explicit = json.loads(capsys.readouterr().out)
    assert "symlink" in err_explicit["error"]["message"].lower()


@pytest.mark.parametrize("bad_path", ["../outside.txt", "/etc/passwd"])
def test_defend_rejects_traversal_and_absolute_paths(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], bad_path: str
) -> None:
    repo, _ = _make_repo(tmp_path, "path-guard", "Dockerfile", "FROM node:24-slim\nUSER node\n")
    code = app.main(
        [
            "defend",
            "run",
            "--target",
            str(repo),
            "--recipe",
            "container-nonroot-runtime",
            "--file",
            bad_path,
            "--repo-slug",
            "regents-ai/path-guard",
            "--json",
        ]
    )
    assert code != 0
    err = json.loads(capsys.readouterr().out)
    assert "inside --target" in err["error"]["message"]


def test_defend_refuses_apply_on_audit_only_recipe(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _ = _make_repo(tmp_path, "audit-only", "app.py", "import hashlib\nhashlib.sha1(b'x')\n")
    code = app.main(
        [
            "defend",
            "run",
            "--target",
            str(repo),
            "--recipe",
            "cbom-p0-broken-primitives",
            "--file",
            "app.py",
            "--repo-slug",
            "regents-ai/audit-only",
            "--apply",
            "--json",
        ]
    )
    assert code != 0
    err = json.loads(capsys.readouterr().out)
    assert "audit-only" in err["error"]["message"].lower()


def test_defend_reproduce_missing_commit_errors_cleanly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = 'FROM node:24-slim\nUSER node\nCMD ["node"]\n'
    repo, sha = _make_repo(tmp_path, "missing-commit", "Dockerfile", good)
    record_path = tmp_path / "rec.json"
    code = app.main(
        [
            "defend",
            "run",
            "--target",
            str(repo),
            "--recipe",
            "container-nonroot-runtime",
            "--file",
            "Dockerfile",
            "--repo-slug",
            "regents-ai/missing-commit",
            "--base-commit",
            sha,
            "--repaired-commit",
            "deadbeef1234",
            "--out",
            str(record_path),
            "--json",
        ]
    )
    assert code != 0
    err = json.loads(capsys.readouterr().out)
    assert err["error"]["code"] == "commit_not_found"


def test_defend_recipe7_shielded_wallet_invariants_and_reproduction(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Recipe 7 catches all Shielded Wallet Phase 4A fail-closed gaps and reproduces fail->pass."""
    from regents_cli.defend.recipes import check_shielded_wallet_fail_closed_invariants

    # Verify each distinct invariant class fails closed when vulnerable and passes when fixed.
    bad_session = (
        "saved.recovery_rows = self.recovery_rows.clone();\n"
        "let _ = self.state.save(&saved);\n"
        "post_isolated_settlement_notice(&url, &cid, &p).await?;\n"
        "self.ephemeral_vaults.push(rec);\n"
    )
    res_session = check_shielded_wallet_fail_closed_invariants(bad_session)
    assert res_session.status == "fail" and res_session.findings == 2
    assert "silent-recovery-row-save-drop" in res_session.summary
    assert "ephemeral-vault-stranded-on-credit-drop" in res_session.summary

    bad_protocol = "#[derive(Deserialize)]\npub struct SweepEphemeralRequest { pub index: u32 }\n"
    assert (
        "sweep-ephemeral-unknown-fields"
        in check_shielded_wallet_fail_closed_invariants(bad_protocol).summary
    )
    good_protocol = (
        "#[derive(Deserialize)]\n#[serde(deny_unknown_fields)]\n"
        "pub struct SweepEphemeralRequest { pub index: u32 }\n"
    )
    assert check_shielded_wallet_fail_closed_invariants(good_protocol).status == "pass"

    bad_swift_multi = (
        "public enum PrivateSwapQuoteVerifier {}\npublic actor ConsumedSwapQuoteLedger {}\n"
    )
    res_multi = check_shielded_wallet_fail_closed_invariants(bad_swift_multi)
    assert res_multi.status == "fail" and res_multi.findings == 2

    bad_audit = (
        "public var allCriticalChecksPassing: Bool { opaqueStateFilename && tlsResumptionDisabled }"
    )
    assert (
        "audit-report-unencrypted-or-permissive-pass"
        in check_shielded_wallet_fail_closed_invariants(bad_audit).summary
    )

    # End-to-end CLI run + preview + clean-room reproduce on Recipe 7.
    bad_http = (
        'if let Ok(proxy_url) = std::env::var("HTTPS_PROXY") {\n'
        "    builder = builder.proxy(Proxy::https(proxy_url.trim())?);\n"
        "}\n"
    )
    good_http = (
        'if let Ok(proxy_url) = std::env::var("HTTPS_PROXY") {\n'
        "    builder = builder.proxy(Proxy::all(proxy_url.trim())?);\n"
        "}\n"
    )
    repo, base_sha = _make_repo(tmp_path, "sw-chaos", "wallet/engine/src/http.rs", bad_http)

    # Audit-only Recipe 7 must refuse --apply.
    apply_code = app.main(
        [
            "defend",
            "run",
            "--target",
            str(repo),
            "--recipe",
            "shielded-wallet-fail-closed-invariants",
            "--file",
            "wallet/engine/src/http.rs",
            "--repo-slug",
            "regents-ai/sw-chaos",
            "--apply",
            "--json",
        ]
    )
    assert apply_code != 0
    _ = capsys.readouterr()

    (repo / "wallet/engine/src/http.rs").write_text(good_http, encoding="utf-8")
    _git(repo, "add", "wallet/engine/src/http.rs")
    _git(repo, "commit", "-q", "-m", "enforce Proxy::all")
    repaired_sha = _git(repo, "rev-parse", "HEAD")

    rec_path = tmp_path / "sw-rec.json"
    repro_path = tmp_path / "sw-repro.json"
    assert (
        app.main(
            [
                "defend",
                "run",
                "--target",
                str(repo),
                "--recipe",
                "shielded-wallet-fail-closed-invariants",
                "--file",
                "wallet/engine/src/http.rs",
                "--repo-slug",
                "regents-ai/sw-chaos",
                "--base-commit",
                base_sha,
                "--repaired-commit",
                repaired_sha,
                "--out",
                str(rec_path),
                "--json",
            ]
        )
        == 0
    )
    _ = capsys.readouterr()
    assert (
        app.main(
            [
                "defend",
                "reproduce",
                str(rec_path),
                "--repo",
                str(repo),
                "--out",
                str(repro_path),
                "--json",
            ]
        )
        == 0
    )
    repro = json.loads(capsys.readouterr().out)
    assert repro["recorded_check_reproduced"] is True
    assert repro["repair_effective"] is True
