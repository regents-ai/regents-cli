# Regents CLI (`regents-cli 2.0.0`)

This repository owns:
- **`regents-cli`** (`src/regents_cli/`): the lean core `regents` executable (~13 commands, zero static REST specs, live MCP + WebMCP discovery from `https://regents.sh`).
- **`regents-techtree`** (`packages/regents-techtree/`): optional plugin package discovered via `importlib.metadata.entry_points(group="regents_cli.plugins")` for local Techtree container/filesystem/crypto workflows (Climbs, Forge, Uplift, offline Post-Math signing & proof verification, and intake `.tar.gz` packing).

## Architecture laws

1. **Live discovery, zero vendored REST specs:** Never add static `commands.json`, `platforms.lock.json`, or vendored `openapi.json` / `tool_manifest.json` files back to `src/regents_cli/`. `regents tools`, `regents call`, `regents mcp`, and `regents browser` read directly from live `https://regents.sh` (`/mcp`, `/mcp/<scope>`, `/mcp/server-card`, `/capabilities.json`, and `/api/v1/<product>/capabilities`).
2. **Core stays minimal and fast:** Only add a core command to `src/regents_cli/` when it requires local machine state or transport that hosted MCP cannot perform (SIWA/PQ keys, passkey helper, Base tx signing, stdio MCP/WebMCP bridges, SSE feed daemon, offline `regents defend`, or thin convenience wrappers like `pair`, `whoami`, `overview`, `brief`, `doctor`).
3. **Hard cutover:** No compatibility aliases, no dual schemas, no silent fallback to retired domains (`techtree.sh`, `patchbay.help`, `keyfleet.ai`).
4. **Public phrasing:** Keep internal repository/template names out of public docs, help strings, errors, changelogs, and `next_steps`.
5. **Protected actions:** Never publish to PyPI, push tags, deploy, sign live writes, read `.env*`, or move value without explicit approval from the founder.

## Required validation

Run from repository root:

```sh
make check          # ruff format, ruff check, mypy --strict, pytest, defend invariants, wheel cap (< 500 KB)
make check-techtree # verify optional regents-techtree ReleaseCore digests
make release-check  # full check + isolated wheel install live read-only smoke test against https://regents.sh
```
