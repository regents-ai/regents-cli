"""Dynamic Streamable HTTP MCP client and the `regents tools` / `regents call` commands.

Zero static command specs: every tool name, description, and JSON Schema comes live from
`https://regents.sh/mcp` (or any product scope `/mcp/<scope>`). Uses `httpx` directly so
`regents tools` and `regents call` work in the base install without extra MCP SDK packages.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from typing import Any, Final

import click
import httpx
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from regents_cli import output, siwa, transactions
from regents_cli.errors import EXIT_AUTH, EXIT_FAILED, EXIT_UNREACHABLE, CommandError, UsageError
from regents_cli.http import (
    Request,
    client_header,
    exit_code_for,
    read_stdin_optional,
    respond,
    send,
)
from regents_cli.next_steps import Step, done, run, sign_in
from regents_cli.site import (
    DEFAULT_SCOPE,
    DEFAULT_TIMEOUT_MS,
    MCP_SCOPES,
    SCOPE_NAMES,
    McpScope,
    resolve_scope_origin,
)

PROTOCOL_VERSION: Final = "2025-11-25"
MAX_MCP_RESPONSE_BYTES: Final = 16 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class ListedTools:
    """Tools discovered from a live MCP endpoint or its public server card."""

    scope: str
    endpoint: str
    source: str
    authenticated: bool
    tools: list[dict[str, Any]]


def _optional_siwa_headers(
    site: str, request: Request, origin: str, timeout_ms: int, *, require_auth: bool
) -> tuple[dict[str, str], bool]:
    """Sign `request` with the local SIWA receipt for `site` when available; never mix sites."""
    receipt = siwa.load_receipt(site)
    key = siwa.load_key()
    if receipt is None or key is None or not receipt.signed_by(key):
        if require_auth:
            current = siwa.current(site, timeout_ms)
            siwa.signs_for(site, origin, timeout_ms)
            return siwa.sign(request, current, origin), True
        return {}, False
    if not receipt.fresh(siwa.RENEW_MARGIN_SECONDS):
        receipt = siwa.sign_in_with_key(site, key, timeout_ms)
    siwa.signs_for(site, origin, timeout_ms)
    return siwa.sign(request, receipt, origin), True


def _parse_mcp_body(response: httpx.Response) -> dict[str, Any]:
    """Parse either a JSON-RPC response body or a single-response SSE `data:` stream."""
    raw = response.content
    if len(raw) > MAX_MCP_RESPONSE_BYTES:
        raise CommandError("invalid_response", "The MCP server returned a response over 16 MB.")
    content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type == "text/event-stream":
        events = _sse_json_messages(raw.decode("utf-8", errors="replace"))
        for msg in reversed(events):
            if "result" in msg or "error" in msg:
                return dict(msg)
        raise CommandError(
            "invalid_response", "The MCP stream ended without a JSON-RPC result or error."
        )
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise CommandError(
            "invalid_response", "The MCP server answered, but not with JSON."
        ) from None
    if not isinstance(parsed, dict):
        raise CommandError("invalid_response", "The MCP server did not return a JSON object.")
    return {str(k): v for k, v in parsed.items()}


def _sse_json_messages(text: str) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    data_lines: list[str] = []
    for line in text.splitlines():
        if line == "":
            if data_lines:
                payload = "\n".join(data_lines)
                data_lines = []
                try:
                    decoded = json.loads(payload)
                except ValueError:
                    continue
                if isinstance(decoded, dict):
                    messages.append(decoded)
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))
    if data_lines:
        try:
            decoded = json.loads("\n".join(data_lines))
        except ValueError:
            decoded = None
        if isinstance(decoded, dict):
            messages.append(decoded)
    return messages


def _rpc_post(
    origin: str,
    scope: McpScope,
    method: str,
    params: dict[str, Any],
    timeout_ms: int,
    *,
    tool_name: str | None = None,
    require_auth: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Send one JSON-RPC 2.0 MCP POST without following redirects."""
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    base_req = Request("POST", scope.path, raw_content=body)
    signed_headers, authenticated = _optional_siwa_headers(
        scope.site, base_req, origin, timeout_ms, require_auth=require_auth
    )
    headers: dict[str, str] = {
        "accept": "application/json, text/event-stream",
        "content-type": "application/json",
        "mcp-protocol-version": PROTOCOL_VERSION,
        "mcp-method": method,
        **client_header(),
        **signed_headers,
    }
    if tool_name is not None:
        headers["mcp-name"] = tool_name
    response = respond(
        origin,
        Request("POST", scope.path, raw_content=body, headers=headers),
        timeout_ms,
    )
    if response.is_redirect:
        raise CommandError(
            "redirected",
            f"The MCP server answered with a redirect ({response.status_code}); "
            "it was not followed.",
            exit_code=exit_code_for(response.status_code),
            status=response.status_code,
        )
    if response.status_code == 401:
        raise CommandError(
            "auth_required",
            f"{origin}{scope.path} requires a {scope.site} sign-in.",
            exit_code=EXIT_AUTH,
            status=401,
            next_steps=[sign_in(scope.site)],
        )
    if not response.is_success:
        detail = _http_error_detail(response)
        raise CommandError(
            detail["code"],
            detail["message"],
            exit_code=exit_code_for(response.status_code),
            status=response.status_code,
            **({k: v for k, v in detail.items() if k not in ("code", "message")}),
        )
    envelope = _parse_mcp_body(response)
    if "error" in envelope and isinstance(envelope["error"], dict):
        err = envelope["error"]
        msg = str(err.get("message") or "The MCP server returned an error.")
        raise CommandError("mcp_error", msg, mcp_code=err.get("code"))
    result = envelope.get("result")
    if not isinstance(result, dict):
        raise CommandError("invalid_response", "The MCP response is missing a result object.")
    return result, authenticated


