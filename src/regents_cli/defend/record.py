"""Allowlisted public Repair Record schema (`regents.repair-record.v1`), deterministic digest,
and specified-class leakage audit.

Design discipline:
- Strict allowlisted fields (`extra="forbid"`): excludes raw prompts, logs, configs, and raw diffs.
- Constrained short text fields validated against specified leakage classes (tokens, private keys,
  private/loopback IPs, internal hostnames, local filesystem paths, emails, env secret assignments).
  This tests specified leakage classes on top of an allowlisted schema; it does not claim to prove
  the absence of arbitrary unknown secrets in free text.
- Explicitly distinguishes three mechanisms:
  1. `record_digest` (deterministic RFC 8785 JCS SHA-256): identifies this exact record and makes
     tampering detectable when compared against a trusted digest; does not prove finding truth.
  2. `recorded_check`: documents what was checked and observed before/after under a named recipe.
  3. `reproduction`: records an independent clean-environment re-run from pinned commits.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Final, Literal

import rfc8785
from pydantic import BaseModel, ConfigDict, Field, field_validator

SCHEMA_VERSION: Literal["regents.repair-record.v1"] = "regents.repair-record.v1"

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,62}$")
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_REL_PATH_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")

#: Specified leakage classes checked across every string value in a public Repair Record.
LEAKAGE_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("openai_or_anthropic_key", re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}\b")),
    (
        "github_token",
        re.compile(
            r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b"
        ),
    ),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("stripe_key", re.compile(r"\b[sr]k_(?:live|test)_[A-Za-z0-9]{16,}\b")),
    ("cloak_pass", re.compile(r"\bcloak-[0-9a-f]{32,}\b", re.IGNORECASE)),
    ("fly_token", re.compile(r"\bfm1[ra]_[A-Za-z0-9+/=_-]{16,}\b")),
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("jwt_token", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")),
    (
        "auth_header",
        re.compile(r"\b(?:Authorization\s*:|Bearer\s+[A-Za-z0-9._~+/=-]{8,})", re.IGNORECASE),
    ),
    (
        "private_or_loopback_ip",
        re.compile(
            r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
            r"|127\.\d{1,3}\.\d{1,3}\.\d{1,3}"
            r"|169\.254\.\d{1,3}\.\d{1,3}"
            r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
            r"|192\.168\.\d{1,3}\.\d{1,3}"
            r"|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3})\b"
            r"|\bfdaa:[0-9a-f:]+\b",
            re.IGNORECASE,
        ),
    ),
    (
        "internal_hostname",
        re.compile(
            r"\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:internal|local|lan|flycast|fly\.dev)\b|\blocalhost\b",
            re.IGNORECASE,
        ),
    ),
    (
        "local_filesystem_path",
        re.compile(r"(?:^|[\s'\"(])(?:/Users/|/home/|/private/|/var/|/etc/|[A-Za-z]:\\Users\\)"),
    ),
    ("email_address", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    (
        "env_secret_assignment",
        re.compile(
            r"\b[A-Z0-9_]*(?:SECRET|TOKEN|PASSWORD|API_KEY|PRIVATE_KEY|DATABASE_URL)\s*=",
            re.IGNORECASE,
        ),
    ),
)

#: Exact number of specified leakage classes (derived dynamically; never hardcode).
LEAKAGE_RULE_COUNT: Final[int] = len(LEAKAGE_RULES)


def _check_single_line_ascii(value: str, *, field_name: str, max_len: int) -> str:
    if len(value) > max_len:
        raise ValueError(f"{field_name} exceeds {max_len} characters")
    if any(ord(ch) < 0x20 or ord(ch) > 0x7E for ch in value):
        raise ValueError(f"{field_name} must be single-line printable ASCII")
    return value


def scan_for_leakage(value: Any, *, path: str = "$") -> list[str]:
    """Scan all string leaves of `value` for specified leakage classes.

    Returns human-readable finding labels naming only the field path and matched rule
    (never echoing the offending secret value).
    """
    findings: list[str] = []
    if isinstance(value, str):
        for rule_name, pattern in LEAKAGE_RULES:
            if pattern.search(value):
                findings.append(f"{path}: matched specified leakage rule '{rule_name}'")
    elif isinstance(value, dict):
        for key, item in value.items():
            findings.extend(scan_for_leakage(item, path=f"{path}.{key}"))
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            findings.extend(scan_for_leakage(item, path=f"{path}[{idx}]"))
    return findings


def canonical_digest(payload: dict[str, Any]) -> str:
    """Deterministic SHA-256 digest over RFC 8785 JCS canonical JSON."""
    encoded = rfc8785.dumps(payload)
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


class PostureState(BaseModel):
    """Explicit 4-state rollout distinction: implemented != released != active != enforced."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    implemented: bool
    released: bool
    active: bool
    enforced: bool
    note: str = Field(min_length=1, max_length=160)

    @field_validator("note")
    @classmethod
    def _validate_note(cls, value: str) -> str:
        return _check_single_line_ascii(value, field_name="posture.note", max_len=160)


