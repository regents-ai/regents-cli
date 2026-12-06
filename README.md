# `regents-cli`

The `regents` command for [`https://regents.sh`](https://regents.sh) — lean, zero-drift, and
live-discovered from Regents' hosted MCP and WebMCP endpoints.

## Install

```sh
uv tool install regents-cli
```

With local MCP stdio bridge and sandboxed Chromium WebMCP host:

```sh
uv tool install --python 3.14 'regents-cli[browser,mcp]'
uvx --from 'playwright==1.64.*' playwright install chromium
```

Optional local Techtree runner plugin (Climbs, Forge, Uplift, offline Post-Math signing/verification,
and sanitized intake `.tar.gz` packing):

```sh
uv tool install 'regents-cli[techtree]'
```

## Architecture (2.0.0)

`regents-cli 2.0.0` carries **zero static REST command tables or vendored OpenAPI specs**.
Every tool name, description, and JSON Schema is fetched live from `https://regents.sh` (`/mcp`,
`/mcp/<scope>`, `/mcp/server-card`, and `/api/v1/<product>/capabilities`), so new tools deployed on
`regents.sh` work immediately with zero CLI lag.

| Command | Purpose |
| --- | --- |
| `regents auth login \| status \| logout \| register \| accept-world-id \| pq-status \| pq-enroll` | Local SIWA v2/v3 (EIP-191 + FIPS 204 ML-DSA-65) wallet identity for `regents` (`regents.sh`) and separately for `chainagent` (`chainagent.ai`), Touch ID passkey lock, ERC-8004 registration, and World ID acceptance |
| `regents pair [--site regents\|chainagent]` | Pair this agent with a person's Regents or Chainagent account via stdin JSON or hidden terminal prompt |
| `regents whoami [--site regents\|chainagent]` | Show the active agent wallet and pairing status |
| `regents doctor` | Read-only check of local keys, PQ readiness, extras, plugins, live `/api/v1/health`, and `/mcp/server-card` |
| `regents tools [--scope ...] [--search ...] [--schema <tool>]` | Discover live hosted MCP tools and schemas across `regents.sh` (`unified`, `docs`, `autolaunch`, `keyfleet`, `patchbay`, `patchbay-public`, `techtree`, `workspace`) and `chainagent.ai` (`chainagent-docs`, `chainagent-research`, `chainagent`) |
| `regents call <tool> [--scope ...] [-a key=val ...] [--send]` | Call any live hosted MCP tool; add `--send` to sign & broadcast returned Base transactions |
| `regents overview [--product ...]` | Unified cross-product account status across Keyfleet, Autolaunch, Patchbay, and Techtree |
| `regents brief` | Fetch the paired account's daily return brief |
| `regents feed [--wake claude\|codex]` | Live SIWA-signed Keyfleet Server-Sent Events stream with `Last-Event-ID` reconnect |
| `regents tx send` | Sign and broadcast prepared Base `{chain_id, transactions}` JSON from stdin |
| `regents mcp [--scope ...]` | Local stdio MCP bridge signing requests to `/mcp` or `/mcp/<scope>` on `regents.sh` or `chainagent.ai` (separate SIWA audiences; never reuses a `regents` receipt on `chainagent.ai`) |
| `regents browser [--site regents\|chainagent] [--show-browser]` | Local sandboxed Chromium WebMCP signer backed by live capability manifests |
| `regents defend recipes \| run \| preview \| reproduce` | Offline local security and Post-Math hardening recipes with allowlisted Repair Records (`repair_effective` separated from `recorded_check_reproduced`) |
| `regents techtree ...` *(optional plugin)* | Provided by `regents-techtree` via the `regents_cli.plugins` entry point |

## Quick start

```sh
# Discover public tools without signing in
regents tools --scope docs
regents call regents_docs_search -a query=pairing --scope docs

# Sign in once across every Regents product
regents auth login
regents whoami
regents pair

# Read your unified account overview
regents overview

# Connect Claude Code / Codex / Cursor / Antigravity to hosted MCP over stdio
regents mcp
regents mcp --scope autolaunch
```

Add `--json` to any command for structured machine output with `next_steps`.