def _http_error_detail(response: httpx.Response) -> dict[str, Any]:
    try:
        body = json.loads(response.content)
    except ValueError:
        body = None
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, dict) and isinstance(err.get("code"), str):
        return {
            "code": err["code"],
            "message": str(err.get("message") or f"MCP request failed ({response.status_code})."),
            **({k: v for k, v in err.items() if k not in ("code", "message")}),
        }
    return {
        "code": f"http_{response.status_code}",
        "message": f"The MCP endpoint refused the request (HTTP {response.status_code}).",
    }


def list_tools(origin: str, scope_name: str, timeout_ms: int) -> ListedTools:
    """List live tools from `/mcp/<scope>` via `tools/list`, falling back to the public
    `/mcp/<scope>/server-card` when unauthenticated on a sign-in-protected scope."""
    scope = MCP_SCOPES[scope_name]
    endpoint = origin + scope.path
    try:
        result, authenticated = _rpc_post(origin, scope, "tools/list", {}, timeout_ms)
        raw_tools = result.get("tools")
        if not isinstance(raw_tools, list):
            raise CommandError("invalid_response", "tools/list did not return a tools list.")
        tools = [t for t in raw_tools if isinstance(t, dict) and isinstance(t.get("name"), str)]
        return ListedTools(
            scope=scope_name,
            endpoint=endpoint,
            source="mcp:tools/list",
            authenticated=authenticated,
            tools=tools,
        )
    except CommandError as error:
        if error.code != "auth_required" or scope.server_card_path is None:
            raise
    card = send(origin, Request("GET", scope.server_card_path), timeout_ms)
    raw_names = card.get("tools")
    if not isinstance(raw_names, list):
        raise CommandError("invalid_response", "The server card did not return a tools list.")
    card_tools: list[dict[str, Any]] = []
    for entry in raw_names:
        if isinstance(entry, str):
            card_tools.append({"name": entry, "description": ""})
        elif isinstance(entry, dict) and isinstance(entry.get("name"), str):
            card_tools.append(entry)
    return ListedTools(
        scope=scope_name,
        endpoint=origin + scope.server_card_path,
        source="server-card",
        authenticated=False,
        tools=card_tools,
    )


def format_arguments(arguments: dict[str, Any], *, raw_args: bool) -> dict[str, Any]:
    """Adapt flat CLI arguments to Regents' AshAi MCP `{"input": {...}}` wrapper convention."""
    if raw_args or not arguments:
        return arguments
    if set(arguments.keys()) == {"input"} and isinstance(arguments["input"], dict):
        return arguments
    return {"input": arguments}


