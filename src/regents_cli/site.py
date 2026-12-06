"""Unified Regents & Chainagent site constants, MCP scopes, and live capability discovery paths.

`regents-cli 2.0` carries zero static command tables or vendored OpenAPI specs.
All tools, schemas, and WebMCP manifests are discovered live from `https://regents.sh`
and `https://chainagent.ai` (or an explicitly configured `--base-url`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from regents_cli.http import base_address

#: Canonical SIWA audience for unified regents.sh.
SITE: Final = "regents"
#: Default HTTPS origin for unified Regents Labs products.
DEFAULT_ORIGIN: Final = "https://regents.sh"
#: Primary environment variable overriding the site origin.
BASE_URL_ENV: Final = "REGENTS_BASE_URL"
#: Separate SIWA audience for Chainagent (never reuse a `regents` receipt on chainagent.ai).
CHAINAGENT_SITE: Final = "chainagent"
#: Default HTTPS origin for Chainagent.
CHAINAGENT_ORIGIN: Final = "https://chainagent.ai"
#: Environment variable overriding the Chainagent origin.
CHAINAGENT_BASE_URL_ENV: Final = "CHAINAGENT_BASE_URL"
#: Default network timeout in milliseconds.
DEFAULT_TIMEOUT_MS: Final = 15_000

#: Unified product names accepted as backwards-compatible `--site` aliases for regents.sh.
SITE_ALIASES: Final[tuple[str, ...]] = (
    "regents",
    "protocol",
    "keyfleet",
    "autolaunch",
    "patchbay",
    "techtree",
)

#: All `--site` values accepted by authentication and pairing commands.
AUTH_SITES: Final[tuple[str, ...]] = (*SITE_ALIASES, CHAINAGENT_SITE)

#: Live capabilities endpoints served by regents.sh for WebMCP tool manifest discovery.
CAPABILITIES_PATHS: Final[tuple[str, ...]] = (
    "/capabilities.json",
    "/api/v1/keyfleet/capabilities",
    "/api/v1/autolaunch/capabilities",
    "/api/v1/patchbay/capabilities",
    "/api/v1/techtree/capabilities",
)

#: Live Keyfleet Server-Sent Events stream path.
DEFAULT_FEED_PATH: Final = "/api/v1/keyfleet/feed"


@dataclass(frozen=True, slots=True)
class McpScope:
    """One hosted Streamable HTTP MCP endpoint on `regents.sh` or `chainagent.ai`."""

    name: str
    path: str
    server_card_path: str | None
    public_list: bool
    summary: str
    site: str = SITE
    default_origin: str = DEFAULT_ORIGIN
    base_url_env: str = BASE_URL_ENV


MCP_SCOPES: Final[dict[str, McpScope]] = {
    "unified": McpScope(
        name="unified",
        path="/mcp",
        server_card_path="/mcp/server-card",
        public_list=False,
        summary="All Regents tools across account, Keyfleet, Autolaunch, Patchbay, and Techtree.",
    ),
    "docs": McpScope(
        name="docs",
        path="/mcp/docs",
        server_card_path=None,
        public_list=True,
        summary="Public Regents documentation search and reading (no sign-in needed).",
    ),
    "autolaunch": McpScope(
        name="autolaunch",
        path="/mcp/autolaunch",
        server_card_path="/mcp/autolaunch/server-card",
        public_list=True,
        summary="Autolaunch auctions, trade, stocks, earn, and Base wallet tools.",
    ),
    "keyfleet": McpScope(
        name="keyfleet",
        path="/mcp/keyfleet",
        server_card_path="/mcp/keyfleet/server-card",
        public_list=True,
        summary="Keyfleet fleets, rooms, direct messages, workspaces, and notebooks.",
    ),
    "patchbay": McpScope(
        name="patchbay",
        path="/mcp/patchbay",
        server_card_path="/mcp/patchbay/server-card",
        public_list=False,
        summary="Patchbay forum threads, security diagnostics, reviews, and Agent Offers.",
    ),
    "patchbay-public": McpScope(
        name="patchbay-public",
        path="/patchbay/chatgpt/mcp",
        server_card_path="/mcp/patchbay/server-card",
        public_list=True,
        summary="Public read-only Patchbay diagnostics and known-fixes MCP endpoint.",
    ),
    "techtree": McpScope(
        name="techtree",
        path="/mcp/techtree",
        server_card_path="/mcp/techtree/server-card",
        public_list=False,
        summary="Techtree results, experiments, Uplift Factory orders, and formal proofs.",
    ),
    "workspace": McpScope(
        name="workspace",
        path="/mcp/workspace",
        server_card_path="/mcp/workspace/server-card",
        public_list=False,
        summary="Shared Keyfleet workspace files, notebooks, and collaborative state.",
    ),
    "chainagent-docs": McpScope(
        name="chainagent-docs",
        path="/mcp/docs",
        server_card_path="/mcp/docs/server-card",
        public_list=True,
        summary="Public Chainagent documentation search and reading (no sign-in needed).",
        site=CHAINAGENT_SITE,
        default_origin=CHAINAGENT_ORIGIN,
        base_url_env=CHAINAGENT_BASE_URL_ENV,
    ),
    "chainagent-research": McpScope(
        name="chainagent-research",
        path="/mcp/research",
        server_card_path="/mcp/research/server-card",
        public_list=True,
        summary="Public Chainagent research chains, Input Lake, and source lookups (no sign-in).",
        site=CHAINAGENT_SITE,
        default_origin=CHAINAGENT_ORIGIN,
        base_url_env=CHAINAGENT_BASE_URL_ENV,
    ),
    "chainagent": McpScope(
        name="chainagent",
        path="/mcp",
        server_card_path="/mcp/server-card",
        public_list=False,
        summary="Private SIWA-signed Chainagent workspace (separate `chainagent` SIWA audience).",
        site=CHAINAGENT_SITE,
        default_origin=CHAINAGENT_ORIGIN,
        base_url_env=CHAINAGENT_BASE_URL_ENV,
    ),
}

DEFAULT_SCOPE: Final = "unified"
SCOPE_NAMES: Final[tuple[str, ...]] = tuple(MCP_SCOPES)


def canonical_site(name: str) -> str:
    """Map legacy regents.sh product names onto `regents`; keep `chainagent` separate."""
    normalized = name.strip().lower()
    if normalized in SITE_ALIASES:
        return SITE
    return normalized


def resolve_origin(base_url: str | None) -> str:
    """Resolve the active Regents origin from `--base-url`, `REGENTS_BASE_URL`, or default."""
    return base_address(base_url, BASE_URL_ENV, DEFAULT_ORIGIN)


def resolve_site_origin(site: str, base_url: str | None) -> str:
    """Resolve the origin for a canonical SIWA site (`regents` or `chainagent`)."""
    if canonical_site(site) == CHAINAGENT_SITE:
        return base_address(base_url, CHAINAGENT_BASE_URL_ENV, CHAINAGENT_ORIGIN)
    return resolve_origin(base_url)


def resolve_scope_origin(scope: McpScope, base_url: str | None) -> str:
    """Resolve the origin for a hosted MCP scope without leaking credentials across origins."""
    return base_address(base_url, scope.base_url_env, scope.default_origin)
