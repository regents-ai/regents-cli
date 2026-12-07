"""Verify allowlisted Repair Record invariants, leakage rules, digest tamper detection,
and clean-environment reproduction across all `regents defend` recipes.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from pydantic import ValidationError

from regents_cli.defend.recipes import (
    RECIPES,
    apply_container_nonroot_runtime,
    apply_dockerfile_openssl35_pqc_runtime,
    apply_rustls_pq_kex_preference,
    apply_tls_minimum_v13_config,
    check_cbom_p0_broken_primitives,
    check_container_nonroot_runtime,
    check_dockerfile_openssl35_pqc_runtime,
    check_fail_closed_persistence_and_shield,
    check_rustls_pq_kex_preference,
    check_shielded_wallet_fail_closed_invariants,
    check_tls_minimum_v13_config,
)
from regents_cli.defend.record import (
    LEAKAGE_RULE_COUNT,
    LEAKAGE_RULES,
    PostureState,
    RecordedCheck,
    RepairRecord,
    build_repair_record,
    scan_for_leakage,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_temp_repo(root: Path, name: str, rel_file: str, content: str) -> tuple[Path, str]:
    repo = root / name
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "verify@regents.invalid")
    _git(repo, "config", "user.name", "Verifier")
    target = repo / rel_file
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", rel_file)
    _git(repo, "commit", "-q", "-m", "initial")
    return repo, _git(repo, "rev-parse", "HEAD")


def test_allowlist_and_leakage_rules() -> None:
    base_check = RecordedCheck(
        recipe_id="container-nonroot-runtime",
        target_repo="regents-ai/example",
        target_file="hub/Dockerfile",
        base_commit="a1b2c3d4e5f60",
        repaired_commit="0f1e2d3c4b5a6",
        check_kind="dockerfile-final-stage-user",
        before_status="fail",
        after_status="pass",
        before_findings=1,
        after_findings=0,
        summary="Final runtime stage drops privileges with USER node across 2 stage(s).",
        observed_at="2026-11-29T18:00:00Z",
    )
    posture = PostureState(
        implemented=True,
        released=False,
        active=False,
        enforced=False,
        note="Implemented in source; image rebuild still required to enforce.",
    )
    record = build_repair_record(recorded_check=base_check, posture=posture)
    assert record.verify_integrity() == []

    # 1. Unknown fields MUST fail closed (strict allowlisted schema).
    raw = record.model_dump(mode="json")
    raw["raw_prompt"] = "do not allow raw prompts"
    try:
        RepairRecord.model_validate(raw)
    except ValidationError:
        pass
    else:
        raise AssertionError("Expected ValidationError on extra allowlist field")

    # 2. Tampering with a single field MUST fail record_digest verification.
    tampered = record.model_dump(mode="json")
    tampered["posture"]["enforced"] = True
    tampered_model = RepairRecord.model_validate(tampered)
    issues = tampered_model.verify_integrity()
    assert any("record_digest mismatch" in issue for issue in issues), issues

    # 3. Specified leakage classes MUST be caught across every single named rule.
    leakage_samples = [
        ("aws_access_key", "AKIAIOSFODNN7EXAMPLE"),
        ("openai_or_anthropic_key", "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789"),
        ("github_token", "ghp_abcdefghijklmnopqrstuvwxyz123456"),
        ("slack_token", "xoxb-1234567890-abcdefghij"),
        ("stripe_key", "sk_live_abcdefghijklmnop1234"),
        ("cloak_pass", "cloak-" + "ab" * 16),
        ("fly_token", "fm1r_abcdefghijklmnopqrstuvwxyz1234"),
        ("pem_private_key", "-----BEGIN RSA PRIVATE KEY-----"),
        ("jwt_token", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijk12345"),
        ("auth_header", "Bearer secret-token-12345678"),
        ("private_or_loopback_ip", "reached 10.42.0.15 over mesh"),
        ("private_or_loopback_ip_v6", "connected to fdaa:4c:ea45:a7b::2"),
        ("internal_hostname", "spoke to graph.keyfleet.internal"),
        ("internal_hostname_fly", "probed sentinel-regent.fly.dev"),
        ("local_filesystem_path", "read /Users/alice/project/Dockerfile"),
        ("email_address", "contact ops@example.com"),
        ("env_secret_assignment", "FLY_API_TOKEN=supersecretvalue"),
    ]
    matched_rules: set[str] = set()
    for label, sample in leakage_samples:
        hits = scan_for_leakage({"summary": sample})
        assert hits, f"Expected leakage rule hit for class {label}"
        for hit in hits:
            if "'" in hit:
                matched_rules.add(hit.split("'")[1])
    expected_rules = {name for name, _ in LEAKAGE_RULES}
    assert matched_rules == expected_rules, (
        f"Leakage coverage mismatch: missing={expected_rules - matched_rules}"
    )


def _run_apply_reproduce_cycle(
    root: Path,
    *,
    repo_name: str,
    recipe_id: str,
    rel_file: str,
    before_text: str,
) -> dict[str, object]:
    from regents_cli.app import main as cli_main

    repo, base_sha = _init_temp_repo(root, repo_name, rel_file, before_text)
    assert (
        cli_main(
            [
                "defend",
                "run",
                "--target",
                str(repo),
                "--recipe",
                recipe_id,
                "--file",
                rel_file,
                "--repo-slug",
                f"regents-ai/{repo_name}",
                "--apply",
                "--json",
            ]
        )
        == 0
    )
    _git(repo, "add", rel_file)
    _git(repo, "commit", "-q", "-m", f"apply {recipe_id}")
    repaired_sha = _git(repo, "rev-parse", "HEAD")

    record_file = root / f"{repo_name}-record.json"
    repro_file = root / f"{repo_name}-repro.json"
    assert (
        cli_main(
            [
                "defend",
                "run",
                "--target",
                str(repo),
                "--recipe",
                recipe_id,
                "--file",
                rel_file,
                "--repo-slug",
                f"regents-ai/{repo_name}",
                "--base-commit",
                base_sha,
                "--repaired-commit",
                repaired_sha,
                "--out",
                str(record_file),
                "--json",
            ]
        )
        == 0
    )
    assert cli_main(["defend", "preview", str(record_file), "--json"]) == 0
    assert (
        cli_main(
            [
                "defend",
                "reproduce",
                str(record_file),
                "--repo",
                str(repo),
                "--reproduced-by",
                "clean-env-check",
                "--out",
                str(repro_file),
                "--json",
            ]
        )
        == 0
    )
    final_data: dict[str, object] = json.loads(repro_file.read_text(encoding="utf-8"))
    repro = final_data["reproduction"]
    assert isinstance(repro, dict)
    assert repro["matches_recorded_check"] is True
    assert repro["recorded_check_reproduced"] is True
    assert repro["repair_effective"] is True
    assert repro["reapply_matches_repaired"] is True
    assert repro["exact_patch_reproduced"] is True
    return final_data


def test_all_defense_recipes_and_clean_reproduction() -> None:
    assert len(RECIPES) == 7

    # 1. container-nonroot-runtime
    docker_nonroot_before = (
        "FROM node:24.22.1-slim AS build\n"
        "RUN npm ci\n"
        "\n"
        "FROM node:24.22.1-slim AS runtime\n"
        "WORKDIR /app\n"
        "COPY --from=build /repo/dist ./dist\n"
        "EXPOSE 3000\n"
        'CMD ["node", "dist/index.mjs"]\n'
    )
    chk_before = check_container_nonroot_runtime(docker_nonroot_before)
    assert chk_before.status == "fail" and chk_before.findings == 1
    assert chk_before.recommended_user == "node"
    repaired, changed, user = apply_container_nonroot_runtime(docker_nonroot_before)
    assert changed and user == "node" and "USER node\nEXPOSE 3000" in repaired
    assert check_container_nonroot_runtime(repaired).status == "pass"

    annotated_root = (
        "FROM python:3.12-slim\n"
        "# defend:allow-root: drops privileges internally\n"
        "USER root\n"
        'CMD ["python3"]\n'
    )
    assert check_container_nonroot_runtime(annotated_root).status == "pass"

    # 2. dockerfile-openssl35-pqc-runtime
    docker_bookworm = (
        "FROM hexpm/elixir:1.19.4-erlang-29.1.2-debian-bookworm-20260406-slim AS build\n"
        "RUN mix release\n"
        "\n"
        "FROM debian:bookworm-slim AS runtime\n"
        "RUN apt-get update && apt-get install -y openssl ca-certificates\n"
        "USER nobody\n"
        'CMD ["/app/bin/server", "start"]\n'
    )
    assert check_dockerfile_openssl35_pqc_runtime(docker_bookworm).status == "fail"
    trixie_fixed, trixie_changed, _ = apply_dockerfile_openssl35_pqc_runtime(docker_bookworm)
    assert trixie_changed and "FROM debian:trixie-slim AS runtime" in trixie_fixed
    assert check_dockerfile_openssl35_pqc_runtime(trixie_fixed).status == "pass"

    # 3. rustls-pq-kex-preference
    cargo_ring = (
        "[package]\n"
        'name = "gateway-client"\n'
        'version = "0.1.0"\n'
        "\n"
        "[dependencies]\n"
        'rustls = { version = "0.23.46", default-features = false, '
        'features = ["ring", "std", "tls12"] }\n'
    )
    assert check_rustls_pq_kex_preference(cargo_ring).status == "fail"
    cargo_aws, aws_changed, _ = apply_rustls_pq_kex_preference(cargo_ring)
    assert aws_changed and '"aws-lc-rs"' in cargo_aws and '"ring"' not in cargo_aws
    assert check_rustls_pq_kex_preference(cargo_aws).status == "pass"

    # 4. tls-minimum-v13-config (nginx + Elixir :ssl)
    nginx_tls12 = "server {\n    listen 443 ssl;\n    ssl_protocols TLSv1.2 TLSv1.3;\n}\n"
    assert check_tls_minimum_v13_config(nginx_tls12).status == "fail"
    nginx_tls13, tls_changed, _ = apply_tls_minimum_v13_config(nginx_tls12)
    assert tls_changed and "ssl_protocols TLSv1.3;" in nginx_tls13
    assert check_tls_minimum_v13_config(nginx_tls13).status == "pass"

    elixir_tls12 = 'ssl_opts = [versions: [:"tlsv1.3", :"tlsv1.2"], verify: :verify_peer]\n'
    assert check_tls_minimum_v13_config(elixir_tls12).status == "fail"
    elixir_tls13, ex_changed, _ = apply_tls_minimum_v13_config(elixir_tls12)
    assert ex_changed and 'versions: [:"tlsv1.3"]' in elixir_tls13
    assert check_tls_minimum_v13_config(elixir_tls13).status == "pass"

    # 5. cbom-p0-broken-primitives (audit-only + comment decoy clean)
    py_broken = (
        "import hashlib\n"
        "# hashlib.md5(b'commented-out decoy')\n"
        "def digest_token(data: bytes) -> str:\n"
        "    return hashlib.sha1(data).hexdigest()\n"
    )
    py_fixed = (
        "import hashlib\n"
        "# hashlib.md5(b'commented-out decoy')\n"
        "def digest_token(data: bytes) -> str:\n"
        "    return hashlib.sha256(data).hexdigest()\n"
    )
    chk_p0_fail = check_cbom_p0_broken_primitives(py_broken)
    assert chk_p0_fail.status == "fail" and chk_p0_fail.findings == 1
    assert "SHA-1" in chk_p0_fail.summary and "MD5" not in chk_p0_fail.summary
    assert check_cbom_p0_broken_primitives(py_fixed).status == "pass"

    # 6. fail-closed-persistence-and-shield (audit-only)
    swift_journal_bad = (
        "public struct Journal {\n"
        "    public func load() -> Snapshot {\n"
        "        guard let data = try? Data(contentsOf: file),\n"
        "            let decoded = try? JSONDecoder().decode(Snapshot.self, from: data)\n"
        "        else { return .empty }\n"
        "        return decoded\n"
        "    }\n"
        "    public func save(_ s: Snapshot) {\n"
        "        bounded.pendingCCTPBurns = Array(bounded.pendingCCTPBurns.prefix(10))\n"
        "    }\n"
        "}\n"
    )
    swift_journal_fixed = (
        "public struct Journal {\n"
        "    public func load() -> Snapshot { loadChecked().snapshot }\n"
        "    private static func ensureQuarantinedCorruptBytes(\n"
        "        _ d: Data, beside f: URL\n"
        "    ) -> URL? { nil }\n"
        "}\n"
    )
    chk_fc_fail = check_fail_closed_persistence_and_shield(swift_journal_bad)
    assert chk_fc_fail.status == "fail" and chk_fc_fail.findings == 2
    assert check_fail_closed_persistence_and_shield(swift_journal_fixed).status == "pass"

    # 7. shielded-wallet-fail-closed-invariants (audit-only)
    sw_http_bad = (
        'if let Ok(proxy_url) = std::env::var("HTTPS_PROXY") {\n'
        "    builder = builder.proxy(Proxy::https(proxy_url.trim())?);\n"
        "}\n"
    )
    sw_http_fixed = (
        'if let Ok(proxy_url) = std::env::var("HTTPS_PROXY") {\n'
        "    builder = builder.proxy(Proxy::all(proxy_url.trim())?);\n"
        "}\n"
    )
    chk_sw_fail = check_shielded_wallet_fail_closed_invariants(sw_http_bad)
    assert chk_sw_fail.status == "fail" and chk_sw_fail.findings == 1
    assert "http-proxy-clearnet-bypass" in chk_sw_fail.summary
    assert check_shielded_wallet_fail_closed_invariants(sw_http_fixed).status == "pass"

    sw_ts_bad = (
        "    pub async fn block_timestamp(&self, number: u64) -> Result<u64, Failure> {\n"
        "        let block = self\n"
        "            .primary()\n"
        "            .get_block_by_number(number.into())\n"
        "            .await?;\n"
        "        Ok(block.header.timestamp)\n"
        "    }\n"
    )
    chk_ts_fail = check_shielded_wallet_fail_closed_invariants(sw_ts_bad)
    assert chk_ts_fail.status == "fail" and "quorum-block-timestamp-bypass" in chk_ts_fail.summary

    # End-to-end CLI clean-environment reproduction across ALL 5 recipes.
    from regents_cli.app import main as cli_main

    with tempfile.TemporaryDirectory(prefix="regents-defend-e2e-") as tmp:
        root = Path(tmp)
        assert cli_main(["defend", "recipes", "--json"]) == 0

        _run_apply_reproduce_cycle(
            root,
            repo_name="sample-nonroot",
            recipe_id="container-nonroot-runtime",
            rel_file="hub/Dockerfile",
            before_text=docker_nonroot_before,
        )
        _run_apply_reproduce_cycle(
            root,
            repo_name="sample-trixie",
            recipe_id="dockerfile-openssl35-pqc-runtime",
            rel_file="Dockerfile",
            before_text=docker_bookworm,
        )
        _run_apply_reproduce_cycle(
            root,
            repo_name="sample-rustls",
            recipe_id="rustls-pq-kex-preference",
            rel_file="Cargo.toml",
            before_text=cargo_ring,
        )
        _run_apply_reproduce_cycle(
            root,
            repo_name="sample-tls13",
            recipe_id="tls-minimum-v13-config",
            rel_file="nginx.conf",
            before_text=nginx_tls12,
        )

        # Audit-only recipe: refuses --apply, succeeds on manual patch + clean reproduction.
        cbom_repo, cbom_base = _init_temp_repo(root, "sample-cbom", "auth/hash.py", py_broken)
        assert (
            cli_main(
                [
                    "defend",
                    "run",
                    "--target",
                    str(cbom_repo),
                    "--recipe",
                    "cbom-p0-broken-primitives",
                    "--file",
                    "auth/hash.py",
                    "--repo-slug",
                    "regents-ai/sample-cbom",
                    "--apply",
                    "--json",
                ]
            )
            != 0
        )
        (cbom_repo / "auth/hash.py").write_text(py_fixed, encoding="utf-8")
        _git(cbom_repo, "add", "auth/hash.py")
        _git(cbom_repo, "commit", "-q", "-m", "replace sha1 with sha256")
        cbom_repaired = _git(cbom_repo, "rev-parse", "HEAD")

        cbom_record = root / "cbom-record.json"
        cbom_repro = root / "cbom-repro.json"
        assert (
            cli_main(
                [
                    "defend",
                    "run",
                    "--target",
                    str(cbom_repo),
                    "--recipe",
                    "cbom-p0-broken-primitives",
                    "--file",
                    "auth/hash.py",
                    "--repo-slug",
                    "regents-ai/sample-cbom",
                    "--base-commit",
                    cbom_base,
                    "--repaired-commit",
                    cbom_repaired,
                    "--out",
                    str(cbom_record),
                    "--json",
                ]
            )
            == 0
        )
        assert cli_main(["defend", "preview", str(cbom_record), "--json"]) == 0
        assert (
            cli_main(
                [
                    "defend",
                    "reproduce",
                    str(cbom_record),
                    "--repo",
                    str(cbom_repo),
                    "--reproduced-by",
                    "clean-env-check",
                    "--out",
                    str(cbom_repro),
                    "--json",
                ]
            )
            == 0
        )
        cbom_data = json.loads(cbom_repro.read_text(encoding="utf-8"))
        assert cbom_data["reproduction"]["matches_recorded_check"] is True
        assert cbom_data["reproduction"]["reapply_matches_repaired"] is False

        # 6th recipe: fail-closed-persistence-and-shield clean reproduction.
        fc_repo, fc_base = _init_temp_repo(
            root, "sample-fc", "app/Journal.swift", swift_journal_bad
        )
        (fc_repo / "app/Journal.swift").write_text(swift_journal_fixed, encoding="utf-8")
        _git(fc_repo, "add", "app/Journal.swift")
        _git(fc_repo, "commit", "-q", "-m", "quarantine corrupt journal and stop burn eviction")
        fc_repaired = _git(fc_repo, "rev-parse", "HEAD")

        fc_record = root / "fc-record.json"
        fc_repro = root / "fc-repro.json"
        assert (
            cli_main(
                [
                    "defend",
                    "run",
                    "--target",
                    str(fc_repo),
                    "--recipe",
                    "fail-closed-persistence-and-shield",
                    "--file",
                    "app/Journal.swift",
                    "--repo-slug",
                    "regents-ai/sample-fc",
                    "--base-commit",
                    fc_base,
                    "--repaired-commit",
                    fc_repaired,
                    "--out",
                    str(fc_record),
                    "--json",
                ]
            )
            == 0
        )
        assert cli_main(["defend", "preview", str(fc_record), "--json"]) == 0
        assert (
            cli_main(
                [
                    "defend",
                    "reproduce",
                    str(fc_record),
                    "--repo",
                    str(fc_repo),
                    "--reproduced-by",
                    "clean-env-check",
                    "--out",
                    str(fc_repro),
                    "--json",
                ]
            )
            == 0
        )
        fc_data = json.loads(fc_repro.read_text(encoding="utf-8"))
        assert fc_data["reproduction"]["matches_recorded_check"] is True
        assert fc_data["reproduction"]["base_check_status"] == "fail"
        assert fc_data["reproduction"]["repaired_check_status"] == "pass"

        # 7th recipe: shielded-wallet-fail-closed-invariants clean reproduction.
        sw_repo, sw_base = _init_temp_repo(
            root, "sample-sw", "wallet/engine/src/http.rs", sw_http_bad
        )
        (sw_repo / "wallet/engine/src/http.rs").write_text(sw_http_fixed, encoding="utf-8")
        _git(sw_repo, "add", "wallet/engine/src/http.rs")
        _git(sw_repo, "commit", "-q", "-m", "route all http and https traffic through HTTPS_PROXY")
        sw_repaired = _git(sw_repo, "rev-parse", "HEAD")

        sw_record = root / "sw-record.json"
        sw_repro = root / "sw-repro.json"
        assert (
            cli_main(
                [
                    "defend",
                    "run",
                    "--target",
                    str(sw_repo),
                    "--recipe",
                    "shielded-wallet-fail-closed-invariants",
                    "--file",
                    "wallet/engine/src/http.rs",
                    "--repo-slug",
                    "regents-ai/sample-sw",
                    "--base-commit",
                    sw_base,
                    "--repaired-commit",
                    sw_repaired,
                    "--out",
                    str(sw_record),
                    "--json",
                ]
            )
            == 0
        )
        assert cli_main(["defend", "preview", str(sw_record), "--json"]) == 0
        assert (
            cli_main(
                [
                    "defend",
                    "reproduce",
                    str(sw_record),
                    "--repo",
                    str(sw_repo),
                    "--reproduced-by",
                    "clean-env-check",
                    "--out",
                    str(sw_repro),
                    "--json",
                ]
            )
            == 0
        )
        sw_data = json.loads(sw_repro.read_text(encoding="utf-8"))
        assert sw_data["reproduction"]["matches_recorded_check"] is True
        assert sw_data["reproduction"]["recorded_check_reproduced"] is True
        assert sw_data["reproduction"]["repair_effective"] is True
        assert sw_data["reproduction"]["base_check_status"] == "fail"
        assert sw_data["reproduction"]["repaired_check_status"] == "pass"


def main() -> int:
    test_allowlist_and_leakage_rules()
    test_all_defense_recipes_and_clean_reproduction()
    print(
        f"defend invariants: {len(RECIPES)} recipes (4 deterministic apply + 3 audit), "
        f"{LEAKAGE_RULE_COUNT} leakage classes, allowlist, digest tamper, "
        "and clean reproduction PASS"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