class RecordedCheck(BaseModel):
    """Structured record of one defense recipe check before and after repair."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    recipe_id: str
    target_repo: str
    target_file: str
    base_commit: str
    repaired_commit: str | None = None
    check_kind: str
    before_status: Literal["fail", "pass"]
    after_status: Literal["fail", "pass"]
    before_findings: int = Field(ge=0)
    after_findings: int = Field(ge=0)
    summary: str = Field(min_length=1, max_length=200)
    observed_at: str
    cli_version: str | None = None
    recipe_version: str | None = None

    @field_validator("cli_version", "recipe_version")
    @classmethod
    def _validate_version_tag(cls, value: str | None) -> str | None:
        if value is not None:
            return _check_single_line_ascii(value, field_name="recorded_check.version", max_len=40)
        return None

    @field_validator("recipe_id", "check_kind")
    @classmethod
    def _validate_slug(cls, value: str) -> str:
        if not _SLUG_RE.match(value):
            raise ValueError(f"invalid slug: {value!r}")
        return value

    @field_validator("target_repo")
    @classmethod
    def _validate_repo(cls, value: str) -> str:
        if not _REPO_SLUG_RE.match(value):
            raise ValueError(f"target_repo must match owner/name, got {value!r}")
        return value

    @field_validator("target_file")
    @classmethod
    def _validate_file(cls, value: str) -> str:
        if ".." in value.split("/") or not _REL_PATH_RE.match(value):
            raise ValueError(f"target_file must be a clean repo-relative path, got {value!r}")
        return value

    @field_validator("base_commit", "repaired_commit")
    @classmethod
    def _validate_sha(cls, value: str | None) -> str | None:
        if value is not None and not _SHA_RE.match(value):
            raise ValueError(f"commit must be 7-40 lowercase hex characters, got {value!r}")
        return value

    @field_validator("summary")
    @classmethod
    def _validate_summary(cls, value: str) -> str:
        return _check_single_line_ascii(value, field_name="recorded_check.summary", max_len=200)

    @field_validator("observed_at")
    @classmethod
    def _validate_observed_at(cls, value: str) -> str:
        if not _ISO_UTC_RE.match(value):
            raise ValueError(
                f"observed_at must be ISO-8601 UTC (YYYY-MM-DDTHH:MM:SSZ), got {value!r}"
            )
        return value


class ReproductionReceipt(BaseModel):
    """Independent reproduction observed from pinned commits in a clean environment."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reproduced_by: str
    clean_environment: bool
    pinned_base_commit: str
    pinned_repaired_commit: str
    base_check_status: Literal["fail", "pass"]
    repaired_check_status: Literal["fail", "pass"]
    reapply_matches_repaired: bool
    matches_recorded_check: bool
    observed_at: str
    base_findings: int | None = Field(default=None, ge=0)
    repaired_findings: int | None = Field(default=None, ge=0)
    recorded_check_reproduced: bool | None = None
    repair_effective: bool | None = None
    exact_patch_reproduced: bool | None = None

    @property
    def is_repair_effective(self) -> bool:
        """True only when the reproduced repaired commit actually yields a clean pass."""
        if self.repair_effective is not None:
            return self.repair_effective
        if self.repaired_findings is not None:
            return self.repaired_check_status == "pass" and self.repaired_findings == 0
        return self.repaired_check_status == "pass"

    @field_validator("reproduced_by")
    @classmethod
    def _validate_reproducer(cls, value: str) -> str:
        if not _SLUG_RE.match(value):
            raise ValueError(f"reproduced_by must be a slug, got {value!r}")
        return value

    @field_validator("pinned_base_commit", "pinned_repaired_commit")
    @classmethod
    def _validate_sha(cls, value: str) -> str:
        if not _SHA_RE.match(value):
            raise ValueError(f"pinned commit must be 7-40 lowercase hex characters, got {value!r}")
        return value

    @field_validator("observed_at")
    @classmethod
    def _validate_observed_at(cls, value: str) -> str:
        if not _ISO_UTC_RE.match(value):
            raise ValueError(
                f"observed_at must be ISO-8601 UTC (YYYY-MM-DDTHH:MM:SSZ), got {value!r}"
            )
        return value


