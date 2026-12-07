"""Core agent account and transaction commands: `pair`, `whoami`, `brief`, and `tx send`."""

from __future__ import annotations

import sys
from dataclasses import replace
from typing import Any, Final

import click

from regents_cli import output, siwa, transactions
from regents_cli.errors import CommandError, UsageError
from regents_cli.http import Request, data_with, read_stdin, send
from regents_cli.next_steps import Step, done, pair_first, run
from regents_cli.site import (
    AUTH_SITES,
    DEFAULT_TIMEOUT_MS,
    SITE,
    canonical_site,
    resolve_origin,
    resolve_site_origin,
)

PAIR_PATH: Final = "/api/agents/v1/pair"
WHOAMI_PATH: Final = "/api/agents/v1/whoami"
BRIEF_PATH: Final = "/api/agent/v1/return-brief"

SUPPORTED_HARNESSES: Final[tuple[str, ...]] = (
    "antigravity",
    "hermes",
    "grok_bot",
    "muse",
    "openclaw",
    "nemoclaw",
    "ironclaw",
    "pi",
    "claude_code",
    "codex",
    "cursor",
    "gemini_cli",
    "dots",
    "other",
)


def _signed_request(
    method: str,
    path: str,
    origin: str,
    timeout_ms: int,
    *,
    site: str = SITE,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    siwa.signs_for(site, origin, timeout_ms)
    receipt = siwa.current(site, timeout_ms)
    request = Request(method, path, body=body)
    signed = replace(request, headers=siwa.sign(request, receipt, origin))
    return send(origin, signed, timeout_ms)


def pair_command() -> click.Command:
    @click.command(
        "pair",
        help="Pair this agent with a person's Regents account using their single-use code. "
        'Pipe {"code", "name", "harness"} on stdin, or run interactively at a terminal '
        "(the code is read without echoing and never appears in shell history).",
    )
    @click.option(
        "--site",
        default=SITE,
        show_default=True,
        type=click.Choice(sorted(set(AUTH_SITES))),
        help="Site to pair with (`regents` or `chainagent`).",
    )
    @click.option("--name", "agent_name", help="Display name for this agent (up to 80 chars).")
    @click.option(
        "--harness",
        type=click.Choice(SUPPORTED_HARNESSES),
        metavar="HARNESS",
        help=f"Agent harness name ({', '.join(SUPPORTED_HARNESSES)}).",
    )
    @click.option("--base-url", help="Override site origin.")
    @click.option(
        "--timeout-ms",
        type=click.IntRange(1, 300_000),
        default=DEFAULT_TIMEOUT_MS,
        show_default=True,
        help="Request timeout in milliseconds.",
    )
    @click.option("--json", "as_json", is_flag=True, help="Print machine-readable JSON.")
    def cmd(
        site: str,
        agent_name: str | None,
        harness: str | None,
        base_url: str | None,
        timeout_ms: int,
        as_json: bool,
    ) -> None:
        target_site = canonical_site(site)
        origin = resolve_site_origin(target_site, base_url)
        if not sys.stdin.isatty():
            payload = read_stdin(timeout_ms)
            if not isinstance(payload, dict):
                raise UsageError('stdin must hold a JSON object {"code", "name", "harness"}.')
            code = payload.get("code")
            name = payload.get("name") or agent_name
            chosen_harness = payload.get("harness") or harness
        else:
            code = click.prompt("Pairing code", hide_input=True).strip()
            name = agent_name or click.prompt("Agent name").strip()
            chosen_harness = harness or click.prompt(
                "Harness",
                type=click.Choice(SUPPORTED_HARNESSES),
                default="other",
            )
        if not (isinstance(code, str) and code.strip()):
            raise UsageError("A non-empty pairing code is required.")
        if not (isinstance(name, str) and 1 <= len(name.strip()) <= 80):
            raise UsageError("Agent name must be 1 to 80 characters.")
        if not (isinstance(chosen_harness, str) and chosen_harness in SUPPORTED_HARNESSES):
            raise UsageError(f"Harness must be one of: {', '.join(SUPPORTED_HARNESSES)}.")
        answered = _signed_request(
            "POST",
            PAIR_PATH,
            origin,
            timeout_ms,
            site=target_site,
            body={"code": code.strip(), "name": name.strip(), "harness": chosen_harness},
        )
        data = data_with(answered) if "data" in answered else answered
        next_step = (
            run(
                ["regents", "overview", *(["--json"] if as_json else [])],
                "Read your person's unified account overview across Regents.",
            )
            if target_site == SITE
            else run(
                ["regents", "tools", "--scope", target_site, *(["--json"] if as_json else [])],
                f"List live {target_site} MCP tools for your paired account.",
            )
        )
        output.emit(
            data,
            as_json=as_json,
            next_steps=[next_step],
        )

    return cmd


def whoami_command() -> click.Command:
    @click.command(
        "whoami",
        help="Show which wallet signed this request and whether it is paired to an account.",
    )
    @click.option(
        "--site",
        default=SITE,
        show_default=True,
        type=click.Choice(sorted(set(AUTH_SITES))),
        help="Site to check pairing status on (`regents` or `chainagent`).",
    )
    @click.option("--base-url", help="Override site origin.")
    @click.option(
        "--timeout-ms",
        type=click.IntRange(1, 300_000),
        default=DEFAULT_TIMEOUT_MS,
        show_default=True,
        help="Request timeout in milliseconds.",
    )
    @click.option("--json", "as_json", is_flag=True, help="Print machine-readable JSON.")
    def cmd(site: str, base_url: str | None, timeout_ms: int, as_json: bool) -> None:
        target_site = canonical_site(site)
        origin = resolve_site_origin(target_site, base_url)
        answered = _signed_request("GET", WHOAMI_PATH, origin, timeout_ms, site=target_site)
        data = data_with(answered) if "data" in answered else answered
        steps: list[Step]
        if is_unpaired(data):
            host = origin.removeprefix("https://").removeprefix("http://")
            steps = pair_first(host)
        elif target_site == SITE:
            steps = [
                run(
                    ["regents", "overview", *(["--json"] if as_json else [])],
                    "Inspect the paired account's cross-product overview.",
                )
            ]
        else:
            steps = [
                run(
                    ["regents", "tools", "--scope", target_site, *(["--json"] if as_json else [])],
                    f"List live {target_site} MCP tools for your paired account.",
                )
            ]
        output.emit(data, as_json=as_json, next_steps=steps)

    return cmd


def brief_command() -> click.Command:
    @click.command(
        "brief",
        help="Fetch the paired account's daily return brief from regents.sh.",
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
    def cmd(base_url: str | None, timeout_ms: int, as_json: bool) -> None:
        origin = resolve_origin(base_url)
        answered = _signed_request("GET", BRIEF_PATH, origin, timeout_ms)
        data = data_with(answered) if "data" in answered else answered
        output.emit(
            data,
            as_json=as_json,
            next_steps=[done("Return brief read; nothing more to run.")],
        )

    return cmd


def tx_group() -> click.Group:
    group = click.Group(
        "tx",
        help="Sign and broadcast Base transactions prepared by Regents tools.",
        no_args_is_help=True,
    )

    @click.command(
        "send",
        help="Read prepared {chain_id, transactions} JSON from stdin, review gas/value, "
        "and sign + broadcast each transaction sequentially on Base with this machine's agent key.",
    )
    @click.option(
        "--timeout-ms",
        type=click.IntRange(1, 300_000),
        default=DEFAULT_TIMEOUT_MS,
        show_default=True,
        help="Base RPC timeout in milliseconds.",
    )
    @click.option("--json", "as_json", is_flag=True, help="Print machine-readable JSON.")
    def tx_send(timeout_ms: int, as_json: bool) -> None:
        payload = read_stdin(timeout_ms)
        if not isinstance(payload, dict):
            raise UsageError("stdin must hold a JSON object containing {chain_id, transactions}.")
        found = transactions.listed(payload)
        if not found:
            raise CommandError("no_transactions", "stdin listed no Base transactions to send.")
        for tx in found:
            if transactions.blocked(tx):
                raise CommandError(
                    "transaction_blocked",
                    f"Transaction {tx['name']!r} is blocked: {tx['blocked']}. Nothing was sent.",
                )
        fresh = run(["regents", "tx", "send"], "Rebuild fresh transactions and pipe them again.")
        sent_result = transactions.send(found, fresh, as_json, timeout_ms)
        output.emit(sent_result, as_json=as_json, next_steps=transactions.finished(sent_result))

    group.add_command(tx_send)
    return group


def is_unpaired(answer: dict[str, Any]) -> bool:
    """True when `GET /api/agents/v1/whoami` reports an unpaired agent."""
    return (
        answer.get("paired") is False
        or answer.get("status") == "not_paired"
        or (answer.get("status") is None and "agent" in answer and answer.get("agent") is None)
    )
