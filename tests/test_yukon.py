"""Tests for `regents yukon` (`run`, `seed`, `install-skill`, `status`)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

from regents_cli import app, mcp_client, yukon


def _init_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "mlxfast"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@regents.sh"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    manifest = {
        "schemaVersion": 1,
        "name": "eigenlabs/mlxfast-inkling2-mini",
        "direction": "+",
        "minScoreImprovementBips": 50,
        "baselineScore": 1.0,
        "scorePath": "score.json",
        "editablePaths": [
            "Vendor/mlx-swift-lm/Libraries/MLXLLM/Models/Inkling2",
            "mtp-head.manifest.json",
        ],
    }
    (repo / "benchmark.json").write_text(json.dumps(manifest), encoding="utf-8")
    (repo / "mtp-head.manifest.json").write_text('{"enabled": false}\n', encoding="utf-8")
    (repo / "README.md").write_text("bench\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return repo


def test_editable_paths_violation_fails_closed_before_running(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _init_git_repo(tmp_path)
    (repo / "README.md").write_text("illegal edit outside editablePaths\n", encoding="utf-8")

    code = app.main(
        [
            "yukon",
            "run",
            "--fleet",
            "pf_1_lab",
            "--task",
            "task#2",
            "--dir",
            str(repo),
            "--json",
        ]
    )
    assert code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "editable_paths_violation"
    assert payload["error"]["violations"] == ["README.md"]


def test_yukon_run_rejected_auto_logs_native_dead_end_and_local_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _init_git_repo(tmp_path)
    (repo / "mtp-head.manifest.json").write_text('{"enabled": true}\n', encoding="utf-8")
    score_file = repo / "score.json"
    score_file.write_text(json.dumps({"score": 1.0020}), encoding="utf-8")

    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_call_tool(
        origin: str,
        scope_name: str,
        tool_name: str,
        arguments: dict[str, Any],
        timeout_ms: int,
        *,
        raw_args: bool = False,
    ) -> tuple[Any, bool]:
        _ = (origin, scope_name, timeout_ms, raw_args)
        calls.append((tool_name, arguments))
        if tool_name == "keyfleet_workspace_create":
            return {"result": {"id": "dead_end#9"}}, True
        return {"result": {"id": "rel#1"}}, True

    monkeypatch.setattr(mcp_client, "call_tool", fake_call_tool)

    code = app.main(
        [
            "yukon",
            "run",
            "--fleet",
            "pf_1_lab",
            "--task",
            "task#2",
            "--dir",
            str(repo),
            "--score-file",
            str(score_file),
            "--lens",
            "systems",
            "--hypothesis",
            "Tweaked draft depth to 3",
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["verdict"] == "rejected"
    assert payload["delta_bps"] == 20
    assert payload["activegraph"]["posted"] is True
    assert payload["activegraph"]["object_type"] == "dead_end"
    assert payload["activegraph"]["object_id"] == "dead_end#9"

    assert [name for name, _ in calls] == ["keyfleet_workspace_create", "keyfleet_workspace_link"]
    create_args = calls[0][1]
    assert create_args["type"] == "dead_end"
    assert create_args["data"]["what_was_tried"] == "Tweaked draft depth to 3"
    assert "below +50 bps" in create_args["data"]["why_it_failed"]
    link_args = calls[1][1]
    assert link_args["source"] == "task#2"
    assert link_args["target"] == "dead_end#9"
    assert link_args["type"] == "produces"

    ledger_lines = (repo / ".yukon-basins.jsonl").read_text("utf-8").splitlines()
    assert len(ledger_lines) == 1
    assert json.loads(ledger_lines[0])["verdict"] == "rejected"


def test_yukon_run_promoted_logs_finding_and_submits_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _init_git_repo(tmp_path)
    (repo / "mtp-head.manifest.json").write_text('{"enabled": true}\n', encoding="utf-8")
    score_file = repo / "score.json"
    score_file.write_text(json.dumps({"score": 1.0850}), encoding="utf-8")

    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_call_tool(
        origin: str,
        scope_name: str,
        tool_name: str,
        arguments: dict[str, Any],
        timeout_ms: int,
        *,
        raw_args: bool = False,
    ) -> tuple[Any, bool]:
        _ = (origin, scope_name, timeout_ms, raw_args)
        calls.append((tool_name, arguments))
        if tool_name == "keyfleet_workspace_create":
            return {"result": {"id": "finding#14"}}, True
        if tool_name == "keyfleet_workspace_show":
            return {"object": {"id": "task#2", "version": 4}}, True
        return {"result": {"id": "ok"}}, True

    monkeypatch.setattr(mcp_client, "call_tool", fake_call_tool)

    code = app.main(
        [
            "yukon",
            "run",
            "--fleet",
            "pf_1_lab",
            "--task",
            "task#2",
            "--dir",
            str(repo),
            "--score-file",
            str(score_file),
            "--submit-task",
            "--result-ref",
            "https://github.com/Layr-Labs/mlxfast-inkling2-mini-engine/commit/abc123",
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["verdict"] == "promoted"
    assert payload["delta_bps"] == 850
    assert payload["activegraph"]["object_type"] == "finding"
    assert payload["activegraph"]["task_submitted"] is True
    assert [name for name, _ in calls] == [
        "keyfleet_workspace_create",
        "keyfleet_workspace_link",
        "keyfleet_workspace_show",
        "keyfleet_workspace_submit_task",
    ]
    assert calls[3][1]["expected_version"] == 4
    assert calls[3][1]["evidence"] == ["finding#14"]


def test_yukon_seed_and_install_skill_and_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    created_seq = 0
    recorded: list[tuple[str, dict[str, Any]]] = []

    def fake_call_tool(
        origin: str,
        scope_name: str,
        tool_name: str,
        arguments: dict[str, Any],
        timeout_ms: int,
        *,
        raw_args: bool = False,
    ) -> tuple[Any, bool]:
        nonlocal created_seq
        _ = (origin, scope_name, timeout_ms, raw_args)
        recorded.append((tool_name, arguments))
        if tool_name == "keyfleet_workspace_create":
            created_seq += 1
            return {"result": {"id": f"{arguments['type']}#{created_seq}"}}, True
        if tool_name == "keyfleet_workspace_board":
            return {"counts": {"dead_end": 7, "finding": 3}}, True
        return {"result": {"id": "rel#1"}}, True

    monkeypatch.setattr(mcp_client, "call_tool", fake_call_tool)

    assert app.main(["yukon", "seed", "--fleet", "pf_2_lab", "--json"]) == 0
    seed_out = json.loads(capsys.readouterr().out)
    assert seed_out["goal_id"] == "goal#1"
    assert len(seed_out["task_ids"]) == 4
    assert seed_out["note_id"] == "note#6"
    assert seed_out["links_count"] == 5

    real_client = httpx.Client

    def fake_client_factory(*args: Any, **kwargs: Any) -> httpx.Client:
        _ = args
        kwargs.pop("transport", None)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/keyfleet/skills/yukon/SKILL.md"):
                return httpx.Response(200, text="---\nname: regents-yukon\n---\n# Skill\n")
            if request.url.path == "/api/benchmarks":
                return httpx.Response(
                    200,
                    json={
                        "benchmarks": [
                            {
                                "id": "bench-uuid-1",
                                "name": "eigenlabs/mlxfast-inkling2-mini",
                                "status": "open",
                                "direction": "+",
                                "baselineScore": 0.9991,
                                "minScoreImprovementBips": 50,
                                "editablePaths": ["mtp-head.manifest.json"],
                            }
                        ]
                    },
                )
            if request.url.path == "/api/benchmarks/bench-uuid-1/submissions":
                return httpx.Response(
                    200,
                    json={
                        "submissions": [
                            {
                                "id": "sub-1",
                                "solverUsername": "terrapinelf",
                                "promotionStatus": "promoted",
                                "officialScore": 1.3667,
                                "officialMetrics": {
                                    "decode_speedup": 1.382,
                                    "prefill_speedup": 1.322,
                                },
                                "note": "Model: Claude Opus 5.5\nHarness: Claude Code\n",
                            }
                        ]
                    },
                )
            return httpx.Response(404)

        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(yukon.httpx, "Client", fake_client_factory)

    skills_dir = tmp_path / "skills"
    assert app.main(["yukon", "install-skill", "--dir", str(skills_dir), "--json"]) == 0
    install_out = json.loads(capsys.readouterr().out)
    assert (skills_dir / "regents-yukon" / "SKILL.md").is_file()
    assert install_out["skill"] == "regents-yukon"

    assert app.main(["yukon", "status", "--fleet", "pf_2_lab", "--json"]) == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["frontier_score"] == 1.3667
    assert status_out["leaders"][0]["solver"] == "terrapinelf"
    assert status_out["fleet"]["counts"]["dead_end"] == 7
