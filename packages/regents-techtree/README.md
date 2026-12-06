# `regents-techtree`

Optional local runner plugin for [`regents-cli`](../../README.md) (`>=2.0.0`).

Most Techtree reads and Uplift Factory order workflows run directly through hosted MCP with no
plugin installed:

```sh
regents tools --scope techtree
regents call techtree_experiments --scope techtree
```

Install `regents-techtree` when you need local filesystem, cryptographic, or container workflows:

- `regents techtree formal sign` — offline Ed25519 / ML-DSA-65 / hybrid Post-Math proof signing
- `regents techtree proof verify` — offline verification of Post-Math, Everystate, Model Climb, and Climb proof bundles
- `regents techtree orders create` — local sanitized intake `.tar.gz` / `.parquet` packing (`<= 5 MiB`)
- `regents techtree account project-package` — streaming download + SHA-256 verification of delivered project archives
- `regents techtree forge` / `uplift` / `climb` / `run` / `publish` / `withdraw` / `setup` / `doctor` — local Docker/Hermes Climb and Skill-forging runners

When installed alongside `regents-cli`, `regents techtree` registers automatically via the
`regents_cli.plugins` entry point.
