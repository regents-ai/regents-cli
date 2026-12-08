"""Tests for regents-cli 2.0.0 CLI surface, dynamic plugin loader, and regents-techtree split."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import click
import pytest

from regents_cli import app
from regents_techtree.cli import techtree_group
from regents_techtree.errors import ValidationError
from regents_techtree.publication.transport import APPROVED_ENDPOINT, validated_endpoint


def test_root_command_surface_is_lean_and_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app, "entry_points", lambda **_kw: [])
    cli = app.root()
    assert set(cli.commands) == {
        "auth",
        "brief",
        "browser",
        "call",
        "defend",
        "doctor",
        "feed",
        "fix",
        "mcp",
        "overview",
        "pair",
        "techtree",
        "tools",
        "tx",
        "whoami",
        "yukon",
    }


def test_version_flag_outputs_current_version(capsys: pytest.CaptureFixture[str]) -> None:
    code = app.main(["--version"])
    assert code == 0
    assert capsys.readouterr().out.strip() == "regents 2.0.2"


def test_techtree_stub_reports_plugin_not_installed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(app, "entry_points", lambda **_kw: [])
    code = app.main(["techtree", "setup", "--json"])
    assert code != 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "plugin_not_installed"
    cmds = [step.get("command") for step in payload["next_steps"]]
    assert "regents tools --scope techtree" in cmds


def test_plugin_entry_point_registers_dynamically(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_factory() -> click.Group:
        grp = click.Group("techtree")

        @grp.command("ping")
        def ping() -> None:
            click.echo("pong")

        return grp

    fake_ep = SimpleNamespace(name="techtree", load=lambda: fake_factory)
    monkeypatch.setattr(app, "entry_points", lambda **_kw: [fake_ep])
    cli = app.root()
    cmd = cli.commands["techtree"]
    assert isinstance(cmd, click.Group)
    assert "ping" in cmd.commands


def test_techtree_plugin_pruned_stale_commands_and_retired_domain() -> None:
    grp = techtree_group()
    model_grp = grp.commands["model"]
    assert isinstance(model_grp, click.Group)
    assert set(model_grp.commands) == {"login", "status", "logout"}
    assert "import-obliteratus" not in model_grp.commands
    assert "check-server" not in model_grp.commands

    assert validated_endpoint(APPROVED_ENDPOINT) == APPROVED_ENDPOINT
    with pytest.raises(ValidationError):
        validated_endpoint("https://techtree.sh/api/v1/publications")


def test_no_internal_template_name_in_core_or_public_docs() -> None:
    root = Path(__file__).resolve().parent.parent
    forbidden = "ash" + "-" + "template"
    for target in (root / "README.md", *(root / "src/regents_cli").rglob("*.py")):
        text = target.read_text("utf-8").lower()
        assert forbidden not in text, f"Forbidden internal name found in {target}"
    changelog = (root / "CHANGELOG.md").read_text("utf-8")
    v2_section = changelog.split("## 1.16.0", 1)[0].lower()
    assert forbidden not in v2_section