def unwrap_tool_result(result: dict[str, Any]) -> Any:
    """Extract structured JSON or plain text from an MCP `tools/call` result envelope."""
    is_error = bool(result.get("isError"))
    structured = result.get("structuredContent")
    if structured is not None and not is_error:
        return structured
    content = result.get("content")
    text_parts: list[str] = []
    if isinstance(content, list):
        for item in content:
            if (
                isinstance(item, dict)
                and item.get("type") == "text"
                and isinstance(item.get("text"), str)
            ):
                text_parts.append(item["text"])
    combined = "\n".join(text_parts).strip()
    decoded: Any = None
    if combined:
        try:
            decoded = json.loads(combined)
        except ValueError:
            decoded = None
    if is_error:
        err = decoded.get("error") if isinstance(decoded, dict) else None
        if isinstance(err, dict):
            code = str(err.get("code") or "tool_error")
            message = str(err.get("message") or combined or "The tool returned an error.")
            extra = {k: v for k, v in err.items() if k not in ("code", "message")}
            raise CommandError.refused(code, message, exit_code=EXIT_FAILED, fields=extra)
        raise CommandError("tool_error", combined or "The tool returned an error.")
    if decoded is not None:
        return decoded
    if combined:
        return {"text": combined}
    return result


def call_tool(
    origin: str,
    scope_name: str,
    tool_name: str,
    arguments: dict[str, Any],
    timeout_ms: int,
    *,
    raw_args: bool = False,
) -> tuple[Any, bool]:
    """Call a live hosted MCP tool and return its unwrapped result and auth state."""
    scope = MCP_SCOPES[scope_name]
    prepared_args = format_arguments(arguments, raw_args=raw_args)
    result, authenticated = _rpc_post(
        origin,
        scope,
        "tools/call",
        {"name": tool_name, "arguments": prepared_args},
        timeout_ms,
        tool_name=tool_name,
    )
    return unwrap_tool_result(result), authenticated


def _schema_property_types(input_schema: dict[str, Any] | None, key: str) -> set[str]:
    """Return declared JSON Schema primitive type names for `key` (unwrapping AshAi `input`)."""
    if not isinstance(input_schema, dict):
        return set()
    props = input_schema.get("properties")
    prop_schema: Any = None
    if isinstance(props, dict):
        if key in props:
            prop_schema = props[key]
        else:
            input_obj = props.get("input")
            if isinstance(input_obj, dict):
                inner_props = input_obj.get("properties")
                if isinstance(inner_props, dict) and key in inner_props:
                    prop_schema = inner_props[key]
    return _collect_schema_types(prop_schema)


def _collect_schema_types(schema: Any) -> set[str]:
    if not isinstance(schema, dict):
        return set()
    found: set[str] = set()
    declared = schema.get("type")
    if isinstance(declared, str):
        found.add(declared)
    elif isinstance(declared, list):
        found.update(item for item in declared if isinstance(item, str))
    for union_key in ("anyOf", "oneOf"):
        variants = schema.get(union_key)
        if isinstance(variants, list):
            for variant in variants:
                found.update(_collect_schema_types(variant))
    return found


def _is_string_only_schema(field_types: set[str]) -> bool:
    non_null = field_types - {"null"}
    return non_null == {"string"}


def _needs_schema_disambiguation(pairs: tuple[str, ...]) -> bool:
    for pair in pairs:
        _key, sep, raw_value = pair.partition("=")
        if not sep:
            continue
        stripped = raw_value.strip()
        if not stripped:
            continue
        if stripped in ("true", "false", "null"):
            return True
        if (
            stripped[0] in '[{"'
            or stripped[0].isdigit()
            or (stripped[0] == "-" and len(stripped) > 1)
        ):
            return True
    return False


def _lookup_tool_schema(
    origin: str, scope_name: str, tool_name: str, timeout_ms: int
) -> dict[str, Any] | None:
    """Best-effort fetch of a tool's `inputSchema` so `-a` preserves string-typed fields."""
    try:
        listed = list_tools(origin, scope_name, timeout_ms)
    except CommandError:
        return None
    for tool in listed.tools:
        if tool.get("name") == tool_name:
            schema = tool.get("inputSchema")
            return schema if isinstance(schema, dict) else None
    return None


