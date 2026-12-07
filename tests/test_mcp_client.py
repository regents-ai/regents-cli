"""Tests for dynamic Streamable HTTP MCP discovery (`regents tools`) and calls (`regents call`)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from regents_cli import app, mcp_client
from regents_cli.errors import CommandError, UsageError


def test_coerce_value_and_parse_arg_pairs() -> None:
    assert mcp_client.coerce_value("true") is True
    assert mcp_client.coerce_value("false") is False
    assert mcp_client.coerce_value("null") is None
    assert mcp_client.coerce_value("42") == 42
    assert mcp_client.coerce_value("-3.5") == -3.5
    assert mcp_client.coerce_value("[1, 2]") == [1, 2]
    assert mcp_client.coerce_value('{"a": 1}') == {"a": 1}
    assert mcp_client.coerce_value("pairing") == "pairing"

    parsed = mcp_client.parse_arg_pairs(("query=cloak", "limit=5", "active=true"))
    assert parsed == {"query": "cloak", "limit": 5, "active": True}

    with pytest.raises(UsageError):
        mcp_client.parse_arg_pairs(("missing_equals",))


def test_parse_arg_pairs_preserves_literal_types_and_rejects_duplicates() -> None:
    # Quoted JSON strings unquote cleanly (booleans/numbers, escapes, empty string)
    assert mcp_client.coerce_value('"false"') == "false"
    assert mcp_client.coerce_value('"100"') == "100"
    assert mcp_client.coerce_value('"say \\"hello\\""') == 'say "hello"'
    assert mcp_client.coerce_value('""') == ""
    assert mcp_client.coerce_value("") == ""

    # Schema-aware parsing keeps string-typed fields as raw strings while coercing booleans/ints
    ash_schema = {
        "type": "object",
        "properties": {
            "input": {
                "type": "object",
                "properties": {
                    "q": {"type": ["string", "null"]},
                    "amount": {"type": "string"},
                    "exact": {"type": "boolean"},
                    "limit": {"type": "integer"},
                },
            }
        },
    }
    parsed = mcp_client.parse_arg_pairs(
        ("q=false", "amount=100", "exact=true", "limit=25"),
        input_schema=ash_schema,
    )
    assert parsed == {"q": "false", "amount": "100", "exact": True, "limit": 25}
    assert isinstance(parsed["q"], str)
    assert isinstance(parsed["amount"], str)
    assert parsed["exact"] is True

    # Empty string and quote characters on string-typed schema fields stay verbatim
    verbatim = mcp_client.parse_arg_pairs(
        ("q=", 'amount="100"'),
        input_schema=ash_schema,
    )
    assert verbatim == {"q": "", "amount": '"100"'}

    # Literal-string flag (-s / --arg-str) never coerces even without a schema
    literal = mcp_client.parse_arg_pairs(
        ("exact=false",),
        literal_pairs=("q=false", "amount=100", "empty=", 'quoted="hi"'),
    )
    assert literal == {
        "exact": False,
        "q": "false",
        "amount": "100",
        "empty": "",
        "quoted": '"hi"',
    }

    # Duplicate keys in --arg, --arg-str, or across both raise UsageError (never silently overwrite)
    with pytest.raises(UsageError, match="Duplicate argument 'q'"):
        mcp_client.parse_arg_pairs(("q=first", "q=second"))

    with pytest.raises(UsageError, match="Duplicate argument 'q'"):
        mcp_client.parse_arg_pairs((), literal_pairs=("q=first", "q=second"))

    with pytest.raises(UsageError, match="Duplicate argument 'q'"):
        mcp_client.parse_arg_pairs(("q=first",), literal_pairs=("q=second",))


def test_call_command_uses_tool_schema_and_literal_arg_str(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    captured: list[dict[str, Any]] = []

    def fake_list_tools(origin: str, scope: str, timeout_ms: int) -> mcp_client.ListedTools:
        return mcp_client.ListedTools(
            scope=scope,
            endpoint=f"{origin}/mcp/research",
            source="mcp:tools/list",
            authenticated=False,
            tools=[
                {
                    "name": "lake_list",
                    "description": "Search Input Lake.",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "input": {
                                "type": "object",
                                "properties": {
                                    "q": {"type": "string"},
                                    "limit": {"type": "integer"},
                                    "include_drafts": {"type": "boolean"},
                                },
                            }
                        },
                    },
                }
            ],
        )

    def fake_call_tool(
        origin: str,
        scope_name: str,
        tool_name: str,
        arguments: dict[str, Any],
        timeout_ms: int,
        *,
        raw_args: bool = False,
    ) -> tuple[Any, bool]:
        captured.append(dict(arguments))
        return ({"items": []}, False)

    monkeypatch.setattr(mcp_client, "list_tools", fake_list_tools)
    monkeypatch.setattr(mcp_client, "call_tool", fake_call_tool)

    # Schema-aware -a preserves `q=false` as string `"false"` while coercing limit & boolean
    code = app.main(
        [
            "call",
            "lake_list",
            "--scope",
            "chainagent-research",
            "-a",
            "q=false",
            "-a",
            "limit=3",
            "-a",
            "include_drafts=true",
            "--json",
        ]
    )
    assert code == 0
    capsys.readouterr()
    assert captured[-1] == {"q": "false", "limit": 3, "include_drafts": True}
    assert isinstance(captured[-1]["q"], str)

    # -s / --arg-str preserves literal string without calling list_tools
    monkeypatch.setattr(
        mcp_client,
        "list_tools",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not fetch schema for -s")),
    )
    code_str = app.main(
        [
            "call",
            "lake_list",
            "--scope",
            "chainagent-research",
            "-s",
            "q=false",
            "-s",
            "empty=",
            "--json",
        ]
    )
    assert code_str == 0
    capsys.readouterr()
    assert captured[-1] == {"q": "false", "empty": ""}

    # Duplicate -a key fails with usage error before calling tool
    code_dup = app.main(
        [
            "call",
            "lake_list",
            "--scope",
            "chainagent-research",
            "-a",
            "q=one",
            "-a",
            "q=two",
            "--json",
        ]
    )
    assert code_dup != 0
    err_payload = json.loads(capsys.readouterr().out)
    assert "Duplicate argument" in err_payload["error"]["message"]


def test_format_arguments_wraps_ashai_input_convention() -> None:
    assert mcp_client.format_arguments({}, raw_args=False) == {}
    assert mcp_client.format_arguments({"query": "cloak"}, raw_args=False) == {
        "input": {"query": "cloak"}
    }
    assert mcp_client.format_arguments({"input": {"query": "cloak"}}, raw_args=False) == {
        "input": {"query": "cloak"}
    }
    assert mcp_client.format_arguments({"query": "cloak"}, raw_args=True) == {"query": "cloak"}


def test_parse_mcp_body_handles_json_and_sse() -> None:
    req = httpx.Request("POST", "https://regents.sh/mcp/docs")
    json_resp = httpx.Response(
        200,
        headers={"content-type": "application/json"},
        json={"jsonrpc": "2.0", "id": 1, "result": {"tools": []}},
        request=req,
    )
    assert mcp_client._parse_mcp_body(json_resp)["result"] == {"tools": []}

    sse_body = (
        b"event: message\n"
        b'data: {"jsonrpc":"2.0","id":1,"result":{"content":[{"type":"text","text":"ok"}]}}\n\n'
    )
    sse_resp = httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content=sse_body,
        request=req,
    )
    assert mcp_client._parse_mcp_body(sse_resp)["result"]["content"][0]["text"] == "ok"


def test_unwrap_tool_result_decodes_json_and_raises_typed_errors() -> None:
    assert mcp_client.unwrap_tool_result(
        {"content": [{"type": "text", "text": '{"matches": 3}'}], "isError": False}
    ) == {"matches": 3}
    assert mcp_client.unwrap_tool_result({"structuredContent": {"ok": True}}) == {"ok": True}
    assert mcp_client.unwrap_tool_result(
        {"content": [{"type": "text", "text": "plain output"}]}
    ) == {"text": "plain output"}

    with pytest.raises(CommandError) as exc_info:
        mcp_client.unwrap_tool_result(
            {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {"error": {"code": "invalid_request", "message": "Bad query"}}
                        ),
                    }
                ],
                "isError": True,
            }
        )
    assert exc_info.value.code == "invalid_request"
    assert "Bad query" in exc_info.value.message


def test_list_tools_falls_back_to_server_card_when_401(monkeypatch: pytest.MonkeyPatch) -> None:
    req = httpx.Request("POST", "https://regents.sh/mcp")

    def fake_respond(origin: str, request: Any, timeout_ms: int) -> httpx.Response:
        if request.path == "/mcp":
            return httpx.Response(401, json={"error": {"code": "connection_required"}}, request=req)
        raise AssertionError(f"Unexpected respond path: {request.path}")

    def fake_send(origin: str, request: Any, timeout_ms: int) -> dict[str, Any]:
        assert request.path == "/mcp/server-card"
        return {"toolCount": 2, "tools": ["account_points", "regents_docs_search"]}

    monkeypatch.setattr(mcp_client.siwa, "load_receipt", lambda _site: None)
    monkeypatch.setattr(mcp_client.siwa, "load_key", lambda: None)
    monkeypatch.setattr(mcp_client, "respond", fake_respond)
    monkeypatch.setattr(mcp_client, "send", fake_send)

    listed = mcp_client.list_tools("https://regents.sh", "unified", 5000)
    assert listed.source == "server-card"
    assert listed.authenticated is False
    assert [t["name"] for t in listed.tools] == ["account_points", "regents_docs_search"]
    # Rendering server-card tools (empty descriptions) must never crash.
    table = mcp_client._render_tools_table(listed, listed.tools)
    assert table is not None


def test_call_send_refuses_blocked_transaction(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        mcp_client,
        "call_tool",
        lambda *_args, **_kwargs: (
            {
                "chain_id": 8453,
                "transactions": [
                    {
                        "name": "approve",
                        "to": "0x" + "11" * 20,
                        "data": "0x",
                        "value": "0",
                        "blocked": "Insufficient allowance balance",
                    }
                ],
            },
            True,
        ),
    )
    code = app.main(["call", "regents_stake_prepare", "--scope", "unified", "--send", "--json"])
    assert code != 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "transaction_blocked"
