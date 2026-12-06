"""`regents doctor`: inspect local machine readiness and live `regents.sh` health in one run.

Checks this machine (CLI release, Python version, SIWA key, PQ ML-DSA-65 readiness, optional
`regents mcp` / `regents browser` extras, and installed plugins) and the live site
(`/api/v1/health`, `/capabilities.json`, `/mcp/server-card`, SIWA sign-in confirmation without
prompting Touch ID on locked keys, and pairing via `GET /api/agents/v1/whoami`).
"""

from __future__ import annotations

from collections.abc import Callable
from importlib.metadata import entry_points, version
from platform import python_version
from typing import Any, Literal
from urllib.parse import urlsplit

import click

from regents_cli import account_cmds, auth, mcp_client, output, passkey, pqc, siwa
from regents_cli.agent_hosts import INSTALL, INSTALL_CHROMIUM, ready_to_browse, ready_to_proxy
from regents_cli.errors import EXIT_AUTH, EXIT_UNREACHABLE, CommandError
from regents_cli.http import Request, same_origin, send
from regents_cli.next_steps import (
    Step,
    account_menu,
    done,
    elsewhere,
    human,
    pair_first,
    patchbay,
    run,
    search,
    sign_in,
)
from regents_cli.site import DEFAULT_ORIGIN, DEFAULT_TIMEOUT_MS, SITE, resolve_origin

type Kind = Literal["network", "sign_in", "pairing", "permission", "address", "site", "machine"]

SIGN_IN = "sign-in"
AGENT_KEY = "agent key"
LOCKED = "locked"
NOT_SIGNED_IN = "not_signed_in"
ACCEPTED = "accepted"
UNCHECKED = "unchecked"
RELEASE = "regents version"
BEHIND = "update_available"

KEY_FILE_PROBLEMS = ("unsafe_file", "bad_key_file", "unreadable_file")
MACHINE_PROBLEMS = frozenset(
    {
        *KEY_FILE_PROBLEMS,
        "installation_incomplete",
        "locked_key_needs_mac",
        "key_helper_not_answering",
        "key_helper_refused",
        "key_helper_failed",
        "signer_failed",
    }
)
PAIRING_PROBLEMS = frozenset({"agent_not_paired", "person_not_here"})
ORDER: tuple[Kind, ...] = ("address", "sign_in", "pairing", "permission", "network", "site")


def doctor_command() -> click.Command:
    @click.command(
        "doctor",
        help="Check this machine and live regents.sh in one read-only run: agent key, PQ support, "
        "MCP/browser extras, installed plugins, live health, /mcp/server-card, sign-in, and "
        "account pairing. Never opens a Touch ID prompt for a locked key.",
    )
    @click.option("--base-url", help="Override site origin (also REGENTS_BASE_URL).")
    @click.option("--json", "as_json", is_flag=True, help="Print machine-readable JSON.")
    @click.option(
        "--timeout-ms",
        type=click.IntRange(1, 300_000),
        default=DEFAULT_TIMEOUT_MS,
        show_default=True,
        help="Timeout per network check in milliseconds.",
    )
    def doctor(base_url: str | None, as_json: bool, timeout_ms: int) -> None:
        origin = resolve_origin(base_url)
        key = check(AGENT_KEY, agent_key)
        machine = [
            key,
            check("post-quantum ML-DSA-65", pq_ready),
            check("regents mcp", mcp_ready),
            check("regents browser", browser_ready),
            check("plugins", installed_plugins),
        ]
        may_sign = key["ok"] and key["code"] != LOCKED
        site_rows = site_checks(origin, timeout_ms, may_sign=may_sign)
        found: dict[str, Any] = {
            "regents": version("regents-cli"),
            "python": python_version(),
            "base_url": origin,
            "machine": machine,
            "checks": site_rows,
        }
        rows = [*machine, *site_rows]
        failed = [row for row in rows if not row["ok"]]
        if failed:
            again = ["regents", "doctor"]
            again += ["--base-url", base_url] if base_url else []
            again += ["--json"] if as_json else []
            raise CommandError(
                "doctor_found_problems",
                f"{len(failed)} of {len(rows)} checks failed.",
                next_steps=[*updates(rows)[:1], *first_fix(machine, site_rows, origin, again)],
                **found,
            )
        output.emit(found, as_json=as_json, next_steps=[*updates(rows)[:1], *all_held(rows)])

    return doctor


