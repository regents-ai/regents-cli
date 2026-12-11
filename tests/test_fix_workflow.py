"""Unit tests for the unified `regents fix` 6-stage workflow and approval gates."""

from __future__ import annotations

import http.server
import json
import os
import stat
import subprocess
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import click
import httpx
import pytest
from eth_account import Account

from regents_cli import app, siwa
from regents_cli.defend.record import LEAKAGE_RULE_COUNT, scan_for_leakage
from regents_cli.errors import (
    EXIT_AUTH,
    EXIT_CANCELLED,
    EXIT_FAILED,
    EXIT_UNREACHABLE,
    CommandError,
)
from regents_cli.fix import cli as fix_cli
from regents_cli.fix import orchestrator


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _make_repo(tmp_path: Path, name: str, files: dict[str, str]) -> tuple[Path, str]:
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "tester@regents.invalid")
    _git(repo, "config", "user.name", "Tester")
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        _git(repo, "add", rel)
    _git(repo, "commit", "-q", "-m", "initial")
    return repo, _git(repo, "rev-parse", "HEAD")


def _start_cloak_incognito_stub(
    status_code: int = 200,
) -> tuple[http.server.ThreadingHTTPServer, str]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps({"data": [{"id": "claude-sonnet"}]}).encode("utf-8")
            self.send_response(status_code if self.path == "/v1/models" else 404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    return server, f"http://{host}:{port}"


def test_fix_discover_maps_patchbay_recipes_and_prefers_recommended(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, base_sha = _make_repo(
        tmp_path,
        "patchbay-map",
        {
            "Dockerfile": 'FROM debian:bookworm-slim\nWORKDIR /app\nCMD ["app"]\n',
            "Cargo.toml": (
                '[package]\nname = "svc"\nversion = "0.1.0"\n\n'
                '[dependencies]\nrustls = { version = "0.23.46", default-features = false, '
                'features = ["ring", "std"] }\n'
            ),
        },
    )

    called_paths: list[str] = []

    def fake_send(base: str, request: Any, timeout_ms: int) -> dict[str, Any]:
        _ = (base, timeout_ms)
        called_paths.append(request.path)
        if request.path == "/api/v1/patchbay/security/probe-crypto":
            assert request.body == {"domain": "app.example.com"}
            return {"data": {"defend_recipe_ids": ["rustls-pq-kex-preference"]}}
        if request.path == "/api/v1/patchbay/security/check-crypto":
            return {"findings": [{"defend_recipe_id": "rustls-pq-kex-preference"}]}
        if request.path == "/api/v1/patchbay/security/check-stack":
            return {"data": {"findings": []}}
        raise AssertionError(f"Unexpected endpoint: {request.path}")

    monkeypatch.setattr(orchestrator, "send", fake_send)

    code = app.main(["fix", "--target", str(repo), "--domain", "app.example.com", "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)

    assert called_paths == [
        "/api/v1/patchbay/security/probe-crypto",
        "/api/v1/patchbay/security/check-crypto",
        "/api/v1/patchbay/security/check-stack",
    ]
    assert payload["schema_version"] == "regents.fix-run.v1"
    assert payload["status"] == "awaiting_gate_1_local_approval"
    assert payload["boundaries"]["patchbay_discovery_used"] is True
    assert payload["boundaries"]["defend_offline_egress_bytes"] == 0
    assert payload["plan"]["recipe_id"] == "rustls-pq-kex-preference"
    assert payload["plan"]["target_file"] == "Cargo.toml"
    assert '"aws-lc-rs"' in payload["plan"]["unified_diff"]
    assert payload["gates"]["gate_1_local_apply"]["approved"] is False
    assert _git(repo, "rev-parse", "HEAD") == base_sha
    assert _git(repo, "status", "--porcelain") == ""


def test_fix_patchbay_unreachable_falls_back_gracefully_with_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _base = _make_repo(
        tmp_path,
        "patchbay-offline-fallback",
        {"Dockerfile": 'FROM debian:bookworm-slim\nUSER nobody\nCMD ["app"]\n'},
    )

    def fail_send(base: str, request: Any, timeout_ms: int) -> dict[str, Any]:
        _ = (base, request, timeout_ms)
        raise CommandError("unreachable", "regents.sh unreachable", exit_code=EXIT_UNREACHABLE)

    monkeypatch.setattr(orchestrator, "send", fail_send)

    code = app.main(
        [
            "fix",
            "--target",
            str(repo),
            "--domain",
            "app.example.com",
            "--approve-local",
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "completed"
    assert payload["boundaries"]["patchbay_discovery_used"] is False
    assert any("patchbay_discovery_skipped" in w for w in payload["warnings"])
    assert payload["plan"]["recipe_id"] == "dockerfile-openssl35-pqc-runtime"
    assert payload["repair_record"]["reproduction"]["is_repair_effective"] is True
    assert payload["repair_record"]["reproduction"]["reapply_matches_repaired"] is True


def test_fix_offline_only_skips_patchbay_and_refuses_approve_share(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _base = _make_repo(
        tmp_path,
        "offline-only",
        {
            "Cargo.toml": (
                '[package]\nname = "svc"\nversion = "0.1.0"\n\n'
                '[dependencies]\nrustls = { version = "0.23.46", default-features = false, '
                'features = ["ring"] }\n'
            ),
        },
    )

    def forbid_network(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Network call must not occur under --offline-only")

    monkeypatch.setattr(orchestrator, "send", forbid_network)

    bad_code = app.main(
        [
            "fix",
            "--target",
            str(repo),
            "--offline-only",
            "--approve-local",
            "--approve-share",
            "patchbay",
            "--json",
        ]
    )
    assert bad_code != 0
    bad_payload = json.loads(capsys.readouterr().out)
    assert bad_payload["error"]["code"] == "usage_error"

    ok_code = app.main(
        [
            "fix",
            "--target",
            str(repo),
            "--domain",
            "ignored.example.com",
            "--offline-only",
            "--approve-local",
            "--json",
        ]
    )
    assert ok_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "completed"
    assert payload["boundaries"]["patchbay_discovery_used"] is False
    assert payload["boundaries"]["defend_offline_egress_bytes"] == 0
    assert payload["plan"]["recipe_id"] == "rustls-pq-kex-preference"


def test_fix_gate_1_noninteractive_halt_and_interactive_decline_leave_repo_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    original = 'FROM node:24-slim\nWORKDIR /app\nEXPOSE 3000\nCMD ["node", "index.js"]\n'
    repo, base_sha = _make_repo(tmp_path, "gate1-halt", {"Dockerfile": original})

    # 1. Non-interactive JSON mode halts cleanly at Gate 1.
    code = app.main(["fix", "--target", str(repo), "--offline-only", "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "awaiting_gate_1_local_approval"
    assert payload["gates"]["gate_1_local_apply"]["approved"] is False
    assert "+USER node" in payload["plan"]["unified_diff"]
    assert any("--approve-local" in (step.get("command") or "") for step in payload["next_steps"])
    assert _git(repo, "rev-parse", "HEAD") == base_sha
    assert (repo / "Dockerfile").read_text(encoding="utf-8") == original

    # 2. Interactive decline exits EXIT_CANCELLED and leaves repo untouched.
    monkeypatch.setattr(fix_cli, "_is_interactive", lambda *, as_json: not as_json)
    monkeypatch.setattr(click, "confirm", lambda *_a, **_kw: False)
    cancel_code = app.main(["fix", "--target", str(repo), "--offline-only"])
    assert cancel_code == EXIT_CANCELLED
    capsys.readouterr()
    assert _git(repo, "rev-parse", "HEAD") == base_sha
    assert (repo / "Dockerfile").read_text(encoding="utf-8") == original


def test_fix_approve_local_commits_reproduces_and_matches_fix_run_v1_schema(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, base_sha = _make_repo(
        tmp_path,
        "full-fix",
        {"Dockerfile": 'FROM debian:bookworm-slim\nUSER nobody\nCMD ["server"]\n'},
    )
    out_dir = tmp_path / "artifacts"

    code = app.main(
        [
            "fix",
            "--target",
            str(repo),
            "--offline-only",
            "--approve-local",
            "--commit-message",
            "chore(pqc): upgrade runtime base image to trixie",
            "--out",
            str(out_dir),
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["schema_version"] == "regents.fix-run.v1"
    assert payload["status"] == "completed"
    assert set(payload["boundaries"]) == {
        "defend_offline_egress_bytes",
        "cloak_incognito_detected",
        "cloak_incognito_url",
        "patchbay_discovery_used",
        "siwa_auth_used",
    }
    assert payload["boundaries"]["defend_offline_egress_bytes"] == 0
    assert payload["boundaries"]["siwa_auth_used"] is False
    assert payload["plan"]["recipe_id"] == "dockerfile-openssl35-pqc-runtime"
    assert payload["plan"]["target_file"] == "Dockerfile"
    assert payload["plan"]["before_findings"] == 1
    assert "-FROM debian:bookworm-slim" in payload["plan"]["unified_diff"]
    assert "+FROM debian:trixie-slim" in payload["plan"]["unified_diff"]

    head_sha = _git(repo, "rev-parse", "HEAD")
    assert head_sha != base_sha
    assert _git(repo, "log", "-1", "--pretty=%s") == (
        "chore(pqc): upgrade runtime base image to trixie"
    )
    assert payload["gates"]["gate_1_local_apply"] == {
        "approved": True,
        "base_commit": base_sha,
        "repaired_commit": head_sha,
    }
    assert payload["gates"]["gate_2_share"] == {"approved": False, "target": "none"}

    record = payload["repair_record"]
    assert record["schema_version"] == "regents.repair-record.v1"
    assert record["record_digest"].startswith("sha256:")
    assert record["posture"]["implemented"] is True
    assert record["posture"]["released"] is False
    assert record["posture"]["active"] is False
    assert record["posture"]["enforced"] is False
    repro = record["reproduction"]
    assert repro["clean_environment"] is True
    assert repro["matches_recorded_check"] is True
    assert repro["is_repair_effective"] is True
    assert repro["reapply_matches_repaired"] is True
    assert payload["leakage_audit"] == {"hits": 0, "rules_checked": LEAKAGE_RULE_COUNT}
    assert set(payload["suite_reveal"]) == {"patchbay", "defend", "techtree"}

    record_file = out_dir / "repair-record.json"
    assert record_file.is_file()
    preview_code = app.main(["defend", "preview", str(record_file), "--json"])
    assert preview_code == 0
    preview_payload = json.loads(capsys.readouterr().out)
    assert preview_payload["valid"] is True


def test_fix_refuses_dirty_worktree_and_symlinks(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _base = _make_repo(
        tmp_path,
        "dirty-repo",
        {"Dockerfile": 'FROM node:24-slim\nCMD ["node"]\n'},
    )
    (repo / "Dockerfile").write_text('FROM node:24-slim\n# dirty edit\nCMD ["node"]\n', "utf-8")

    dirty_code = app.main(["fix", "--target", str(repo), "--offline-only", "--json"])
    assert dirty_code == EXIT_FAILED
    dirty_err = json.loads(capsys.readouterr().out)
    assert dirty_err["error"]["code"] == "worktree_dirty"

    outside = tmp_path / "outside.dockerfile"
    outside.write_text('FROM node:24-slim\nCMD ["node"]\n', encoding="utf-8")
    sym_repo, _ = _make_repo(tmp_path, "sym-repo", {"README.md": "hi\n"})
    (sym_repo / "Dockerfile").symlink_to(outside)

    sym_code = app.main(
        [
            "fix",
            "--target",
            str(sym_repo),
            "--recipe",
            "container-nonroot-runtime",
            "--offline-only",
            "--approve-local",
            "--json",
        ]
    )
    assert sym_code != 0
    sym_err = json.loads(capsys.readouterr().out)
    assert "symlink" in sym_err["error"]["message"].lower()
    assert outside.read_text(encoding="utf-8") == 'FROM node:24-slim\nCMD ["node"]\n'


def test_fix_git_commit_failure_rolls_back_target_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    original = 'FROM node:24-slim\nWORKDIR /app\nCMD ["node", "index.js"]\n'
    repo, base_sha = _make_repo(tmp_path, "hook-fail", {"Dockerfile": original})

    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text(
        "#!/bin/sh\necho 'simulated signing hook error' >&2\nexit 1\n", encoding="utf-8"
    )
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    code = app.main(["fix", "--target", str(repo), "--offline-only", "--approve-local", "--json"])
    assert code == EXIT_FAILED
    err = json.loads(capsys.readouterr().out)
    assert err["error"]["code"] == "git_commit_failed"
    assert _git(repo, "rev-parse", "HEAD") == base_sha
    assert _git(repo, "status", "--porcelain") == ""
    assert (repo / "Dockerfile").read_text(encoding="utf-8") == original


def test_fix_reproduction_failure_hard_blocks_gate_2_share(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _base = _make_repo(
        tmp_path,
        "repro-fail",
        {"Dockerfile": 'FROM node:24-slim\nCMD ["node"]\n'},
    )

    def fake_repro(_target_dir: Path, commit_result: orchestrator.CommitResult) -> Any:
        return orchestrator.ReproductionOutcome(
            record=commit_result.record,
            leakage_hits=[],
            integrity_issues=["reproduction mismatch"],
            ok=False,
            failure_code="reproduction_failed",
            failure_message="Simulated clean-room reproduction mismatch.",
        )

    def forbid_share(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Gate 2 share must be hard-blocked when reproduction fails")

    monkeypatch.setattr(fix_cli, "stage_clean_room_reproduce", fake_repro)
    monkeypatch.setattr(fix_cli, "stage_share_record", forbid_share)

    code = app.main(
        [
            "fix",
            "--target",
            str(repo),
            "--approve-local",
            "--approve-share",
            "both",
            "--json",
        ]
    )
    assert code == EXIT_FAILED
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "reproduction_failed"
    assert payload["gates"]["gate_2_share"]["approved"] is False
    assert payload["gates"]["gate_2_share"]["blocked"] is True
    assert payload["error"]["code"] == "reproduction_failed"


def test_fix_gate_2_share_fails_auth_cleanly_and_preserves_local_fix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, base_sha = _make_repo(
        tmp_path,
        "share-no-auth",
        {"Dockerfile": 'FROM node:24-slim\nCMD ["node"]\n'},
    )
    out_dir = tmp_path / "out"
    monkeypatch.setenv("SIWA_AGENT_HOME", str(tmp_path / "empty-siwa"))

    code = app.main(
        [
            "fix",
            "--target",
            str(repo),
            "--approve-local",
            "--approve-share",
            "patchbay",
            "--out",
            str(out_dir),
            "--json",
        ]
    )
    assert code == EXIT_AUTH
    err = json.loads(capsys.readouterr().out)
    assert err["error"]["code"] == "not_signed_in"
    assert "local fix remains intact" in err["error"]["message"].lower()
    # Local commit and local artifact were preserved!
    assert _git(repo, "rev-parse", "HEAD") != base_sha
    assert (out_dir / "repair-record.json").is_file()


def test_fix_gate_2_share_with_siwa_sends_only_scrubbed_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _base = _make_repo(
        tmp_path,
        "share-siwa-ok",
        {"Dockerfile": 'FROM node:24-slim\n# private-comment-sentinel-xyz\nCMD ["node"]\n'},
    )
    siwa_home = tmp_path / "siwa-home"
    monkeypatch.setenv("SIWA_AGENT_HOME", str(siwa_home))

    acct = Account.create()
    addr = acct.address.lower()
    priv = "0x" + bytes(acct.key).hex()
    siwa._write_private(siwa_home / "key.json", {"address": addr, "private_key": priv})
    expires = (datetime.now(tz=UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    siwa._write_private(
        siwa_home / "receipts" / "regents.json",
        {
            "address": addr,
            "audience": "regents",
            "receipt": "rcpt_test_token_12345",
            "receipt_expires_at": expires,
            "key_id": "key_test_1",
        },
    )

    captured_requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    def fake_signs_for(site: str, base: str, timeout_ms: int) -> None:
        _ = (site, base, timeout_ms)

    def fake_respond(base: str, request: Any, timeout_ms: int) -> httpx.Response:
        _ = (base, timeout_ms)
        body_obj = json.loads((request.content or b"{}").decode("utf-8"))
        captured_requests.append((request.path, dict(request.headers), body_obj))
        req = httpx.Request("POST", f"https://regents.sh{request.path}")
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "result": {"structuredContent": {"accepted": True, "path": request.path}},
            },
            request=req,
        )

    monkeypatch.setattr(siwa, "signs_for", fake_signs_for)
    monkeypatch.setattr(orchestrator, "respond", fake_respond)

    code = app.main(
        [
            "fix",
            "--target",
            str(repo),
            "--approve-local",
            "--approve-share",
            "both",
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["status"] == "completed"
    assert payload["boundaries"]["siwa_auth_used"] is True
    assert payload["gates"]["gate_2_share"]["approved"] is True
    assert payload["gates"]["gate_2_share"]["target"] == "both"
    assert len(captured_requests) == 2

    paths = [path for path, _, _ in captured_requests]
    assert paths == ["/mcp/patchbay", "/mcp/techtree"]
    for _path, headers, body in captured_requests:
        assert "x-siwa-signature" in headers
        assert "x-siwa-signature-input" in headers
        assert headers.get("x-siwa-receipt") == "rcpt_test_token_12345"
        serialized = json.dumps(body)
        assert "private-comment-sentinel-xyz" not in serialized
        assert "unified_diff" not in serialized
        sent_record = body["params"]["arguments"]["input"]["repair_record"]
        assert sent_record["schema_version"] == "regents.repair-record.v1"
        assert scan_for_leakage(sent_record) == []


def test_fix_require_cloak_incognito_guard_succeeds_and_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _base = _make_repo(
        tmp_path,
        "cloak-incognito-guard",
        {"Dockerfile": 'FROM node:24-slim\nCMD ["node"]\n'},
    )
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)

    # 1. Missing env var -> fails closed with cloak_incognito_not_active.
    no_env_code = app.main(
        ["fix", "--target", str(repo), "--offline-only", "--require-cloak-incognito", "--json"]
    )
    assert no_env_code == EXIT_FAILED
    no_env_err = json.loads(capsys.readouterr().out)
    assert no_env_err["error"]["code"] == "cloak_incognito_not_active"

    # 2. Env var matches, but /v1/models returns 503 -> fails closed.
    bad_server, bad_url = _start_cloak_incognito_stub(status_code=503)
    try:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", bad_url)
        bad_code = app.main(
            [
                "fix",
                "--target",
                str(repo),
                "--offline-only",
                "--require-cloak-incognito",
                "--cloak-incognito-url",
                bad_url,
                "--json",
            ]
        )
        assert bad_code == EXIT_FAILED
        bad_err = json.loads(capsys.readouterr().out)
        assert bad_err["error"]["code"] == "cloak_incognito_not_active"
    finally:
        bad_server.shutdown()
        bad_server.server_close()

    # 3. Env var matches AND /v1/models answers 200 -> succeeds.
    ok_server, ok_url = _start_cloak_incognito_stub(status_code=200)
    try:
        monkeypatch.setenv("OPENAI_BASE_URL", f"{ok_url}/v1")
        monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
        ok_code = app.main(
            [
                "fix",
                "--target",
                str(repo),
                "--offline-only",
                "--require-cloak-incognito",
                "--cloak-incognito-url",
                ok_url,
                "--json",
            ]
        )
        assert ok_code == 0
        ok_payload = json.loads(capsys.readouterr().out)
        assert ok_payload["boundaries"]["cloak_incognito_detected"] is True
        assert ok_payload["boundaries"]["cloak_incognito_url"] == ok_url
        assert ok_payload["status"] == "awaiting_gate_1_local_approval"
    finally:
        ok_server.shutdown()
        ok_server.server_close()


def test_fix_no_findings_and_defend_copy_hardening(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _base = _make_repo(
        tmp_path,
        "clean-repo",
        {"Dockerfile": 'FROM debian:trixie-slim\nUSER nobody\nCMD ["app"]\n'},
    )
    code = app.main(["fix", "--target", str(repo), "--offline-only", "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "no_findings"
    assert payload["plan"] is None
    assert payload["repair_record"] is None

    help_code = app.main(["defend", "--help"])
    assert help_code == 0
    help_text = capsys.readouterr().out
    assert "private repo code never leaves this machine" not in help_text
    assert "regents defend itself sends zero network bytes" in help_text
    assert "Cloak Incognito (127.0.0.1:8742)" in help_text
    assert os.environ.get("NONEXISTENT_SENTINEL") is None