class MechanismNotes(BaseModel):
    """Explicit separation of digest identity, recorded check, and independent reproduction."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    record_digest: Literal[
        "RFC 8785 JCS SHA-256 over core record; detects tampering, does not prove finding truth."
    ] = "RFC 8785 JCS SHA-256 over core record; detects tampering, does not prove finding truth."
    recorded_check: Literal[
        "Documents what recipe ran and what before/after result was observed on the target."
    ] = "Documents what recipe ran and what before/after result was observed on the target."
    reproduction: Literal[
        "Records whether an independent run from pinned commits in a clean environment matched."
    ] = "Records whether an independent run from pinned commits in a clean environment matched."


class RepairRecord(BaseModel):
    """Allowlisted, scrubbed public Repair Record (`regents.repair-record.v1`)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["regents.repair-record.v1"] = SCHEMA_VERSION
    mechanisms: MechanismNotes = Field(default_factory=MechanismNotes)
    recorded_check: RecordedCheck
    posture: PostureState
    record_digest: str
    reproduction: ReproductionReceipt | None = None
    reproduction_digest: str | None = None

    @field_validator("record_digest")
    @classmethod
    def _validate_digest(cls, value: str) -> str:
        if not _DIGEST_RE.match(value):
            raise ValueError(f"record_digest must be sha256:<64 hex>, got {value!r}")
        return value

    @field_validator("reproduction_digest")
    @classmethod
    def _validate_repro_digest(cls, value: str | None) -> str | None:
        if value is not None and not _DIGEST_RE.match(value):
            raise ValueError(f"reproduction_digest must be sha256:<64 hex>, got {value!r}")
        return value

    def core_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "mechanisms": self.mechanisms.model_dump(mode="json"),
            "recorded_check": self.recorded_check.model_dump(mode="json"),
            "posture": self.posture.model_dump(mode="json"),
        }

    def verify_integrity(self) -> list[str]:
        """Verify deterministic digests and specified-class leakage audit."""
        issues: list[str] = []
        expected_core = canonical_digest(self.core_payload())
        if self.record_digest != expected_core:
            issues.append(
                f"record_digest mismatch: expected {expected_core}, found {self.record_digest}"
            )
        if self.reproduction is not None:
            expected_repro = canonical_digest(self.reproduction.model_dump(mode="json"))
            if self.reproduction_digest != expected_repro:
                issues.append(
                    f"reproduction_digest mismatch: expected {expected_repro}, "
                    f"found {self.reproduction_digest}"
                )
        elif self.reproduction_digest is not None:
            issues.append("reproduction_digest present without reproduction receipt")
        issues.extend(scan_for_leakage(self.model_dump(mode="json")))
        return issues


def build_repair_record(
    *,
    recorded_check: RecordedCheck,
    posture: PostureState,
    reproduction: ReproductionReceipt | None = None,
) -> RepairRecord:
    """Build a scrubbed, digest-stamped RepairRecord and fail closed on any leakage hit."""
    mechanisms = MechanismNotes()
    core = {
        "schema_version": SCHEMA_VERSION,
        "mechanisms": mechanisms.model_dump(mode="json"),
        "recorded_check": recorded_check.model_dump(mode="json"),
        "posture": posture.model_dump(mode="json"),
    }
    digest = canonical_digest(core)
    repro_digest = (
        canonical_digest(reproduction.model_dump(mode="json")) if reproduction is not None else None
    )
    record = RepairRecord(
        schema_version=SCHEMA_VERSION,
        mechanisms=mechanisms,
        recorded_check=recorded_check,
        posture=posture,
        record_digest=digest,
        reproduction=reproduction,
        reproduction_digest=repro_digest,
    )
    issues = record.verify_integrity()
    if issues:
        raise ValueError("; ".join(issues))
    return record