def site_checks(origin: str, timeout_ms: int, *, may_sign: bool) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = [
        check("site health", lambda: health_answers(origin, timeout_ms)),
        check("hosted MCP", lambda: mcp_client.mcp_reachable(origin, timeout_ms)),
    ]
    named = release_named(origin, timeout_ms)
    if named is not None:
        host = urlsplit(origin).netloc
        checks.append(check(RELEASE, lambda: release_current(host, named)))
    sign_row = check(SIGN_IN, lambda: sign_in_good(SITE, origin, timeout_ms, may_sign=may_sign))
    checks.append(sign_row)
    if sign_row["ok"] and sign_row["code"] == ACCEPTED:
        checks.append(check("pairing", lambda: paired(origin, timeout_ms)))
    return checks


def check(name: str, fn: Callable[[], tuple[str, str]]) -> dict[str, Any]:
    try:
        code, detail = fn()
        return {"check": name, "ok": True, "code": code, "kind": None, "detail": detail}
    except CommandError as error:
        return {
            "check": name,
            "ok": False,
            "code": error.code,
            "kind": kind_of(error),
            "detail": error.message,
        }


def kind_of(error: CommandError) -> Kind:
    if error.code in MACHINE_PROBLEMS:
        return "machine"
    if error.code in PAIRING_PROBLEMS:
        return "pairing"
    status = error.fields.get("status")
    if isinstance(status, int):
        refused: dict[int, Kind] = {401: "sign_in", 403: "permission", 404: "address"}
        return refused.get(status, "site")
    if error.exit_code == EXIT_UNREACHABLE:
        return "network"
    if error.exit_code == EXIT_AUTH:
        return "sign_in"
    return "site"


def agent_key() -> tuple[str, str]:
    key = siwa.load_key()
    if key is None:
        return "no_key", f"No agent key in {siwa.home()} yet; the first sign-in makes one."
    if key.signer is not None:
        return "signer", f"{key.address}, signed for by your own wallet's signing command."
    if key.locked is None:
        return "on_file", f"{key.address}, kept in {siwa.key_file()}."
    if passkey.helper_running(key.address):
        return "unlocked", f"{key.address}, locked with a passkey and open until restart."
    return LOCKED, (
        f"{key.address}, locked with a passkey: signing waits for Touch ID, so sign-in was "
        "not checked."
    )


def pq_ready() -> tuple[str, str]:
    supported = pqc.runtime_supported()
    local_pq = pqc.load_pq_key()
    if not supported:
        return "unsupported", "Python cryptography build does not expose native ML-DSA-65."
    if local_pq is None:
        return (
            "runtime_ready",
            "Native ML-DSA-65 supported (run `regents auth pq-enroll` to provision).",
        )
    return "present", f"Local ML-DSA-65 key ready ({local_pq.pq_key_id[:24]}...)."


def mcp_ready() -> tuple[str, str]:
    try:
        ready_to_proxy()
    except CommandError:
        return "optional_missing", "Optional extra not installed (needed only for `regents mcp`)."
    return "installed", "regents mcp stdio bridge ready."


def browser_ready() -> tuple[str, str]:
    try:
        ready_to_browse()
    except CommandError:
        return (
            "optional_missing",
            "Optional extra not installed (needed only for `regents browser`).",
        )
    return "installed", "regents browser + Chromium ready."


def installed_plugins() -> tuple[str, str]:
    eps = sorted(ep.name for ep in entry_points(group="regents_cli.plugins"))
    if not eps:
        return "none", "No optional plugins installed (all hosted tools work via `regents tools`)."
    return "loaded", f"Loaded plugins: {', '.join(eps)}."


def health_answers(origin: str, timeout_ms: int) -> tuple[str, str]:
    body = send(origin, Request("GET", "/api/v1/health"), timeout_ms)
    status = body.get("status", "ok")
    return "answered", f"{origin}/api/v1/health answered ({status})."


def release_named(origin: str, timeout_ms: int) -> str | None:
    try:
        answered = send(origin, Request("GET", "/capabilities.json"), timeout_ms)
    except CommandError:
        return None
    cli = answered.get("cli")
    release = cli.get("release") if isinstance(cli, dict) else None
    return release if isinstance(release, str) and numbered(release) is not None else None


def release_current(host: str, named: str) -> tuple[str, str]:
    installed = version("regents-cli")
    mine = numbered(installed)
    if mine is not None and (numbered(named) or ()) > mine:
        return BEHIND, f"{host} names regents-cli {named}; this is {installed}."
    return "current", f"{host} names regents-cli {named}; this is {installed}."


