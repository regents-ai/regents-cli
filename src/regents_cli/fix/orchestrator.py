"""Six-stage state machine for `regents fix` (`Patchbay -> Defend -> Techtree`).

Stages:
1. DISCOVER: Optional anonymous Patchbay diagnostics + strict offline scan across all 6 recipes.
2. PLAN: Safe target resolution, clean-worktree guard, and in-memory unified diff preview.
3. GATE_1_LOCAL_APPLY: Explicit human approval gate before mutating or committing the repo.
4. COMMIT_AND_RECORD: Deterministic patch, scoped git commit (with rollback on error), and
   scrubbed `regents.repair-record.v1` emission with `posture.enforced=False`.
5. CLEAN_ROOM_REPRODUCE: `git archive` extraction of pinned base/repaired commits into fresh
   temp dirs, clean-room check + reapply match, and 15-class leakage + digest verification.
6. GATE_2_OPTIONAL_SHARE: Local `<out>/repair-record.json` export and opt-in SIWA-signed share.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal

import httpx

from regents_cli import mcp_client, siwa
from regents_cli.defend.cli import (
    _cli_version,
    _detect_repo_slug,
    _extract_pinned_commit,
    _git_output,
    _resolve_target_file,
    _utc_now,
    _worktree_dirty,
)
from regents_cli.defend.recipes import (
    RECIPES,
    apply_recipe_text,
    check_recipe_text,
    run_recipe_apply,
    run_recipe_check,
)
from regents_cli.defend.record import (
    LEAKAGE_RULE_COUNT,
    PostureState,
    RecordedCheck,
    RepairRecord,
    ReproductionReceipt,
    build_repair_record,
    scan_for_leakage,
)
from regents_cli.errors import EXIT_AUTH, EXIT_FAILED, CommandError, UsageError
from regents_cli.http import (
    Request,
    client_header,
    exit_code_for,
    origin,
    respond,
    same_origin,
    send,
)
from regents_cli.next_steps import sign_in
from regents_cli.site import MCP_SCOPES, SITE

FIX_SCHEMA_VERSION: Final[Literal["regents.fix-run.v1"]] = "regents.fix-run.v1"
DEFAULT_CLOAK_INCOGNITO_URL: Final[str] = "http://127.0.0.1:8742"
LOCKFILE_CANDIDATES: Final[tuple[str, ...]] = (
    "Cargo.toml",
    "Cargo.lock",
    "package-lock.json",
    "mix.lock",
    "uv.lock",
)
SKIP_DIRS: Final[frozenset[str]] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "node_modules",
        "target",
        "_build",
        "deps",
        "dist",
        "build",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
    }
)
MAX_SCAN_DEPTH: Final[int] = 5
MAX_SCAN_FILES: Final[int] = 500
MAX_SCAN_FILE_BYTES: Final[int] = 512 * 1024
MAX_LOCKFILE_BYTES: Final[int] = 2 * 1024 * 1024

RECIPE_PRIORITY: Final[tuple[str, ...]] = (
    "dockerfile-openssl35-pqc-runtime",
    "container-nonroot-runtime",
    "rustls-pq-kex-preference",
    "tls-minimum-v13-config",
    "cbom-p0-broken-primitives",
    "fail-closed-persistence-and-shield",
)

type ShareTarget = Literal["none", "patchbay", "techtree", "both"]

_SLUG_CLEAN_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_SOURCE_SUFFIXES: Final[frozenset[str]] = frozenset(
    {".py", ".js", ".ts", ".mjs", ".cjs", ".ex", ".exs", ".go", ".java", ".rs", ".swift", ".rb"}
)
_TLS_CONFIG_NAMES: Final[frozenset[str]] = frozenset({"nginx.conf", "haproxy.cfg", "Caddyfile"})
_TLS_CONFIG_SUFFIXES: Final[frozenset[str]] = frozenset({".conf", ".cfg"})


@dataclass(frozen=True, slots=True)
class CloakIncognitoState:
    """Observed Cloak Incognito routing status for the invoking agent environment."""

    detected: bool
    url: str
    verified_live: bool
    matched_env: str | None = None


@dataclass(frozen=True, slots=True)
class LocalFinding:
    """One local offline finding from scanning repository files against `RECIPES`."""

    recipe_id: str
    target_file: str
    findings: int
    summary: str
    supports_apply: bool
    auto_applicable: bool


@dataclass(frozen=True, slots=True)
class DiscoveryResult:
    """Aggregated Stage 1 discovery output."""

    patchbay_used: bool
    recommended_recipes: list[str]
    patchbay_findings: list[dict[str, Any]]
    local_findings: list[LocalFinding]
    warnings: list[str]
    lockfile_used: str | None = None


@dataclass(frozen=True, slots=True)
class FixPlan:
    """Stage 2 in-memory deterministic repair plan."""

    recipe_id: str
    target_file: str
    file_path: Path
    before_findings: int
    before_summary: str
    unified_diff: str
    commit_message: str


@dataclass(frozen=True, slots=True)
class CommitResult:
    """Stage 4 commit and initial scrubbed repair record."""

    base_commit: str
    repaired_commit: str
    record: RepairRecord


@dataclass(frozen=True, slots=True)
class ReproductionOutcome:
    """Stage 5 clean-room `git archive` reproduction and 15-class leakage check."""

    record: RepairRecord | None
    leakage_hits: list[str]
    integrity_issues: list[str]
    ok: bool
    failure_code: str | None = None
    failure_message: str | None = None


@dataclass(frozen=True, slots=True)
class ShareResult:
    """Stage 6 optional SIWA-signed sharing result."""

    approved: bool
    target: ShareTarget
    siwa_auth_used: bool
    receipts: list[dict[str, Any]] = field(default_factory=list)


def validate_git_repo(target_dir: Path) -> str:
    """Verify `target_dir` is a git repository with a valid `.git` entry and `HEAD` commit."""
    if not (target_dir / ".git").exists():
        raise UsageError(f"Target {str(target_dir)!r} is not a git repository root (missing .git).")
    inside = _git_output(target_dir, "rev-parse", "--is-inside-work-tree")
    if inside != "true":
        raise UsageError(f"Target {str(target_dir)!r} is not a valid git working tree.")
    head = _git_output(target_dir, "rev-parse", "HEAD")
    if not head:
        raise UsageError(
            f"Target git repository {str(target_dir)!r} has no commits yet; "
            "commit a baseline first."
        )
    return head.lower()


def resolve_repo_slug(target_dir: Path, explicit_slug: str | None = None) -> str:
    """Infer `owner/repo` from git origin, or construct a scrubbed local slug."""
    if explicit_slug:
        return explicit_slug
    detected = _detect_repo_slug(target_dir)
    if detected and not scan_for_leakage({"slug": detected}):
        return detected
    raw_name = target_dir.resolve().name
    cleaned = _SLUG_CLEAN_RE.sub("-", raw_name).strip(".-")
    candidate = f"local/{cleaned or 'repository'}"
    if scan_for_leakage({"slug": candidate}):
        return "local/repository"
    return candidate


def probe_cloak_incognito_models(cloak_incognito_url: str, timeout_ms: int) -> bool:
    """Verify local Cloak Incognito responds HTTP 200 on `GET /v1/models` without system proxies."""
    try:
        with httpx.Client(
            trust_env=False,
            timeout=timeout_ms / 1000,
            follow_redirects=False,
        ) as client:
            response = client.get(f"{cloak_incognito_url}/v1/models")
    except httpx.HTTPError:
        return False
    return response.status_code == 200


def check_cloak_incognito(
    cloak_incognito_url: str,
    *,
    require_cloak_incognito: bool,
    timeout_ms: int,
) -> CloakIncognitoState:
    """Check agent env vars for Cloak Incognito routing; probe `/v1/models` when required.

    When `require_cloak_incognito` is False, this performs zero network calls so offline mode
    guarantees strict zero-egress execution.
    """
    normalized = origin(cloak_incognito_url, "--cloak-incognito-url")
    matched_env: str | None = None
    for env_name in ("ANTHROPIC_BASE_URL", "OPENAI_BASE_URL"):
        env_val = os.environ.get(env_name, "").strip()
        if env_val and same_origin(env_val, normalized):
            matched_env = env_name
            break

    if not require_cloak_incognito:
        return CloakIncognitoState(
            detected=matched_env is not None,
            url=normalized,
            verified_live=False,
            matched_env=matched_env,
        )

    if matched_env is None:
        raise CommandError(
            "cloak_incognito_not_active",
            "Cloak Incognito guard failed: neither ANTHROPIC_BASE_URL nor OPENAI_BASE_URL targets "
            f"{normalized}. Route your coding agent through Cloak Incognito before running with "
            "--require-cloak-incognito.",
            exit_code=EXIT_FAILED,
            cloak_incognito_url=normalized,
        )

    if not probe_cloak_incognito_models(normalized, timeout_ms):
        raise CommandError(
            "cloak_incognito_not_active",
            f"Cloak Incognito guard failed: GET {normalized}/v1/models did not return HTTP 200.",
            exit_code=EXIT_FAILED,
            cloak_incognito_url=normalized,
            matched_env=matched_env,
        )

    return CloakIncognitoState(
        detected=True,
        url=normalized,
        verified_live=True,
        matched_env=matched_env,
    )


def _extract_recipe_ids(payload: Any) -> list[str]:
    """Extract valid `RECIPES` IDs from a Patchbay diagnostic response."""
    found: list[str] = []

    def _add(value: Any) -> None:
        if isinstance(value, str) and value in RECIPES and value not in found:
            found.append(value)

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            for key in ("defend_recipe_id", "recipe_id"):
                _add(node.get(key))
            for key in ("defend_recipe_ids", "recipe_ids"):
                raw_list = node.get(key)
                if isinstance(raw_list, list):
                    for item in raw_list:
                        _add(item)
            for nested_key in (
                "data",
                "findings",
                "recommendations",
                "known_fixes",
                "results",
                "checks",
            ):
                if nested_key in node:
                    _walk(node[nested_key])
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(payload)
    return found


def _extract_patchbay_findings(payload: Any, *, source: str) -> list[dict[str, Any]]:
    """Normalize high-level finding summaries returned by Patchbay."""
    root = (
        payload.get("data")
        if isinstance(payload, dict) and isinstance(payload.get("data"), dict)
        else payload
    )
    if not isinstance(root, dict):
        return []
    raw_findings = root.get("findings")
    if isinstance(raw_findings, list):
        out: list[dict[str, Any]] = []
        for entry in raw_findings:
            if isinstance(entry, dict):
                out.append({"source": source, **entry})
        return out
    return [{"source": source, "summary": root.get("summary") or "diagnostic_received"}]


def _resolve_lockfile(target_dir: Path, explicit_lockfile: str | None) -> tuple[str, str] | None:
    """Resolve an explicit or auto-detected dependency lockfile inside `target_dir`."""
    if explicit_lockfile is not None:
        file_path, rel_path = _resolve_target_file(target_dir, explicit_lockfile, default_file=None)
        raw = file_path.read_bytes()
        if len(raw) > MAX_LOCKFILE_BYTES:
            raise UsageError(f"Lockfile {rel_path!r} exceeds {MAX_LOCKFILE_BYTES} bytes.")
        return rel_path, raw.decode("utf-8", errors="replace")

    for name in LOCKFILE_CANDIDATES:
        candidate = target_dir / name
        if candidate.is_symlink() or not candidate.is_file():
            continue
        raw = candidate.read_bytes()
        if len(raw) <= MAX_LOCKFILE_BYTES:
            return name, raw.decode("utf-8", errors="replace")
    return None


def discover_patchbay(
    site_origin: str,
    *,
    domain: str | None,
    lockfile_rel: str | None,
    lockfile_text: str | None,
    timeout_ms: int,
) -> tuple[bool, list[str], list[dict[str, Any]], list[str]]:
    """Query public anonymous Patchbay endpoints; fall back gracefully on any transport error."""
    used = False
    recommended: list[str] = []
    findings: list[dict[str, Any]] = []
    warnings: list[str] = []

    calls: list[tuple[str, dict[str, Any]]] = []
    if domain:
        calls.append(("/api/v1/patchbay/security/probe-crypto", {"domain": domain}))
    if lockfile_rel is not None and lockfile_text is not None:
        manifest_body = {"filename": lockfile_rel, "content": lockfile_text}
        calls.append(("/api/v1/patchbay/security/check-crypto", manifest_body))
        calls.append(("/api/v1/patchbay/security/check-stack", manifest_body))

    for endpoint, body in calls:
        try:
            response = send(site_origin, Request("POST", endpoint, body=body), timeout_ms)
        except CommandError as error:
            warnings.append(f"patchbay_discovery_skipped: {endpoint} unavailable ({error.code})")
            continue
        used = True
        for recipe_id in _extract_recipe_ids(response):
            if recipe_id not in recommended:
                recommended.append(recipe_id)
        findings.extend(_extract_patchbay_findings(response, source=endpoint))

    return used, recommended, findings, warnings


def _is_dockerfile_name(name: str) -> bool:
    return name == "Dockerfile" or name.startswith("Dockerfile.") or name.endswith(".Dockerfile")


def _recipes_for_file(rel_path: Path) -> tuple[str, ...]:
    """Return candidate recipes applicable to `rel_path`."""
    name = rel_path.name
    suffix = rel_path.suffix.lower()
    matched: list[str] = []

    if _is_dockerfile_name(name):
        matched.extend(("dockerfile-openssl35-pqc-runtime", "container-nonroot-runtime"))
    if name == "Cargo.toml":
        matched.append("rustls-pq-kex-preference")
    if (
        name in _TLS_CONFIG_NAMES
        or suffix in _TLS_CONFIG_SUFFIXES
        or (suffix == ".exs" and "config" in rel_path.parts)
    ):
        matched.append("tls-minimum-v13-config")
    if suffix in _SOURCE_SUFFIXES:
        matched.append("cbom-p0-broken-primitives")
    if suffix in {".swift", ".rs"}:
        matched.append("fail-closed-persistence-and-shield")
    return tuple(matched)


def _iter_repo_files(target_dir: Path) -> list[tuple[Path, Path]]:
    """Safely walk `target_dir` skipping symlinks, hidden files, `.env*`, and build dirs."""
    root = target_dir.resolve()
    collected: list[tuple[Path, Path]] = []

    def _walk(current: Path, depth: int) -> None:
        if depth > MAX_SCAN_DEPTH or len(collected) >= MAX_SCAN_FILES:
            return
        try:
            entries = sorted(current.iterdir(), key=lambda p: p.name)
        except OSError:
            return
        for entry in entries:
            if len(collected) >= MAX_SCAN_FILES:
                return
            name = entry.name
            if entry.is_symlink():
                continue
            if name.startswith(".") or name in SKIP_DIRS:
                continue
            if entry.is_dir():
                _walk(entry, depth + 1)
                continue
            if not entry.is_file():
                continue
            try:
                if entry.stat().st_size > MAX_SCAN_FILE_BYTES:
                    continue
            except OSError:
                continue
            resolved = entry.resolve()
            if not resolved.is_relative_to(root):
                continue
            collected.append((resolved, resolved.relative_to(root)))

    _walk(target_dir, 0)
    return collected


def _check_auto_applicable(recipe_id: str, text: str) -> bool:
    """Return True only if deterministic `apply_recipe_text` succeeds cleanly in memory."""
    spec = RECIPES[recipe_id]
    if not spec.supports_apply:
        return False
    try:
        updated, changed, _detail = apply_recipe_text(recipe_id, text)
    except ValueError:
        return False
    if not changed:
        return False
    after = check_recipe_text(recipe_id, updated)
    return after.status == "pass" and after.findings == 0


def scan_local_repo(
    target_dir: Path,
    *,
    explicit_recipe: str | None = None,
    explicit_file: str | None = None,
) -> list[LocalFinding]:
    """Run strict zero-egress offline scan across all 6 `RECIPES`."""
    findings: list[LocalFinding] = []

    if explicit_file is not None:
        file_path, clean_rel = _resolve_target_file(target_dir, explicit_file, default_file=None)
        text = file_path.read_text(encoding="utf-8")
        recipe_ids = (explicit_recipe,) if explicit_recipe else RECIPE_PRIORITY
        for rid in recipe_ids:
            outcome = check_recipe_text(rid, text)
            if outcome.status == "fail":
                findings.append(
                    LocalFinding(
                        recipe_id=rid,
                        target_file=clean_rel,
                        findings=outcome.findings,
                        summary=outcome.summary,
                        supports_apply=RECIPES[rid].supports_apply,
                        auto_applicable=_check_auto_applicable(rid, text),
                    )
                )
        return findings

    if explicit_recipe is not None:
        spec = RECIPES[explicit_recipe]
        if spec.default_file is not None:
            default_candidate = target_dir / spec.default_file
            if default_candidate.exists() or default_candidate.is_symlink():
                file_path, clean_rel = _resolve_target_file(
                    target_dir, None, default_file=spec.default_file
                )
                text = file_path.read_text(encoding="utf-8")
                outcome = check_recipe_text(explicit_recipe, text)
                if outcome.status == "fail":
                    findings.append(
                        LocalFinding(
                            recipe_id=explicit_recipe,
                            target_file=clean_rel,
                            findings=outcome.findings,
                            summary=outcome.summary,
                            supports_apply=spec.supports_apply,
                            auto_applicable=_check_auto_applicable(explicit_recipe, text),
                        )
                    )
                return findings

    for abs_path, rel_path in _iter_repo_files(target_dir):
        candidates = _recipes_for_file(rel_path)
        if explicit_recipe is not None:
            candidates = tuple(rid for rid in candidates if rid == explicit_recipe)
        if not candidates:
            continue
        try:
            text = abs_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for rid in candidates:
            outcome = check_recipe_text(rid, text)
            if outcome.status == "fail":
                findings.append(
                    LocalFinding(
                        recipe_id=rid,
                        target_file=rel_path.as_posix(),
                        findings=outcome.findings,
                        summary=outcome.summary,
                        supports_apply=RECIPES[rid].supports_apply,
                        auto_applicable=_check_auto_applicable(rid, text),
                    )
                )
    return findings


def stage_discover(
    target_dir: Path,
    *,
    site_origin: str,
    domain: str | None,
    lockfile: str | None,
    explicit_recipe: str | None,
    explicit_file: str | None,
    offline_only: bool,
    timeout_ms: int,
) -> DiscoveryResult:
    """Stage 1 `DISCOVER`: optional Patchbay guidance + local offline scan across all 6 recipes."""
    patchbay_used = False
    recommended: list[str] = []
    patchbay_findings: list[dict[str, Any]] = []
    warnings: list[str] = []
    lockfile_used: str | None = None

    if not offline_only:
        resolved_lock = _resolve_lockfile(target_dir, lockfile)
        lockfile_rel = resolved_lock[0] if resolved_lock else None
        lockfile_text = resolved_lock[1] if resolved_lock else None
        lockfile_used = lockfile_rel
        if domain or resolved_lock is not None:
            patchbay_used, recommended, patchbay_findings, warnings = discover_patchbay(
                site_origin,
                domain=domain,
                lockfile_rel=lockfile_rel,
                lockfile_text=lockfile_text,
                timeout_ms=timeout_ms,
            )

    local_findings = scan_local_repo(
        target_dir,
        explicit_recipe=explicit_recipe,
        explicit_file=explicit_file,
    )
    return DiscoveryResult(
        patchbay_used=patchbay_used,
        recommended_recipes=recommended,
        patchbay_findings=patchbay_findings,
        local_findings=local_findings,
        warnings=warnings,
        lockfile_used=lockfile_used,
    )


def _pick_best_finding(
    findings: list[LocalFinding], recommended_recipes: list[str]
) -> LocalFinding | None:
    if not findings:
        return None
    rec_rank = {rid: idx for idx, rid in enumerate(recommended_recipes)}
    prio_rank = {rid: idx for idx, rid in enumerate(RECIPE_PRIORITY)}
    return min(
        findings,
        key=lambda item: (
            0 if item.auto_applicable else 1,
            rec_rank.get(item.recipe_id, len(rec_rank) + 1),
            prio_rank.get(item.recipe_id, len(prio_rank) + 1),
            len(Path(item.target_file).parts),
            item.target_file,
        ),
    )


def stage_plan(
    target_dir: Path,
    discovery: DiscoveryResult,
    *,
    explicit_recipe: str | None,
    explicit_file: str | None,
    commit_message: str | None,
) -> FixPlan | None:
    """Stage 2 `PLAN`: resolve target file safely, enforce clean worktree, build unified diff."""
    recipe_id: str
    file_path: Path
    clean_rel: str

    if explicit_recipe is not None and explicit_file is not None:
        spec = RECIPES[explicit_recipe]
        file_path, clean_rel = _resolve_target_file(
            target_dir, explicit_file, default_file=spec.default_file
        )
        recipe_id = explicit_recipe
    elif explicit_recipe is not None:
        spec = RECIPES[explicit_recipe]
        chosen = _pick_best_finding(
            [f for f in discovery.local_findings if f.recipe_id == explicit_recipe],
            discovery.recommended_recipes,
        )
        if chosen is not None:
            file_path, clean_rel = _resolve_target_file(
                target_dir, chosen.target_file, default_file=spec.default_file
            )
            recipe_id = explicit_recipe
        elif spec.default_file is not None:
            file_path, clean_rel = _resolve_target_file(
                target_dir, None, default_file=spec.default_file
            )
            recipe_id = explicit_recipe
        else:
            return None
    else:
        chosen = _pick_best_finding(discovery.local_findings, discovery.recommended_recipes)
        if chosen is None:
            return None
        recipe_id = chosen.recipe_id
        file_path, clean_rel = _resolve_target_file(
            target_dir, chosen.target_file, default_file=None
        )

    if _worktree_dirty(target_dir, clean_rel):
        raise CommandError(
            "worktree_dirty",
            f"Target file {clean_rel!r} has uncommitted changes; commit or stash them before "
            "running `regents fix`.",
            exit_code=EXIT_FAILED,
            target_file=clean_rel,
        )

    original_text = file_path.read_text(encoding="utf-8")
    before = check_recipe_text(recipe_id, original_text)
    if before.status == "pass":
        return None

    try:
        updated_text, changed, _detail = apply_recipe_text(recipe_id, original_text)
    except ValueError as error:
        raise CommandError(
            "apply_unsupported",
            str(error),
            exit_code=EXIT_FAILED,
            recipe_id=recipe_id,
            target_file=clean_rel,
        ) from error

    if not changed:
        return None

    diff_lines = list(
        difflib.unified_diff(
            original_text.splitlines(keepends=True),
            updated_text.splitlines(keepends=True),
            fromfile=f"a/{clean_rel}",
            tofile=f"b/{clean_rel}",
        )
    )
    unified_diff = "".join(diff_lines)
    msg = commit_message or f"fix(security): apply {recipe_id} to {clean_rel}"
    return FixPlan(
        recipe_id=recipe_id,
        target_file=clean_rel,
        file_path=file_path,
        before_findings=before.findings,
        before_summary=before.summary,
        unified_diff=unified_diff,
        commit_message=msg,
    )


def _rollback_file(target_dir: Path, rel_file: str) -> None:
    """Restore index and worktree for `rel_file` back to HEAD on commit failure."""
    subprocess.run(
        ["git", "-C", str(target_dir), "reset", "-q", "HEAD", "--", rel_file],
        capture_output=True,
        check=False,
    )
    subprocess.run(
        ["git", "-C", str(target_dir), "checkout", "--", rel_file],
        capture_output=True,
        check=False,
    )


def stage_commit_and_record(
    target_dir: Path,
    plan: FixPlan,
    *,
    repo_slug: str,
) -> CommitResult:
    """Stage 4 `COMMIT_AND_RECORD`: apply patch, commit (with rollback on failure), build record."""
    base_sha = validate_git_repo(target_dir)
    spec = RECIPES[plan.recipe_id]

    try:
        before, after, _changed = run_recipe_apply(plan.recipe_id, plan.file_path)
    except ValueError as error:
        raise CommandError("apply_unsupported", str(error), exit_code=EXIT_FAILED) from error

    add_proc = subprocess.run(
        ["git", "-C", str(target_dir), "add", "--", plan.target_file],
        capture_output=True,
        text=True,
        check=False,
    )
    if add_proc.returncode != 0:
        _rollback_file(target_dir, plan.target_file)
        detail = add_proc.stderr.strip() or add_proc.stdout.strip() or "git add failed"
        raise CommandError(
            "git_commit_failed",
            f"Could not stage {plan.target_file!r}; rolled back to {base_sha[:12]}: {detail}",
            exit_code=EXIT_FAILED,
        )

    commit_proc = subprocess.run(
        ["git", "-C", str(target_dir), "commit", "-m", plan.commit_message, "--", plan.target_file],
        capture_output=True,
        text=True,
        check=False,
    )
    if commit_proc.returncode != 0:
        _rollback_file(target_dir, plan.target_file)
        detail = commit_proc.stderr.strip() or commit_proc.stdout.strip() or "git commit failed"
        raise CommandError(
            "git_commit_failed",
            f"git commit failed; rolled back {plan.target_file!r} to {base_sha[:12]}: {detail}",
            exit_code=EXIT_FAILED,
        )

    head_sha = (_git_output(target_dir, "rev-parse", "HEAD") or "").lower()
    if not head_sha or head_sha == base_sha:
        raise CommandError(
            "git_commit_failed",
            f"HEAD did not advance after committing {plan.target_file!r}.",
            exit_code=EXIT_FAILED,
        )

    try:
        recorded = RecordedCheck(
            recipe_id=spec.recipe_id,
            target_repo=repo_slug,
            target_file=plan.target_file,
            base_commit=base_sha,
            repaired_commit=head_sha,
            check_kind=spec.check_kind,
            before_status=before.status,
            after_status=after.status,
            before_findings=before.findings,
            after_findings=after.findings,
            summary=after.summary,
            observed_at=_utc_now(),
            cli_version=_cli_version(),
            recipe_version="1",
        )
        posture = PostureState(
            implemented=after.status == "pass",
            released=False,
            active=False,
            enforced=False,
            note=spec.default_posture_note,
        )
        record = build_repair_record(recorded_check=recorded, posture=posture)
    except ValueError as error:
        raise CommandError("record_validation_failed", str(error), exit_code=EXIT_FAILED) from error

    return CommitResult(base_commit=base_sha, repaired_commit=head_sha, record=record)


def stage_clean_room_reproduce(
    target_dir: Path,
    commit_result: CommitResult,
    *,
    reproduced_by: str = "regents-fix-clean-room",
) -> ReproductionOutcome:
    """Stage 5 `CLEAN_ROOM_REPRODUCE`: extract pinned commits via `git archive` and verify."""
    record = commit_result.record
    chk = record.recorded_check

    with (
        tempfile.TemporaryDirectory(prefix="regents-fix-base-") as tmp_base,
        tempfile.TemporaryDirectory(prefix="regents-fix-repaired-") as tmp_repaired,
    ):
        base_dir = Path(tmp_base)
        repaired_dir = Path(tmp_repaired)
        _extract_pinned_commit(target_dir, commit_result.base_commit, base_dir)
        _extract_pinned_commit(target_dir, commit_result.repaired_commit, repaired_dir)

        base_file = base_dir / chk.target_file
        repaired_file = repaired_dir / chk.target_file
        if not base_file.is_file() or not repaired_file.is_file():
            return ReproductionOutcome(
                record=record,
                leakage_hits=[],
                integrity_issues=["target_missing_in_commit"],
                ok=False,
                failure_code="reproduction_failed",
                failure_message=(
                    f"{chk.target_file} was not present in both pinned commits "
                    f"{commit_result.base_commit[:12]} and {commit_result.repaired_commit[:12]}."
                ),
            )

        base_outcome = run_recipe_check(chk.recipe_id, base_file)
        repaired_outcome = run_recipe_check(chk.recipe_id, repaired_file)

        spec = RECIPES.get(chk.recipe_id)
        if spec is not None and spec.supports_apply:
            try:
                reapply_text, _changed, _detail = apply_recipe_text(
                    chk.recipe_id,
                    base_file.read_text(encoding="utf-8"),
                )
                reapply_matches = reapply_text == repaired_file.read_text(encoding="utf-8")
            except ValueError:
                reapply_matches = False
        else:
            reapply_matches = False

    matches_recorded = (
        base_outcome.status == chk.before_status
        and repaired_outcome.status == chk.after_status
        and base_outcome.findings == chk.before_findings
        and repaired_outcome.findings == chk.after_findings
    )
    repair_effective = repaired_outcome.status == "pass" and repaired_outcome.findings == 0

    receipt = ReproductionReceipt(
        reproduced_by=reproduced_by,
        clean_environment=True,
        pinned_base_commit=commit_result.base_commit,
        pinned_repaired_commit=commit_result.repaired_commit,
        base_check_status=base_outcome.status,
        repaired_check_status=repaired_outcome.status,
        reapply_matches_repaired=reapply_matches,
        matches_recorded_check=matches_recorded,
        observed_at=_utc_now(),
        base_findings=base_outcome.findings,
        repaired_findings=repaired_outcome.findings,
        recorded_check_reproduced=matches_recorded,
        repair_effective=repair_effective,
        exact_patch_reproduced=reapply_matches,
    )

    try:
        updated = build_repair_record(
            recorded_check=record.recorded_check,
            posture=record.posture,
            reproduction=receipt,
        )
    except ValueError as error:
        return ReproductionOutcome(
            record=None,
            leakage_hits=[str(error)],
            integrity_issues=[str(error)],
            ok=False,
            failure_code="leakage_detected",
            failure_message=f"Repair record failed leakage or integrity audit: {error}",
        )

    raw_dict = updated.model_dump(mode="json")
    leakage_hits = scan_for_leakage(raw_dict)
    integrity_issues = updated.verify_integrity()

    if leakage_hits:
        return ReproductionOutcome(
            record=updated,
            leakage_hits=leakage_hits,
            integrity_issues=integrity_issues,
            ok=False,
            failure_code="leakage_detected",
            failure_message=(
                "Blocked sharing because specified leakage rules matched: "
                + "; ".join(leakage_hits)
            ),
        )

    if integrity_issues:
        return ReproductionOutcome(
            record=updated,
            leakage_hits=[],
            integrity_issues=integrity_issues,
            ok=False,
            failure_code="reproduction_failed",
            failure_message="Repair record integrity verification failed: "
            + "; ".join(integrity_issues),
        )

    if not (matches_recorded and receipt.is_repair_effective and receipt.reapply_matches_repaired):
        return ReproductionOutcome(
            record=updated,
            leakage_hits=[],
            integrity_issues=[],
            ok=False,
            failure_code="reproduction_failed",
            failure_message=(
                "Clean-room git archive reproduction failed "
                f"(matches_recorded={matches_recorded}, "
                f"is_repair_effective={receipt.is_repair_effective}, "
                f"reapply_matches_repaired={receipt.reapply_matches_repaired})."
            ),
        )

    return ReproductionOutcome(
        record=updated,
        leakage_hits=[],
        integrity_issues=[],
        ok=True,
    )


def write_repair_record(out_dir: Path, record: RepairRecord) -> Path:
    """Write allowlisted `regents.repair-record.v1` JSON to `<out>/repair-record.json`."""
    out_dir.mkdir(parents=True, exist_ok=True)
    record_file = out_dir / "repair-record.json"
    record_file.write_text(
        json.dumps(record.model_dump(mode="json"), indent=2) + "\n",
        encoding="utf-8",
    )
    return record_file


def _send_siwa_mcp_tool(
    site_origin: str,
    *,
    scope_name: Literal["patchbay", "techtree"],
    tool_name: str,
    arguments: dict[str, Any],
    receipt: siwa.Receipt,
    timeout_ms: int,
) -> dict[str, Any]:
    """Send one SIWA-signed JSON-RPC 2.0 MCP `tools/call` carrying only scrubbed receipt data."""
    scope = MCP_SCOPES[scope_name]
    rpc_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": tool_name,
            "arguments": mcp_client.format_arguments(arguments, raw_args=False),
        },
    }
    body = json.dumps(rpc_payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    base_req = Request("POST", scope.path, raw_content=body)
    signed_headers = siwa.sign(base_req, receipt, site_origin)
    headers: dict[str, str] = {
        "accept": "application/json, text/event-stream",
        "content-type": "application/json",
        "mcp-protocol-version": mcp_client.PROTOCOL_VERSION,
        "mcp-method": "tools/call",
        "mcp-name": tool_name,
        **client_header(),
        **signed_headers,
    }
    response = respond(
        site_origin,
        Request("POST", scope.path, raw_content=body, headers=headers),
        timeout_ms,
    )
    if response.is_redirect:
        raise CommandError(
            "redirected",
            f"{site_origin}{scope.path} answered with a redirect ({response.status_code}); "
            "it was not followed.",
            exit_code=exit_code_for(response.status_code),
            status=response.status_code,
        )
    if response.status_code in (401, 403):
        raise CommandError(
            "auth_required",
            f"{site_origin}{scope.path} rejected the SIWA-signed receipt ({response.status_code}).",
            exit_code=EXIT_AUTH,
            status=response.status_code,
            next_steps=[sign_in(SITE)],
        )
    if not response.is_success:
        detail = mcp_client._http_error_detail(response)
        raise CommandError(
            detail["code"],
            detail["message"],
            exit_code=exit_code_for(response.status_code),
            status=response.status_code,
        )
    envelope = mcp_client._parse_mcp_body(response)
    if "error" in envelope and isinstance(envelope["error"], dict):
        err = envelope["error"]
        raise CommandError(
            "mcp_error",
            str(err.get("message") or "The MCP server returned an error."),
            mcp_code=err.get("code"),
        )
    result = envelope.get("result")
    if not isinstance(result, dict):
        raise CommandError("invalid_response", "The MCP response is missing a result object.")
    unwrapped = mcp_client.unwrap_tool_result(result)
    return unwrapped if isinstance(unwrapped, dict) else {"result": unwrapped}


def stage_share_record(
    record: RepairRecord,
    *,
    target: Literal["patchbay", "techtree", "both"],
    site_origin: str,
    timeout_ms: int,
    local_commit: str,
    written_to: Path | None,
) -> ShareResult:
    """Stage 6 SIWA-signed share of ONLY the scrubbed `regents.repair-record.v1` JSON."""
    raw_record = record.model_dump(mode="json")
    leakage = scan_for_leakage(raw_record)
    if leakage:
        raise CommandError(
            "leakage_detected",
            "Refused to share repair record because leakage rules matched: " + "; ".join(leakage),
            exit_code=EXIT_FAILED,
        )
    integrity = record.verify_integrity()
    if integrity:
        raise CommandError(
            "integrity_check_failed",
            "Refused to share repair record with invalid digest: " + "; ".join(integrity),
            exit_code=EXIT_FAILED,
        )

    intact_note = f" Your local fix remains intact at commit {local_commit[:12]}"
    if written_to is not None:
        intact_note += f" ({written_to})."
    else:
        intact_note += "."

    try:
        receipt = siwa.current(SITE, timeout_ms)
        siwa.signs_for(SITE, site_origin, timeout_ms)
    except CommandError as error:
        if error.exit_code == EXIT_AUTH:
            raise CommandError(
                error.code,
                f"{error.message}{intact_note}",
                exit_code=EXIT_AUTH,
                next_steps=error.next_steps or [sign_in(SITE)],
                local_commit=local_commit,
                **({"written_to": str(written_to)} if written_to is not None else {}),
            ) from None
        raise

    destinations: list[tuple[Literal["patchbay", "techtree"], str]] = []
    if target in ("patchbay", "both"):
        destinations.append(("patchbay", "patchbay_report_known_fix"))
    if target in ("techtree", "both"):
        destinations.append(("techtree", "techtree_submit_verification"))

    shared_receipts: list[dict[str, Any]] = []
    for scope_name, tool_name in destinations:
        try:
            response = _send_siwa_mcp_tool(
                site_origin,
                scope_name=scope_name,
                tool_name=tool_name,
                arguments={"repair_record": raw_record},
                receipt=receipt,
                timeout_ms=timeout_ms,
            )
        except CommandError as error:
            if error.exit_code == EXIT_AUTH:
                raise CommandError(
                    error.code,
                    f"{error.message}{intact_note}",
                    exit_code=EXIT_AUTH,
                    next_steps=error.next_steps or [sign_in(SITE)],
                    local_commit=local_commit,
                    **({"written_to": str(written_to)} if written_to is not None else {}),
                ) from None
            raise
        shared_receipts.append(
            {
                "destination": scope_name,
                "tool": tool_name,
                "response": response,
            }
        )

    return ShareResult(
        approved=True,
        target=target,
        siwa_auth_used=True,
        receipts=shared_receipts,
    )


def format_repair_record_for_envelope(record: RepairRecord) -> dict[str, Any]:
    """Serialize `record` for the `regents.fix-run.v1` JSON envelope with `is_repair_effective`."""
    payload: dict[str, Any] = record.model_dump(mode="json")
    if record.reproduction is not None and isinstance(payload.get("reproduction"), dict):
        payload["reproduction"] = {
            **payload["reproduction"],
            "is_repair_effective": record.reproduction.is_repair_effective,
        }
    return payload


def build_suite_reveal(
    *,
    recipe_id: str,
    patchbay_used: bool,
    share_target: ShareTarget,
    leakage_hits: int,
) -> dict[str, str]:
    """Concise 3-line post-task reveal naming Patchbay, Defend, and Techtree after value lands."""
    patchbay_line = (
        f"Diagnosed via Patchbay (mapped live guidance to recipe {recipe_id})"
        if patchbay_used
        else f"Diagnosed offline locally (matched recipe {recipe_id}; Patchbay skipped)"
    )
    defend_line = (
        "Repaired & reproduced offline via Regents Defend (0 network bytes, git archive clean room)"
    )
    if share_target == "none":
        techtree_line = (
            "Receipt ready for Techtree / Patchbay (scrubbed regents.repair-record.v1, "
            f"{leakage_hits}/{LEAKAGE_RULE_COUNT} leakage hits; "
            "live enforcement still requires deploy)"
        )
    else:
        techtree_line = (
            f"Shared scrubbed receipt via SIWA to {share_target} "
            f"({leakage_hits}/{LEAKAGE_RULE_COUNT} leakage hits; "
            "live enforcement still requires deploy)"
        )
    return {
        "patchbay": patchbay_line,
        "defend": defend_line,
        "techtree": techtree_line,
    }
