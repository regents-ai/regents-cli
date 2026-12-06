"""Deterministic defense recipes: inspect, apply minimal repair, and verify."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

_FROM_RE = re.compile(r"^\s*FROM(?:\s+--[A-Za-z0-9_=-]+)*\s+(\S+)(?:\s+AS\s+(\S+))?", re.IGNORECASE)
_USER_RE = re.compile(r"^\s*USER\s+(\S+)", re.IGNORECASE)
_ANCHOR_RE = re.compile(r"^\s*(?:EXPOSE|HEALTHCHECK|ENTRYPOINT|CMD)\b", re.IGNORECASE)
_ALLOW_ROOT_RE = re.compile(r"^\s*#\s*defend:allow-root:", re.IGNORECASE)
_ALLOW_LEGACY_OPENSSL_RE = re.compile(r"^\s*#\s*defend:allow-legacy-openssl:", re.IGNORECASE)
_ALLOW_CLASSICAL_KEX_RE = re.compile(r"^\s*(?:#|//)\s*defend:allow-classical-kex:", re.IGNORECASE)
_ALLOW_TLS12_RE = re.compile(r"^\s*(?:#|//)\s*defend:allow-tls12:", re.IGNORECASE)
_ALLOW_LEGACY_CRYPTO_RE = re.compile(r"^\s*(?:#|//)\s*defend:allow-legacy-crypto:", re.IGNORECASE)
_ALLOW_FAIL_OPEN_RE = re.compile(r"^\s*(?:#|//)\s*defend:allow-fail-open:", re.IGNORECASE)

_SILENT_JSON_JOURNAL_LOAD_RE = re.compile(
    r"func\s+load\s*\(\s*\)[^{]*\{[^}]*try\?\s+JSONDecoder\(\)\.decode\([^)]*\)[^}]*else\s*\{\s*return\s+(?:\.empty|\[\])\s*\}",
    re.DOTALL,
)
_PENDING_BURN_TRUNCATE_RE = re.compile(r"pendingCCTPBurns\s*=\s*Array\([^)]*\.prefix\(")
_COLLECT_SECRETS_IGNORE_KEY_RE = re.compile(r"for\s*\(\s*_\s*,\s*nested\s*\)\s+in\s+dict\b")
_SCRUB_RAW_DATA_IMAGE_RE = re.compile(
    r"func\s+scrubSecretsObject\b[\s\S]{0,400}hasPrefix\(\s*\"data:image/\"\s*\)"
)
_RUST_FETCH_REPORT_RE = re.compile(
    r"pub\s+fn\s+fetch_report\b[\s\S]{0,700}request\s*\(",
)
_RUST_FETCH_ITA_RE = re.compile(
    r"pub\s+fn\s+fetch_ita_tokens\b[\s\S]{0,900}\bget\s*\(",
)

# Shielded Wallet fail-closed invariant patterns (RailOxide Phase 4A).
_SW_PROXY_HTTPS_ONLY_RE = re.compile(r"\bProxy::https\s*\(")
_SW_BLOCK_TS_FN_RE = re.compile(
    r"pub\s+async\s+fn\s+block_timestamp\b[\s\S]*?\n\s{4}\}",
)
_SW_SILENT_RECOVERY_SAVE_RE = re.compile(
    r"saved\.recovery_rows\s*=\s*self\.recovery_rows\.clone\(\);[\s\S]{0,160}let\s+_\s*=\s*self\.state\.save\(&saved\);",
)
_SW_SWEEP_REQ_RE = re.compile(r"pub\s+struct\s+SweepEphemeralRequest\b")
_SW_CREDIT_BEFORE_VAULT_RE = re.compile(
    r"post_isolated_settlement_notice\([\s\S]{0,700}\.await\?;[\s\S]{0,500}self\.ephemeral_vaults\.push\(",
)
_SW_AUDIT_REPORT_PASSING_RE = re.compile(
    r"public\s+var\s+allCriticalChecksPassing:\s*Bool\s*\{([^}]*)\}",
)

_LEGACY_DEBIAN_CODENAME_RE = re.compile(r"\b(bookworm|bullseye|buster)\b", re.IGNORECASE)
_LEGACY_UBUNTU_RE = re.compile(
    r"(?:^|/)ubuntu:(?:20\.04|22\.04|focal|jammy)\b",
    re.IGNORECASE,
)

# Matches single-line rustls dependency declarations in Cargo.toml.
_RUSTLS_TOML_LINE_RE = re.compile(r"^(\s*rustls\s*=\s*\{)(.*)(\}\s*(?:#.*)?)$")
_FEATURES_LIST_RE = re.compile(r"(features\s*=\s*\[)([^\]]*)(\])")
_RING_FEATURE_RE = re.compile(r'(["\'])ring\1')
_AWS_LC_RS_FEATURE_RE = re.compile(r'(["\'])aws-lc-rs\1')
_DEFAULT_FEATURES_FALSE_RE = re.compile(r"\bdefault-features\s*=\s*false\b")

# TLS 1.3 minimum enforcement across nginx, HAProxy, Caddy, and Elixir/Erlang :ssl configs.
_NGINX_SSL_PROTOCOLS_RE = re.compile(
    r"^(\s*ssl_protocols\s+)([^;#]+)(;.*)$",
    re.IGNORECASE,
)
_HAPROXY_SSL_MIN_VER_RE = re.compile(
    r"^(\s*ssl-min-ver\s+)(TLSv1(?:\.[012])?(?!\.\d))(.*)$",
    re.IGNORECASE,
)
_CADDY_PROTOCOLS_RE = re.compile(
    r"^(\s*protocols\s+)([^#\n]+)(.*)$",
    re.IGNORECASE,
)
_ERLANG_TLS_VERSIONS_RE = re.compile(
    r"(\bversions\s*:\s*\[)([^\]]*)(\])",
)
_LEGACY_TLS_TOKEN_RE = re.compile(
    r"\b(?:TLSv1(?:\.[012])?(?!\.\d)|tls1\.[012]|SSLv[23])\b|:\"tlsv1\.[012]\"|:'tlsv1\.[012]'",
    re.IGNORECASE,
)

# P0 broken cryptographic primitives (matches Campaign 5 CBOM-Auditor-14B p0_broken taxonomy).
_P0_BROKEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "MD5",
        re.compile(
            r"\b(?:hashlib\.md5|crypto\.createHash\(\s*['\"]md5['\"]|:crypto\.hash\(\s*:md5\b|md5\.New\(|MessageDigest\.getInstance\(\s*['\"]MD5['\"])",
            re.IGNORECASE,
        ),
    ),
    (
        "SHA-1",
        re.compile(
            r"\b(?:hashlib\.sha1|crypto\.createHash\(\s*['\"]sha1['\"]|:crypto\.hash\(\s*:sha\b|sha1\.New\(|MessageDigest\.getInstance\(\s*['\"]SHA-?1['\"])",
            re.IGNORECASE,
        ),
    ),
    (
        "RC4",
        re.compile(
            r"\b(?:ARC4|RC4|EVP_rc4|rc4_init)\b|['\"]rc4['\"]",
            re.IGNORECASE,
        ),
    ),
    (
        "AES-ECB",
        re.compile(
            r"\b(?:MODE_ECB|AES/ECB|aes-(?:128|192|256)-ecb|:aes_(?:128|192|256)_ecb)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "DES/3DES",
        re.compile(
            r"\b(?:DESede|3DES|des-ede3|TripleDES|:des_ede3_cbc|:des_cbc)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "RSA-1024",
        re.compile(
            r"(?:key_size|modulusLength|bits)\s*[:=]\s*1024\b|\bgenerate_key\(\s*:rsa\s*,\s*\{\s*1024\b",
            re.IGNORECASE,
        ),
    ),
)


@dataclass(frozen=True)
class RecipeSpec:
    """Public metadata describing one defense recipe."""

    recipe_id: str
    title: str
    check_kind: str
    summary: str
    supports_apply: bool = True
    default_file: str | None = None
    default_posture_note: str = (
        "Implemented in source; rebuild and live deploy still required to enforce."
    )


@dataclass(frozen=True)
class StageAudit:
    """Audit result for one Dockerfile stage."""

    stage_index: int
    base_image: str
    stage_name: str | None
    start_line: int
    end_line: int
    effective_user: str | None
    allow_root_annotated: bool
    is_nonroot: bool


@dataclass(frozen=True)
class CheckOutcome:
    """Structured result of checking one target file with a defense recipe."""

    status: Literal["fail", "pass"]
    findings: int
    summary: str
    effective_user: str | None = None
    recommended_user: str | None = None


RECIPES: dict[str, RecipeSpec] = {
    "container-nonroot-runtime": RecipeSpec(
        recipe_id="container-nonroot-runtime",
        title="Container Non-Root Runtime",
        check_kind="dockerfile-final-stage-user",
        summary=(
            "Checks that a Dockerfile's final runtime stage drops privileges to a non-root USER "
            "and can insert the image's canonical unprivileged USER directive."
        ),
        supports_apply=True,
        default_file="Dockerfile",
        default_posture_note=(
            "Implemented in source; image rebuild and live deploy still required to enforce."
        ),
    ),
    "dockerfile-openssl35-pqc-runtime": RecipeSpec(
        recipe_id="dockerfile-openssl35-pqc-runtime",
        title="Dockerfile OpenSSL 3.5+ PQC Runtime",
        check_kind="dockerfile-debian-openssl35-runtime",
        summary=(
            "Checks that a Dockerfile's final runtime stage avoids legacy Debian bookworm/"
            "bullseye (OpenSSL <= 3.0) so native FIPS 203/204 ML-KEM and ML-DSA work, and can "
            "upgrade to trixie."
        ),
        supports_apply=True,
        default_file="Dockerfile",
        default_posture_note=(
            "Upgraded runtime base image in source; container rebuild and deploy required."
        ),
    ),
    "rustls-pq-kex-preference": RecipeSpec(
        recipe_id="rustls-pq-kex-preference",
        title="Rustls aws-lc-rs Post-Quantum Provider",
        check_kind="cargo-rustls-aws-lc-rs-provider",
        summary=(
            "Checks Cargo.toml rustls dependencies for ring-only crypto providers that lack hybrid "
            "X25519MLKEM768 key exchange and can switch features to aws-lc-rs."
        ),
        supports_apply=True,
        default_file="Cargo.toml",
        default_posture_note=(
            "Switched rustls provider in Cargo.toml; verify kx_groups order, rebuild, and release."
        ),
    ),
    "tls-minimum-v13-config": RecipeSpec(
        recipe_id="tls-minimum-v13-config",
        title="TLS 1.3 Minimum Protocol Enforcement",
        check_kind="tls-config-minimum-version-1-3",
        summary=(
            "Checks nginx, HAProxy, Caddy, or Erlang/Elixir TLS configs for legacy TLS 1.0/1.1/1.2 "
            "downgrade paths that strip hybrid PQ key exchange and can enforce TLS 1.3 only."
        ),
        supports_apply=True,
        default_file=None,
        default_posture_note=(
            "Enforced TLS 1.3 minimum in config source; reload edge and probe live to verify."
        ),
    ),
    "cbom-p0-broken-primitives": RecipeSpec(
        recipe_id="cbom-p0-broken-primitives",
        title="P0 Broken Cryptographic Primitives Audit",
        check_kind="source-p0-broken-crypto-scan",
        summary=(
            "Scans a source file for P0 broken cryptographic primitives (MD5, SHA-1, RC4, AES-ECB, "
            "DES/3DES, RSA-1024) while skipping comments and allowlisted lines."
        ),
        supports_apply=False,
        default_file=None,
        default_posture_note=(
            "Verified P0 broken primitives removed in source; run test suite and deploy to enforce."
        ),
    ),
    "fail-closed-persistence-and-shield": RecipeSpec(
        recipe_id="fail-closed-persistence-and-shield",
        title="Fail-Closed Persistence, Clock, Shield & PQ Preflight Audit",
        check_kind="source-fail-closed-invariants-scan",
        summary=(
            "Audits persistence journals, spend ledgers, JSON/Unicode privacy shields, and PQ TLS "
            "preflight fetchers for fail-open, rollback, eviction, and smuggling bypasses."
        ),
        supports_apply=False,
        default_file=None,
        default_posture_note=(
            "Implemented and verified in source and chaos tests; release build required to enforce."
        ),
    ),
    "shielded-wallet-fail-closed-invariants": RecipeSpec(
        recipe_id="shielded-wallet-fail-closed-invariants",
        title="Shielded Wallet Fail-Closed Chaos Invariants Audit",
        check_kind="shielded-wallet-fail-closed-scan",
        summary=(
            "Audits Shielded Wallet Rust and Swift code for HTTPS_PROXY http:// clearnet bypass, "
            "quorum block_timestamp spoofing, silent RecoveryRow save drops, unbounded quote TTLs, "
            "monotonic clock rollback, sweep destination injection, stranded ephemeral vaults, and "
            "permissive privacy audit gates."
        ),
        supports_apply=False,
        default_file=None,
        default_posture_note=(
            "Audited via deterministic Phase 4A chaos suite; source fix and release build required."
        ),
    ),
}


def _is_root_user(spec: str | None) -> bool:
    if spec is None:
        return True
    user_part = spec.split(":", 1)[0].strip().lower()
    return user_part in {"", "root", "0"}


def _recommended_user_for_base(base_image: str) -> str:
    # Strip digest and tag to inspect the repository leaf cleanly.
    no_digest = base_image.split("@", 1)[0]
    repo = no_digest.split(":", 1)[0].lower()
    leaf = repo.rsplit("/", 1)[-1]
    if leaf == "node":
        return "node"
    return "nobody"


def _parse_dockerfile_stages(text: str) -> list[StageAudit]:
    lines = text.splitlines()
    raw_stages: list[tuple[str, str | None, int, int]] = []
    current_base: str | None = None
    current_name: str | None = None
    current_start = 0

    for idx, line in enumerate(lines):
        match = _FROM_RE.match(line)
        if match:
            if current_base is not None:
                raw_stages.append((current_base, current_name, current_start, idx - 1))
            current_base = match.group(1)
            current_name = match.group(2)
            current_start = idx
    if current_base is not None:
        raw_stages.append((current_base, current_name, current_start, len(lines) - 1))

    audits: list[StageAudit] = []
    for stage_idx, (base_image, stage_name, start_line, end_line) in enumerate(raw_stages):
        effective_user: str | None = None
        allow_root = False
        for line in lines[start_line : end_line + 1]:
            if _ALLOW_ROOT_RE.match(line):
                allow_root = True
            user_match = _USER_RE.match(line)
            if user_match:
                effective_user = user_match.group(1)
        is_nonroot = allow_root or not _is_root_user(effective_user)
        audits.append(
            StageAudit(
                stage_index=stage_idx,
                base_image=base_image,
                stage_name=stage_name,
                start_line=start_line,
                end_line=end_line,
                effective_user=effective_user,
                allow_root_annotated=allow_root,
                is_nonroot=is_nonroot,
            )
        )
    return audits


# ---------------------------------------------------------------------------
# Recipe 1: container-nonroot-runtime
# ---------------------------------------------------------------------------


def check_container_nonroot_runtime(dockerfile_text: str) -> CheckOutcome:
    """Check whether the final runtime stage of a Dockerfile runs as a non-root user."""
    stages = _parse_dockerfile_stages(dockerfile_text)
    if not stages:
        return CheckOutcome(
            status="fail",
            findings=1,
            summary="No FROM stage found in Dockerfile.",
        )
    final = stages[-1]
    if final.allow_root_annotated:
        return CheckOutcome(
            status="pass",
            findings=0,
            summary="Final runtime stage carries an explicit defend:allow-root justification.",
            effective_user=final.effective_user or "root",
        )
    if final.is_nonroot:
        return CheckOutcome(
            status="pass",
            findings=0,
            summary=(
                f"Final runtime stage drops privileges with USER {final.effective_user} "
                f"across {len(stages)} stage(s)."
            ),
            effective_user=final.effective_user,
        )
    recommended = _recommended_user_for_base(final.base_image)
    current = final.effective_user or "root (default)"
    return CheckOutcome(
        status="fail",
        findings=1,
        summary=(
            f"Final runtime stage runs as {current} without a non-root USER directive "
            f"(recommended: USER {recommended})."
        ),
        effective_user=final.effective_user,
        recommended_user=recommended,
    )


def apply_container_nonroot_runtime(dockerfile_text: str) -> tuple[str, bool, str]:
    """Insert a canonical non-root USER directive into the final runtime stage if missing."""
    before = check_container_nonroot_runtime(dockerfile_text)
    if before.status == "pass":
        return dockerfile_text, False, before.effective_user or "nonroot"

    stages = _parse_dockerfile_stages(dockerfile_text)
    if not stages:
        raise ValueError("Cannot repair Dockerfile with no FROM stage.")
    final = stages[-1]
    chosen_user = _recommended_user_for_base(final.base_image)

    trailing_newline = dockerfile_text.endswith("\n")
    lines = dockerfile_text.splitlines()

    insert_at = final.end_line + 1
    for idx in range(final.start_line + 1, final.end_line + 1):
        if _ANCHOR_RE.match(lines[idx]):
            insert_at = idx
            break

    insertion = [
        "# Drop privileges for the runtime process.",
        f"USER {chosen_user}",
    ]
    updated_lines = [*lines[:insert_at], *insertion, *lines[insert_at:]]
    updated_text = "\n".join(updated_lines) + ("\n" if trailing_newline else "")
    return updated_text, True, chosen_user


# ---------------------------------------------------------------------------
# Recipe 2: dockerfile-openssl35-pqc-runtime
# ---------------------------------------------------------------------------


def check_dockerfile_openssl35_pqc_runtime(dockerfile_text: str) -> CheckOutcome:
    """Check that the final runtime stage avoids Debian bookworm/bullseye or Ubuntu <= 22.04."""
    stages = _parse_dockerfile_stages(dockerfile_text)
    if not stages:
        return CheckOutcome(
            status="fail",
            findings=1,
            summary="No FROM stage found in Dockerfile.",
        )
    lines = dockerfile_text.splitlines()
    final = stages[-1]
    for line in lines[final.start_line : final.end_line + 1]:
        if _ALLOW_LEGACY_OPENSSL_RE.match(line):
            return CheckOutcome(
                status="pass",
                findings=0,
                summary="Final runtime stage carries an explicit defend:allow-legacy-openssl note.",
            )

    legacy_deb = _LEGACY_DEBIAN_CODENAME_RE.search(final.base_image)
    if legacy_deb:
        codename = legacy_deb.group(1).lower()
        return CheckOutcome(
            status="fail",
            findings=1,
            summary=(
                f"Final runtime stage uses Debian {codename} (OpenSSL < 3.5, lacks native "
                f"ML-KEM/ML-DSA); upgrade base image to trixie."
            ),
        )
    if _LEGACY_UBUNTU_RE.search(final.base_image):
        return CheckOutcome(
            status="fail",
            findings=1,
            summary=(
                "Final runtime stage uses legacy Ubuntu (OpenSSL < 3.5, lacks native "
                "ML-KEM/ML-DSA); upgrade to Debian trixie or OpenSSL 3.5+."
            ),
        )
    return CheckOutcome(
        status="pass",
        findings=0,
        summary=(
            f"Final runtime stage avoids legacy Debian/Ubuntu OpenSSL < 3.5 base images "
            f"across {len(stages)} stage(s)."
        ),
    )


def apply_dockerfile_openssl35_pqc_runtime(dockerfile_text: str) -> tuple[str, bool, str]:
    """Upgrade legacy Debian codenames (bookworm/bullseye/buster) in the final stage to trixie."""
    before = check_dockerfile_openssl35_pqc_runtime(dockerfile_text)
    if before.status == "pass":
        return dockerfile_text, False, "trixie"

    stages = _parse_dockerfile_stages(dockerfile_text)
    if not stages:
        raise ValueError("Cannot repair Dockerfile with no FROM stage.")
    final = stages[-1]
    if not _LEGACY_DEBIAN_CODENAME_RE.search(final.base_image):
        raise ValueError(
            "Automatic repair supports Debian bookworm/bullseye/buster base images; "
            "upgrade non-Debian OpenSSL < 3.5 images manually."
        )

    trailing_newline = dockerfile_text.endswith("\n")
    lines = dockerfile_text.splitlines()
    old_from = lines[final.start_line]
    new_from = _LEGACY_DEBIAN_CODENAME_RE.sub("trixie", old_from, count=1)
    lines[final.start_line] = new_from
    updated_text = "\n".join(lines) + ("\n" if trailing_newline else "")
    return updated_text, new_from != old_from, "trixie"


# ---------------------------------------------------------------------------
# Recipe 3: rustls-pq-kex-preference
# ---------------------------------------------------------------------------


def check_rustls_pq_kex_preference(cargo_toml_text: str) -> CheckOutcome:
    """Check Cargo.toml for rustls pinned to ring or missing aws-lc-rs hybrid PQ crypto provider."""
    lines = cargo_toml_text.splitlines()
    if any(_ALLOW_CLASSICAL_KEX_RE.match(line) for line in lines):
        return CheckOutcome(
            status="pass",
            findings=0,
            summary="Cargo.toml carries an explicit defend:allow-classical-kex justification.",
        )

    rustls_lines = 0
    bad_ring = 0
    bad_no_provider = 0
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _RUSTLS_TOML_LINE_RE.match(line)
        if not match:
            continue
        rustls_lines += 1
        body = match.group(2)
        has_aws = bool(_AWS_LC_RS_FEATURE_RE.search(body))
        has_ring = bool(_RING_FEATURE_RE.search(body))
        no_default = bool(_DEFAULT_FEATURES_FALSE_RE.search(body))
        if has_ring and not has_aws:
            bad_ring += 1
        elif no_default and not has_aws:
            bad_no_provider += 1

    total_bad = bad_ring + bad_no_provider
    if total_bad > 0:
        detail = (
            "uses ring without aws-lc-rs"
            if bad_ring > 0
            else "disables default-features without aws-lc-rs"
        )
        return CheckOutcome(
            status="fail",
            findings=total_bad,
            summary=(
                f"Found {total_bad} rustls dependency entry that {detail}, blocking hybrid "
                "X25519MLKEM768 key exchange."
            ),
        )
    if rustls_lines == 0:
        return CheckOutcome(
            status="pass",
            findings=0,
            summary="No ring-only rustls inline dependency entries found in Cargo.toml.",
        )
    return CheckOutcome(
        status="pass",
        findings=0,
        summary=(
            f"All {rustls_lines} rustls Cargo.toml dependency entry/entries allow aws-lc-rs "
            "for hybrid PQ key exchange."
        ),
    )


def apply_rustls_pq_kex_preference(cargo_toml_text: str) -> tuple[str, bool, str]:
    """Switch ring-only or providerless rustls entries in Cargo.toml to aws-lc-rs."""
    before = check_rustls_pq_kex_preference(cargo_toml_text)
    if before.status == "pass":
        return cargo_toml_text, False, "aws-lc-rs"

    trailing_newline = cargo_toml_text.endswith("\n")
    lines = cargo_toml_text.splitlines()
    changed = False
    new_lines: list[str] = []

    for line in lines:
        match = _RUSTLS_TOML_LINE_RE.match(line)
        if not match:
            new_lines.append(line)
            continue
        prefix, body, suffix = match.group(1), match.group(2), match.group(3)
        has_aws = bool(_AWS_LC_RS_FEATURE_RE.search(body))
        has_ring = bool(_RING_FEATURE_RE.search(body))
        no_default = bool(_DEFAULT_FEATURES_FALSE_RE.search(body))

        if has_ring and not has_aws:
            updated_body = _RING_FEATURE_RE.sub('"aws-lc-rs"', body)
            new_lines.append(f"{prefix}{updated_body}{suffix}")
            changed = True
        elif no_default and not has_aws:
            feat_match = _FEATURES_LIST_RE.search(body)
            if feat_match:
                existing = feat_match.group(2).strip()
                new_list = f'"aws-lc-rs", {existing}' if existing else '"aws-lc-rs"'
                updated_body = (
                    body[: feat_match.start()]
                    + f"{feat_match.group(1)}{new_list}{feat_match.group(3)}"
                    + body[feat_match.end() :]
                )
            else:
                updated_body = body.rstrip() + ', features = ["aws-lc-rs"]'
            new_lines.append(f"{prefix}{updated_body}{suffix}")
            changed = True
        else:
            new_lines.append(line)

    updated_text = "\n".join(new_lines) + ("\n" if trailing_newline else "")
    return updated_text, changed, "aws-lc-rs"


# ---------------------------------------------------------------------------
# Recipe 4: tls-minimum-v13-config
# ---------------------------------------------------------------------------


def check_tls_minimum_v13_config(config_text: str) -> CheckOutcome:
    """Check TLS server config for legacy TLS 1.0/1.1/1.2 downgrade paths."""
    lines = config_text.splitlines()
    if any(_ALLOW_TLS12_RE.match(line) for line in lines):
        return CheckOutcome(
            status="pass",
            findings=0,
            summary="TLS config carries an explicit defend:allow-tls12 justification.",
        )

    findings = 0
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("//"):
            continue
        if (
            (_NGINX_SSL_PROTOCOLS_RE.match(line) and _LEGACY_TLS_TOKEN_RE.search(line))
            or _HAPROXY_SSL_MIN_VER_RE.match(line)
            or (_CADDY_PROTOCOLS_RE.match(line) and _LEGACY_TLS_TOKEN_RE.search(line))
            or (_ERLANG_TLS_VERSIONS_RE.search(line) and _LEGACY_TLS_TOKEN_RE.search(line))
        ):
            findings += 1

    if findings > 0:
        return CheckOutcome(
            status="fail",
            findings=findings,
            summary=(
                f"Found {findings} TLS directive allowing legacy TLS <= 1.2 downgrade off "
                "TLS 1.3 hybrid PQ key exchange."
            ),
        )
    return CheckOutcome(
        status="pass",
        findings=0,
        summary="TLS configuration enforces TLS 1.3 minimum with no legacy TLS <= 1.2 downgrade.",
    )


def apply_tls_minimum_v13_config(config_text: str) -> tuple[str, bool, str]:
    """Rewrite legacy TLS protocol directives to enforce TLS 1.3 only."""
    before = check_tls_minimum_v13_config(config_text)
    if before.status == "pass":
        return config_text, False, "TLSv1.3"

    trailing_newline = config_text.endswith("\n")
    lines = config_text.splitlines()
    changed = False
    new_lines: list[str] = []

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("//"):
            new_lines.append(line)
            continue

        nginx_m = _NGINX_SSL_PROTOCOLS_RE.match(line)
        if nginx_m and _LEGACY_TLS_TOKEN_RE.search(line):
            new_lines.append(f"{nginx_m.group(1)}TLSv1.3{nginx_m.group(3)}")
            changed = True
            continue

        haproxy_m = _HAPROXY_SSL_MIN_VER_RE.match(line)
        if haproxy_m:
            new_lines.append(f"{haproxy_m.group(1)}TLSv1.3{haproxy_m.group(3)}")
            changed = True
            continue

        caddy_m = _CADDY_PROTOCOLS_RE.match(line)
        if caddy_m and _LEGACY_TLS_TOKEN_RE.search(line):
            new_lines.append(f"{caddy_m.group(1)}tls1.3{caddy_m.group(3)}")
            changed = True
            continue

        if _ERLANG_TLS_VERSIONS_RE.search(line) and _LEGACY_TLS_TOKEN_RE.search(line):
            updated = _ERLANG_TLS_VERSIONS_RE.sub(r'\1:"tlsv1.3"\3', line)
            new_lines.append(updated)
            changed = True
            continue

        new_lines.append(line)

    updated_text = "\n".join(new_lines) + ("\n" if trailing_newline else "")
    return updated_text, changed, "TLSv1.3"


# ---------------------------------------------------------------------------
# Recipe 5: cbom-p0-broken-primitives (audit & commit-diff verification)
# ---------------------------------------------------------------------------


def check_cbom_p0_broken_primitives(source_text: str) -> CheckOutcome:
    """Scan source text for P0 broken crypto primitives (MD5/SHA-1/RC4/AES-ECB/3DES/RSA-1024)."""
    lines = source_text.splitlines()
    matched_classes: list[str] = []
    findings = 0

    for line in lines:
        stripped = line.strip()
        if (
            not stripped
            or stripped.startswith("#")
            or stripped.startswith("//")
            or stripped.startswith("/*")
            or stripped.startswith("*")
        ):
            continue
        if _ALLOW_LEGACY_CRYPTO_RE.search(line):
            continue
        for label, pattern in _P0_BROKEN_PATTERNS:
            if pattern.search(line):
                findings += 1
                if label not in matched_classes:
                    matched_classes.append(label)

    if findings > 0:
        joined = ", ".join(matched_classes)
        return CheckOutcome(
            status="fail",
            findings=findings,
            summary=f"Found {findings} P0 broken cryptographic call(s): {joined}.",
        )
    return CheckOutcome(
        status="pass",
        findings=0,
        summary=(
            "No P0 broken cryptographic primitives (MD5/SHA-1/RC4/AES-ECB/3DES/RSA-1024) found."
        ),
    )


# ---------------------------------------------------------------------------
# Recipe 6: fail-closed-persistence-and-shield (audit & commit-diff verification)
# ---------------------------------------------------------------------------


def check_fail_closed_persistence_and_shield(source_text: str) -> CheckOutcome:
    """Audit persistence journals, spend ledgers, privacy shields, and PQ TLS preflight."""
    if any(_ALLOW_FAIL_OPEN_RE.match(line) for line in source_text.splitlines()):
        return CheckOutcome(
            status="pass",
            findings=0,
            summary="Source carries an explicit defend:allow-fail-open justification.",
        )

    matched_gaps: list[str] = []

    # 1. Silent corrupt-JSON fail-open in persistence journal load().
    if (
        _SILENT_JSON_JOURNAL_LOAD_RE.search(source_text)
        and "ensureQuarantinedCorruptBytes" not in source_text
        and "quarantineCorruptBytes" not in source_text
    ):
        matched_gaps.append("silent-corrupt-journal-fail-open")

    # 2. Silent eviction of active unminted cross-chain CCTP burns.
    if _PENDING_BURN_TRUNCATE_RE.search(source_text):
        matched_gaps.append("pending-burn-eviction")

    # 3. SpendLedger tracking daily caps without monotonic clock-rollback guard.
    if (
        "actor SpendLedger" in source_text
        and "dailyCommittedMicroUSD" in source_text
        and ("highWaterTimestamp" not in source_text or "clockRollback" not in source_text)
    ):
        matched_gaps.append("clock-rollback-cap-bypass")

    # 4. PrivacyShield invisible Unicode, JSON key, duplicate-key, and data-URI smuggling gaps.
    if "func stripInvisibleSmugglingChars" in source_text and (
        "0x00AD" not in source_text or "0x202A" not in source_text or "0xE0000" not in source_text
    ):
        matched_gaps.append("partial-unicode-strip")
    if "func collectSecrets(" in source_text and _COLLECT_SECRETS_IGNORE_KEY_RE.search(source_text):
        matched_gaps.append("ignored-json-keys")
    if _SCRUB_RAW_DATA_IMAGE_RE.search(source_text):
        matched_gaps.append("broad-data-uri-exempt")
    if "func scanRequestJSONForSecrets(" in source_text and "hasDuplicateKeys" not in source_text:
        matched_gaps.append("duplicate-key-bypass")

    # 5. Rust NEAR preflight fetchers sending HTTP bytes before enforcing require_pq.
    if _RUST_FETCH_REPORT_RE.search(source_text) and "fetch_report_with_policy" not in source_text:
        matched_gaps.append("preflight-report-pq-leak")
    if _RUST_FETCH_ITA_RE.search(source_text) and "fetch_ita_tokens_with_policy" not in source_text:
        matched_gaps.append("preflight-ita-pq-leak")

    if matched_gaps:
        joined = ", ".join(matched_gaps)
        return CheckOutcome(
            status="fail",
            findings=len(matched_gaps),
            summary=f"Found {len(matched_gaps)} fail-closed invariant gap(s): {joined}.",
        )
    return CheckOutcome(
        status="pass",
        findings=0,
        summary=(
            "All checked fail-closed persistence, clock-rollback, shield, and PQ preflight "
            "invariants hold."
        ),
    )


# ---------------------------------------------------------------------------
# Recipe 7: shielded-wallet-fail-closed-invariants (audit & commit-diff verification)
# ---------------------------------------------------------------------------


def check_shielded_wallet_fail_closed_invariants(source_text: str) -> CheckOutcome:
    """Audit Shielded Wallet Rust/Swift sources for Phase 4A chaos fail-closed gaps."""
    if any(_ALLOW_FAIL_OPEN_RE.match(line) for line in source_text.splitlines()):
        return CheckOutcome(
            status="pass",
            findings=0,
            summary="Source carries an explicit defend:allow-fail-open justification.",
        )

    matched_gaps: list[str] = []

    # RED-1: HTTPS_PROXY configured via Proxy::https only (allows http:// clearnet leak).
    if (
        "HTTPS_PROXY" in source_text
        and _SW_PROXY_HTTPS_ONLY_RE.search(source_text)
        and "Proxy::all" not in source_text
    ):
        matched_gaps.append("http-proxy-clearnet-bypass")

    # RED-2: QuorumRpc::block_timestamp querying only primary without quorum consensus.
    ts_match = _SW_BLOCK_TS_FN_RE.search(source_text)
    if (
        ts_match
        and re.search(r"\bself\s*\.\s*primary\s*\(\s*\)", ts_match.group(0))
        and "require_quorum_agreement" not in ts_match.group(0)
        and "quorum" not in ts_match.group(0).lower()
    ):
        matched_gaps.append("quorum-block-timestamp-bypass")

    # RED-3: Silent discard of RecoveryRow persistence error before broadcaster submit.
    if _SW_SILENT_RECOVERY_SAVE_RE.search(source_text):
        matched_gaps.append("silent-recovery-row-save-drop")

    # RED-4 (Rust + Swift): Unbounded far-future quote TTL and clock-rollback resurrection.
    if "pub fn verify_swap_quote(" in source_text and "MAX_QUOTE_LIFETIME_SECS" not in source_text:
        matched_gaps.append("unbounded-quote-ttl")
    if (
        "public enum PrivateSwapQuoteVerifier" in source_text
        and "maxQuoteLifetimeSeconds" not in source_text
    ):
        matched_gaps.append("unbounded-quote-ttl")
    if (
        "public actor ConsumedSwapQuoteLedger" in source_text
        and "highWaterUnix" not in source_text
        and "highWaterTimestamp" not in source_text
    ):
        matched_gaps.append("clock-rollback-quote-resurrection")

    # RED-5 (Rust): SweepEphemeralRequest missing #[serde(deny_unknown_fields)].
    sweep_match = _SW_SWEEP_REQ_RE.search(source_text)
    if sweep_match:
        prefix_window = source_text[max(0, sweep_match.start() - 200) : sweep_match.start()]
        if "deny_unknown_fields" not in prefix_window:
            matched_gaps.append("sweep-ephemeral-unknown-fields")

    # RED-5B (Swift): PrivacyAuditReport.allCriticalChecksPassing omitting encryption/perms check.
    audit_match = _SW_AUDIT_REPORT_PASSING_RE.search(source_text)
    if audit_match:
        body = audit_match.group(1)
        if "stateFileEncryptedV2" not in body or "statePermissionsOctal" not in body:
            matched_gaps.append("audit-report-unencrypted-or-permissive-pass")

    # RED-6: post_isolated_settlement_notice returning early before recording ephemeral_vaults.
    if _SW_CREDIT_BEFORE_VAULT_RE.search(source_text):
        matched_gaps.append("ephemeral-vault-stranded-on-credit-drop")

    if matched_gaps:
        joined = ", ".join(matched_gaps)
        return CheckOutcome(
            status="fail",
            findings=len(matched_gaps),
            summary=f"Found {len(matched_gaps)} Shielded Wallet fail-closed gap(s): {joined}.",
        )
    return CheckOutcome(
        status="pass",
        findings=0,
        summary="All checked Shielded Wallet Phase 4A fail-closed invariants hold.",
    )


# ---------------------------------------------------------------------------
# Generic recipe dispatch
# ---------------------------------------------------------------------------


def check_recipe_text(recipe_id: str, text: str) -> CheckOutcome:
    """Run the named defense recipe check over file text."""
    if recipe_id == "container-nonroot-runtime":
        return check_container_nonroot_runtime(text)
    if recipe_id == "dockerfile-openssl35-pqc-runtime":
        return check_dockerfile_openssl35_pqc_runtime(text)
    if recipe_id == "rustls-pq-kex-preference":
        return check_rustls_pq_kex_preference(text)
    if recipe_id == "tls-minimum-v13-config":
        return check_tls_minimum_v13_config(text)
    if recipe_id == "cbom-p0-broken-primitives":
        return check_cbom_p0_broken_primitives(text)
    if recipe_id == "fail-closed-persistence-and-shield":
        return check_fail_closed_persistence_and_shield(text)
    if recipe_id == "shielded-wallet-fail-closed-invariants":
        return check_shielded_wallet_fail_closed_invariants(text)
    raise ValueError(f"Unknown defense recipe: {recipe_id}")


def apply_recipe_text(recipe_id: str, text: str) -> tuple[str, bool, str]:
    """Apply the named deterministic repair over file text."""
    if recipe_id == "container-nonroot-runtime":
        return apply_container_nonroot_runtime(text)
    if recipe_id == "dockerfile-openssl35-pqc-runtime":
        return apply_dockerfile_openssl35_pqc_runtime(text)
    if recipe_id == "rustls-pq-kex-preference":
        return apply_rustls_pq_kex_preference(text)
    if recipe_id == "tls-minimum-v13-config":
        return apply_tls_minimum_v13_config(text)
    if recipe_id in RECIPES:
        raise ValueError(f"Recipe '{recipe_id}' is audit-only and does not support --apply.")
    raise ValueError(f"Unknown defense recipe: {recipe_id}")


def run_recipe_check(recipe_id: str, file_path: Path) -> CheckOutcome:
    """Run the named defense recipe check on `file_path`."""
    if recipe_id not in RECIPES:
        raise ValueError(f"Unknown defense recipe: {recipe_id}")
    text = file_path.read_text(encoding="utf-8")
    return check_recipe_text(recipe_id, text)


def run_recipe_apply(recipe_id: str, file_path: Path) -> tuple[CheckOutcome, CheckOutcome, bool]:
    """Inspect, optionally apply the deterministic repair, and re-verify `file_path`."""
    if recipe_id not in RECIPES:
        raise ValueError(f"Unknown defense recipe: {recipe_id}")
    original = file_path.read_text(encoding="utf-8")
    before = check_recipe_text(recipe_id, original)
    updated, changed, _detail = apply_recipe_text(recipe_id, original)
    if changed:
        file_path.write_text(updated, encoding="utf-8")
    after = check_recipe_text(recipe_id, updated)
    return before, after, changed