def numbered(release: str) -> tuple[int, ...] | None:
    parts = release.split(".")
    return tuple(int(p) for p in parts) if all(p.isdigit() for p in parts) else None


def sign_in_good(site: str, origin: str, timeout_ms: int, *, may_sign: bool) -> tuple[str, str]:
    key = siwa.load_key()
    kept = siwa.load_receipt(site)
    if kept is None:
        return NOT_SIGNED_IN, "Not signed in yet; public MCP scopes work without signing in."
    if not may_sign and key is not None and kept.signed_by(key):
        return UNCHECKED, (
            f"Signed in as {kept.address} until {kept.receipt_expires_at}; not checked while "
            "the passkey is locked."
        )
    receipt = siwa.current(site, timeout_ms)
    if key is None or not receipt.signed_by(key):
        return "own_key", (
            f"Signed in with an outside wallet as {receipt.address} until "
            f"{receipt.receipt_expires_at}."
        )
    siwa.signs_for(site, origin, timeout_ms)
    told = siwa.confirm(site, receipt, origin, timeout_ms)
    listing, person = told["agentRegistration"], told["agentBook"]
    listed = f"registered at {listing['registryUrl']}" if listing else "not in ERC-8004 registry"
    vouched = f"World ID {person['humanId']}" if person else "no World ID accepted"
    return ACCEPTED, (
        f"Accepted {receipt.address} until {receipt.receipt_expires_at} ({listed}; {vouched})."
    )


def paired(origin: str, timeout_ms: int) -> tuple[str, str]:
    host = urlsplit(origin).netloc
    told = auth.pairing_status(origin, timeout_ms)
    if account_cmds.is_unpaired(told):
        raise CommandError(
            "agent_not_paired", f"No person's account is paired with this agent on {host}."
        )
    if told.get("status") == "person_not_here":
        raise CommandError(
            "person_not_here", f"Paired, but your person has not signed in on {host} yet."
        )
    return "paired", f"Paired with a person's account on {host}."


def updates(checks: list[dict[str, Any]]) -> list[Step]:
    return [
        human(f"Ask your person to update regents: uv tool upgrade regents-cli. {c['detail']}")
        for c in checks
        if c["code"] == BEHIND
    ]


def first_fix(
    machine: list[dict[str, Any]], site_rows: list[dict[str, Any]], origin: str, again: list[str]
) -> list[Step]:
    here = [row for row in machine if not row["ok"]]
    here += [row for row in site_rows if not row["ok"] and row["kind"] == "machine"]
    if here:
        row = here[0]
        step = (
            human(f"Install optional extras with {INSTALL} and {INSTALL_CHROMIUM}.")
            if row["code"] == "installation_incomplete"
            else human(f"Ask your person to fix this on this machine: {row['detail']}")
        )
        return [step, run(again, "Then check again.")]
    failed = [row for row in site_rows if not row["ok"]]
    row = min(failed, key=lambda r: ORDER.index(r["kind"]))
    host = urlsplit(origin).netloc
    once_more = run(again, "Then check again.")
    match row["kind"]:
        case "sign_in":
            return [sign_in(SITE), once_more]
        case "pairing" if row["code"] == "person_not_here":
            return [
                human(f"Ask your person to sign in on {host} once.", account_menu(host)),
                once_more,
            ]
        case "pairing":
            return [*pair_first(host), once_more]
        case "permission":
            return [human(f"Ask your person about this first: {row['detail']}"), once_more]
    detail = f"{row['check']}: {row['code']}: {row['detail']}"
    if not same_origin(origin, DEFAULT_ORIGIN):
        return [run(again, "Wait a minute, then check again."), elsewhere(origin, detail)]
    return [
        run(again, "Wait a minute, then check again."),
        search(host, None),
        patchbay(host, ("doctor",), row["code"], detail, None),
    ]


def all_held(rows: list[dict[str, Any]]) -> list[Step]:
    sign_ins = [row["code"] for row in rows if row["check"] == SIGN_IN]
    if UNCHECKED in sign_ins:
        return [
            done("Every check that needs no signing held."),
            run(
                ("regents", "auth", "status"),
                "Ask your person to confirm Touch ID, then re-run doctor to verify sign-in.",
            ),
        ]
    if sign_ins and all(code == NOT_SIGNED_IN for code in sign_ins):
        return [
            done(
                "Live regents.sh and public MCP tools answer; no sign-in needed for public reads."
            ),
            run(
                ("regents", "auth", "login"),
                "Sign in to unlock private and paired tools across all products.",
            ),
        ]
    return [done("Every check held; nothing more to run.")]