def parse_arg_pairs(
    pairs: tuple[str, ...],
    *,
    literal_pairs: tuple[str, ...] = (),
    input_schema: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Parse `-a/--arg` and `-s/--arg-str` flags, rejecting duplicate keys.

    When `input_schema` is provided, fields declared as JSON Schema `string` keep their
    raw string value instead of coercing words like `false` or numbers like `100`.
    `-s/--arg-str` always preserves the exact literal string value.
    """
    parsed: dict[str, Any] = {}
    for pair in pairs:
        key, sep, raw_value = pair.partition("=")
        clean_key = key.strip()
        if not sep or not clean_key:
            raise UsageError(f"Expected KEY=VALUE for --arg/-a, got {pair!r}.")
        if clean_key in parsed:
            raise UsageError(
                f"Duplicate argument {clean_key!r}. Pass each key once, or pass a JSON object "
                "via --input or stdin."
            )
        field_types = (
            _schema_property_types(input_schema, clean_key) if input_schema is not None else None
        )
        parsed[clean_key] = coerce_value(raw_value, field_types=field_types)
    for pair in literal_pairs:
        key, sep, raw_value = pair.partition("=")
        clean_key = key.strip()
        if not sep or not clean_key:
            raise UsageError(f"Expected KEY=VALUE for --arg-str/-s, got {pair!r}.")
        if clean_key in parsed:
            raise UsageError(
                f"Duplicate argument {clean_key!r}. Pass each key once, or pass a JSON object "
                "via --input or stdin."
            )
        parsed[clean_key] = raw_value
    return parsed


def coerce_value(raw: str, *, field_types: set[str] | None = None) -> Any:
    """Parse JSON literals (`true`, `false`, `null`, numbers, quoted strings, objects, arrays).

    When `field_types` declares a string-only schema field, returns `raw` verbatim without
    JSON coercion so literal words like `"false"` or `"100"` never lose their string type.
    """
    if field_types is not None and _is_string_only_schema(field_types):
        return raw
    stripped = raw.strip()
    if stripped in ("true", "false", "null"):
        return json.loads(stripped)
    if len(stripped) >= 2 and stripped[0] == '"' and stripped[-1] == '"':
        try:
            decoded = json.loads(stripped)
        except ValueError:
            return raw
        if isinstance(decoded, str):
            return decoded
    if stripped and stripped[0] in "[{":
        try:
            return json.loads(stripped)
        except ValueError:
            return raw
    if stripped and (stripped[0].isdigit() or (stripped[0] == "-" and len(stripped) > 1)):
        try:
            return json.loads(stripped)
        except ValueError:
            return raw
    return raw


def _filter_tools(tools: list[dict[str, Any]], query: str | None) -> list[dict[str, Any]]:
    if not query:
        return tools
    needle = query.strip().lower()
    return [
        t
        for t in tools
        if needle in str(t.get("name", "")).lower()
        or needle in str(t.get("description", "")).lower()
    ]


def _render_tools_table(listed: ListedTools, tools: list[dict[str, Any]]) -> Any:
    table = Table(
        title=f"Regents MCP Tools · scope={listed.scope} ({len(tools)})",
        title_justify="left",
        box=None,
        pad_edge=False,
        padding=(0, 2, 0, 0),
        header_style="bold",
    )
    table.add_column("Tool", style="bold cyan", no_wrap=True)
    table.add_column("Description", overflow="fold")
    for tool in tools:
        raw_desc = str(tool.get("description") or "").strip()
        desc = raw_desc.splitlines()[0].strip() if raw_desc else ""
        if len(desc) > 110:
            desc = desc[:107] + "..."
        table.add_row(str(tool["name"]), desc or "-")
    if not tools:
        return Text("No tools matched that filter.", style="dim")
    return table


def _render_schema_panel(tool: dict[str, Any]) -> Any:
    schema = tool.get("inputSchema") or {}
    lines = [str(tool.get("description") or "No description published."), ""]
    lines.append("Input schema:")
    lines.append(json.dumps(schema, indent=2, ensure_ascii=False))
    return Panel(
        Text("\n".join(lines)),
        title=f"Tool · {tool['name']}",
        title_align="left",
        expand=False,
    )


def tools_command() -> click.Command:
    @click.command(
        "tools",
        help="Discover live Regents MCP tools and schemas directly from regents.sh. "
        "Zero static command lists: every tool matches the deployed server.",
    )
    @click.option(
        "--scope",
        default=DEFAULT_SCOPE,
        show_default=True,
        type=click.Choice(SCOPE_NAMES),
        metavar="SCOPE",
        help=f"Hosted MCP scope to inspect ({', '.join(SCOPE_NAMES)}).",
    )
    @click.option("--search", "query", help="Filter tools by name or description substring.")
    @click.option("--schema", "schema_tool", help="Show the full JSON inputSchema for one tool.")
    @click.option("--base-url", help="Override site origin (also REGENTS_BASE_URL).")
    @click.option(
        "--timeout-ms",
        type=click.IntRange(1, 300_000),
        default=DEFAULT_TIMEOUT_MS,
        show_default=True,
        help="Request timeout in milliseconds.",
    )
    @click.option("--json", "as_json", is_flag=True, help="Print machine-readable JSON.")
    def cmd(
        scope: str,
        query: str | None,
        schema_tool: str | None,
        base_url: str | None,
        timeout_ms: int,
        as_json: bool,
    ) -> None:
        chosen = MCP_SCOPES[scope]
        origin = resolve_scope_origin(chosen, base_url)
        listed = list_tools(origin, scope, timeout_ms)
        if schema_tool is not None:
            match = next((t for t in listed.tools if t["name"] == schema_tool), None)
            if match is None:
                raise CommandError(
                    "tool_not_found",
                    f"Tool {schema_tool!r} was not found in scope {scope!r}.",
                )
            payload: dict[str, Any] = {
                "scope": listed.scope,
                "endpoint": listed.endpoint,
                "source": listed.source,
                "authenticated": listed.authenticated,
                "tool": match,
            }
            steps: list[Step] = []
            if listed.source == "server-card":
                steps.append(sign_in(chosen.site))
            steps.append(
                run(
                    ["regents", "call", schema_tool, "--scope", scope],
                    "Call this tool with -a key=value flags or JSON on stdin.",
                )
            )
            output.emit(
                payload,
                as_json=as_json,
                shown=[_render_schema_panel(match)],
                next_steps=steps,
            )
            return

        filtered = _filter_tools(listed.tools, query)
        payload = {
            "scope": listed.scope,
            "endpoint": listed.endpoint,
            "source": listed.source,
            "authenticated": listed.authenticated,
            "count": len(filtered),
            "tools": filtered,
        }
        steps = []
        if listed.source == "server-card":
            steps.append(sign_in(chosen.site))
        if filtered:
            sample = str(filtered[0]["name"])
            steps.append(
                run(
                    ["regents", "tools", "--scope", scope, "--schema", sample],
                    f"Inspect the input schema for {sample}.",
                )
            )
        else:
            steps.append(done("No tools matched; widen --search or pick another --scope."))
        output.emit(
            payload,
            as_json=as_json,
            shown=[_render_tools_table(listed, filtered)],
            next_steps=steps,
        )

    return cmd


def call_command() -> click.Command:
    @click.command(
        "call",
        help="Call any live Regents MCP tool by name. Pass arguments via repeated "
        "-a key=value flags, --input '{...}', or a JSON object on stdin. Add --send when "
        "a prepare tool returns Base transactions to sign and broadcast with the local agent key.",
    )
    @click.argument("tool_name")
    @click.option(
        "--scope",
        default=DEFAULT_SCOPE,
        show_default=True,
        type=click.Choice(SCOPE_NAMES),
        metavar="SCOPE",
        help=f"Hosted MCP scope to call ({', '.join(SCOPE_NAMES)}).",
    )
    @click.option(
        "-a",
        "--arg",
        "args",
        multiple=True,
        metavar="KEY=VALUE",
        help="Tool argument as KEY=VALUE (repeatable, unique keys; respects the tool's "
        "inputSchema so string fields stay strings, and coerces JSON literals otherwise — "
        'use -s/--arg-str, --input \'{"q":"false"}\', or JSON on stdin for exact literal types).',
    )
    @click.option(
        "-s",
        "--arg-str",
        "literal_args",
        multiple=True,
        metavar="KEY=VALUE",
        help="Literal string tool argument as KEY=VALUE (repeatable, unique keys; never coerced "
        "as JSON, e.g. -s q=false or -s amount=100).",
    )
    @click.option(
        "--input",
        "json_input",
        help="JSON object of tool arguments (recommended for exact types; "
        "merged before -a/-s overrides).",
    )
    @click.option(
        "--raw-args",
        is_flag=True,
        help='Send arguments without AshAi\'s {"input": ...} wrapper.',
    )
    @click.option(
        "--send",
        "send_tx",
        is_flag=True,
        help="Sign and broadcast returned Base transactions with this machine's agent key.",
    )
    @click.option("--base-url", help="Override site origin (also REGENTS_BASE_URL).")
    @click.option(
        "--timeout-ms",
        type=click.IntRange(1, 300_000),
        default=DEFAULT_TIMEOUT_MS,
        show_default=True,
        help="Request timeout in milliseconds.",
    )
    @click.option("--json", "as_json", is_flag=True, help="Print machine-readable JSON.")
    def cmd(
        tool_name: str,
        scope: str,
        args: tuple[str, ...],
        literal_args: tuple[str, ...],
        json_input: str | None,
        raw_args: bool,
        send_tx: bool,
        base_url: str | None,
        timeout_ms: int,
        as_json: bool,
    ) -> None:
        origin = resolve_scope_origin(MCP_SCOPES[scope], base_url)
        merged: dict[str, Any] = {}
        if json_input is not None:
            try:
                loaded = json.loads(json_input)
            except ValueError as exc:
                raise UsageError(f"--input must be valid JSON: {exc}") from None
            if not isinstance(loaded, dict):
                raise UsageError("--input must be a JSON object.")
            merged.update(loaded)
        elif not args and not literal_args and not sys.stdin.isatty():
            piped = read_stdin_optional(timeout_ms)
            if piped is not None:
                if not isinstance(piped, dict):
                    raise UsageError("stdin must hold a JSON object of tool arguments.")
                merged.update(piped)
        # Validate flag syntax and duplicate keys locally before any optional schema fetch.
        parse_arg_pairs(args, literal_pairs=literal_args)
        input_schema = (
            _lookup_tool_schema(origin, scope, tool_name, timeout_ms)
            if args and _needs_schema_disambiguation(args)
            else None
        )
        merged.update(
            parse_arg_pairs(args, literal_pairs=literal_args, input_schema=input_schema)
        )

        result, _authenticated = call_tool(
            origin, scope, tool_name, merged, timeout_ms, raw_args=raw_args
        )
        answer_obj: dict[str, Any] = result if isinstance(result, dict) else {"result": result}
        if send_tx:
            txs = transactions.listed(answer_obj)
            if not txs:
                raise CommandError(
                    "no_transactions",
                    f"{tool_name} returned no Base transactions to send.",
                )
            for tx in txs:
                if transactions.blocked(tx):
                    raise CommandError(
                        "transaction_blocked",
                        f"Transaction {tx['name']!r} is blocked: {tx['blocked']}. "
                        "Nothing was sent.",
                    )
            fresh = run(
                ["regents", "call", tool_name, "--scope", scope, "--send"],
                "Rebuild and send any remaining transactions.",
            )
            sent_result = transactions.send(txs, fresh, as_json, timeout_ms)
            output.emit(sent_result, as_json=as_json, next_steps=transactions.finished(sent_result))
            return

        output.emit(
            answer_obj,
            as_json=as_json,
            next_steps=[done(f"Called {tool_name} on {scope}; nothing more to run.")],
        )

    return cmd


def mcp_reachable(origin: str, timeout_ms: int) -> tuple[str, str]:
    """Check that hosted MCP and its server card answer on `origin`."""
    try:
        card = send(origin, Request("GET", "/mcp/server-card"), timeout_ms)
    except CommandError as error:
        if error.exit_code == EXIT_UNREACHABLE:
            raise
        raise CommandError(
            "mcp_unavailable",
            f"{origin}/mcp/server-card did not return a valid server card: {error.message}",
        ) from None
    count = card.get("toolCount")
    if isinstance(count, int):
        return "answered", f"{origin}/mcp serves {count} tools via /mcp/server-card."
    return "answered", f"{origin}/mcp/server-card answered."
