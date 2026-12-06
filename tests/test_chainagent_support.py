"""Unit tests for Chainagent separate-origin SIWA isolation and MCP scope routing."""

from __future__ import annotations

import json
from typing import Any

import httpx
from click.testing import CliRunner

from regents_cli import app, mcp_client, siwa
from regents_cli.app import root
from regents_cli.site import (
    AUTH_SITES,
    CHAINAGENT_ORIGIN,
    CHAINAGENT_SITE,
    DEFAULT_ORIGIN,
    MCP_SCOPES,
    SITE,
    canonical_site,
    resolve_scope_origin,
    resolve_site_origin,
)


def test_chainagent_site_and_origin_stay_isolated_from_regents() -> None:
    assert canonical_site("chainagent") == CHAINAGENT_SITE == "chainagent"
    assert canonical_site("keyfleet") == SITE == "regents"
    assert CHAINAGENT_SITE in AUTH_SITES

    assert resolve_site_origin("chainagent", None) == CHAINAGENT_ORIGIN
    assert resolve_site_origin("regents", None) == DEFAULT_ORIGIN
    assert resolve_site_origin("chainagent", "http://localhost:4010") == "http://localhost:4010"

    for scope_name in ("chainagent-docs", "chainagent-research", "chainagent"):
        scope = MCP_SCOPES[scope_name]
        assert scope.site == "chainagent"
        assert resolve_scope_origin(scope, None) == CHAINAGENT_ORIGIN


def test_chainagent_scope_never_loads_regents_siwa_receipt(monkeypatch: Any) -> None:
    """Calling a Chainagent scope MUST NEVER load or forward a `regents` SIWA receipt."""
    loaded_sites: list[str] = []

    def fake_load_receipt(site: str) -> None:
        loaded_sites.append(site)
        return None

    def fake_respond(origin: str, request: Any, timeout_ms: int) -> httpx.Response:
        assert origin == CHAINAGENT_ORIGIN
        assert request.path == "/mcp/research"
        assert "authorization" not in {k.lower() for k in request.headers}
        assert "signature" not in {k.lower() for k in request.headers}
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"tools": [{"name": "chains_list", "description": "List public chains."}]},
        }
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(siwa, "load_receipt", fake_load_receipt)
    monkeypatch.setattr(siwa, "load_key", lambda: None)
    monkeypatch.setattr(mcp_client, "respond", fake_respond)

    runner = CliRunner()
    res = runner.invoke(root(), ["tools", "--scope", "chainagent-research", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["scope"] == "chainagent-research"
    assert data["endpoint"] == "https://chainagent.ai/mcp/research"
    assert data["count"] == 1
    assert data["tools"][0]["name"] == "chains_list"
    assert loaded_sites == ["chainagent"]


def test_chainagent_401_suggests_chainagent_login_not_regents(
    monkeypatch: Any, capsys: Any
) -> None:
    def fake_respond(origin: str, request: Any, timeout_ms: int) -> httpx.Response:
        assert origin == CHAINAGENT_ORIGIN
        return httpx.Response(401, json={"error": {"code": "agent_auth_required"}})

    monkeypatch.setattr(siwa, "load_receipt", lambda _site: None)
    monkeypatch.setattr(siwa, "load_key", lambda: None)
    monkeypatch.setattr(mcp_client, "respond", fake_respond)

    code = app.main(["call", "chains_mine", "--scope", "chainagent", "--json"])
    assert code != 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "auth_required"
    assert "chainagent" in payload["error"]["message"]
    next_cmd = payload["next_steps"][0]["command"]
    assert "--site" in next_cmd and "chainagent" in next_cmd


def test_cli_help_exposes_chainagent_site_and_scopes() -> None:
    runner = CliRunner()
    auth_help = runner.invoke(root(), ["auth", "login", "--help"])
    assert auth_help.exit_code == 0
    assert "chainagent" in auth_help.output

    whoami_help = runner.invoke(root(), ["whoami", "--help"])
    assert whoami_help.exit_code == 0
    assert "--site" in whoami_help.output
    assert "chainagent" in whoami_help.output

    pair_help = runner.invoke(root(), ["pair", "--help"])
    assert pair_help.exit_code == 0
    assert "--site" in pair_help.output
    assert "chainagent" in pair_help.output

    mcp_help = runner.invoke(root(), ["mcp", "--help"])
    assert mcp_help.exit_code == 0
    assert "chainagent-research" in mcp_help.output
    assert "chainagent-docs" in mcp_help.output
