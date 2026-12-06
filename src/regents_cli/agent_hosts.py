"""Local MCP server bridges for agent hosts: `regents mcp` and `regents browser`.

- `regents mcp [--scope ...]`: stdio-to-Streamable-HTTP bridge that signs requests with this
  machine's SIWA agent key and targets `/mcp` (unified) or any product scope `/mcp/<scope>`.
- `regents browser`: sandboxed Chromium WebMCP host backed by live capability manifests fetched
  from `https://regents.sh` (zero stale bundled manifests).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from importlib import import_module
from pathlib import Path

import click

from regents_cli import siwa
from regents_cli.errors import CommandError
from regents_cli.http import Request
from regents_cli.next_steps import human
from regents_cli.site import (
    AUTH_SITES,
    DEFAULT_SCOPE,
    DEFAULT_TIMEOUT_MS,
    MCP_SCOPES,
    SCOPE_NAMES,
    SITE,
    canonical_site,
    resolve_scope_origin,
    resolve_site_origin,
)

#: Installs regents-cli with what `regents browser` and `regents mcp` both need.
INSTALL = "uv tool install --python 3.14 'regents-cli[browser,mcp]'"
#: Installs the Chromium `regents browser` drives.
INSTALL_CHROMIUM = "uvx --from 'playwright==1.64.*' playwright install chromium"

type Signer = Callable[[Request], Awaitable[dict[str, str]]]

BASE_URL = click.Option(
    ["--base-url"],
    help="The site's address, such as http://localhost:4000 for local development.",
)


def browser_command() -> click.Command:
    @click.command(
        "browser",
        help="Open regents.sh pages and their WebMCP tools in a sandboxed Chromium for your "
        "agent host. Signed tools are verified against live capability manifests from regents.sh "
        "and signed once per call with this machine's agent key.\n\n"
        f"Install extras and Chromium:\n\n\b\n{INSTALL}\n{INSTALL_CHROMIUM}",
        params=[BASE_URL],
    )
    @click.option(
        "--site",
        default=SITE,
        show_default=True,
        type=click.Choice(sorted(set(AUTH_SITES))),
        help="Site origin and SIWA audience (`regents` or `chainagent`).",
    )
    @click.option("--show-browser", is_flag=True, help="Show the browser window.")
    @click.option(
        "--timeout-ms",
        type=click.IntRange(1, 300_000),
        default=DEFAULT_TIMEOUT_MS,
        show_default=True,
        help="Timeout when loading live capability manifests.",
    )
    def run(site: str, base_url: str | None, show_browser: bool, timeout_ms: int) -> None:
        target_site = canonical_site(site)
        origin = resolve_site_origin(target_site, base_url)
        ready_to_browse()
        from regents_cli import webmcp_host

        manifest = webmcp_host.fetch_live_manifest(origin, timeout_ms=timeout_ms)
        bridge = webmcp_host.Bridge(
            origin=origin,
            manifest=manifest,
            sign=key_signer(target_site, origin),
        )
        host = webmcp_host.PageHost(bridge=bridge, show=show_browser)
        webmcp_host.server(target_site, host).run("stdio")

    return run


def mcp_command() -> click.Command:
    @click.command(
        "mcp",
        help="Bridge a hosted Regents or Chainagent MCP server over stdio for your agent host "
        "(Claude Code, Codex, Cursor, Antigravity, Hermes). Defaults to unified regents.sh/mcp; "
        "pass --scope for one endpoint (docs, autolaunch, keyfleet, patchbay, patchbay-public, "
        "techtree, workspace, chainagent-docs, chainagent-research, chainagent).\n\n"
        f"Install extra:\n\n\b\n{INSTALL}",
        params=[BASE_URL],
    )
    @click.option(
        "--scope",
        default=DEFAULT_SCOPE,
        show_default=True,
        type=click.Choice(SCOPE_NAMES),
        help="Hosted MCP scope to proxy.",
    )
    def run(scope: str, base_url: str | None) -> None:
        ready_to_proxy()
        import anyio

        from regents_cli import mcp_proxy

        chosen = MCP_SCOPES[scope]
        origin = resolve_scope_origin(chosen, base_url)
        if chosen.public_list:
            signer = optional_key_signer(chosen.site, origin)
        else:
            siwa.current(chosen.site, DEFAULT_TIMEOUT_MS)
            signer = key_signer(chosen.site, origin)
        anyio.run(mcp_proxy.serve, origin + chosen.path, signer)

    return run


def key_signer(site: str, origin: str) -> Signer:
    """Sign every request for `origin` using this machine's SIWA key and receipt."""

    async def sign(request: Request) -> dict[str, str]:
        receipt = await asyncio.to_thread(siwa.current, site, DEFAULT_TIMEOUT_MS)
        return await asyncio.to_thread(siwa.sign, request, receipt, origin)

    return sign


def optional_key_signer(site: str, origin: str) -> Signer:
    """Sign requests when a local SIWA receipt and key exist; otherwise send unsigned."""

    async def sign(request: Request) -> dict[str, str]:
        def _maybe_sign() -> dict[str, str]:
            receipt = siwa.load_receipt(site)
            key = siwa.load_key()
            if receipt is None or key is None or not receipt.signed_by(key):
                return {}
            if not receipt.fresh(siwa.RENEW_MARGIN_SECONDS):
                receipt = siwa.sign_in_with_key(site, key, DEFAULT_TIMEOUT_MS)
            return siwa.sign(request, receipt, origin)

        return await asyncio.to_thread(_maybe_sign)

    return sign


def _installed(command: str, modules: tuple[str, ...], install: str) -> None:
    """Refuse to start when an extra the command needs is missing, saying how to add it."""
    for module in modules:
        try:
            import_module(module)
        except ImportError:
            raise CommandError(
                "installation_incomplete",
                f"{command} needs a part of regents-cli this installation lacks.",
                next_steps=[human(f"Install it with {install}, then start again.")],
            ) from None


def ready_to_proxy() -> None:
    """Refuse to start `regents mcp` without the mcp extra, saying how to add it."""
    _installed("regents mcp", ("anyio", "httpx2", "mcp", "mcp_types"), INSTALL)


def ready_to_browse() -> None:
    """Refuse to start without the browser extra and its Chromium, saying how to add them."""
    _installed("regents browser", ("jsonschema", "mcp", "playwright"), INSTALL)
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        executable = playwright.chromium.executable_path
    if not Path(executable).is_file():
        raise CommandError(
            "installation_incomplete",
            "regents browser needs Playwright's Chromium, which is not on this machine.",
            next_steps=[human(f"Install it with {INSTALL_CHROMIUM}, then start again.")],
        )
