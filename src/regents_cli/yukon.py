"""Local Yukon benchmark runner and Keyfleet ActiveGraph bridge (`regents yukon`).

Requires local machine state that hosted MCP cannot perform: inspecting local
`benchmark.json` and `git status` against `editablePaths`, invoking `yukon run`
on local hardware (such as Apple Silicon Macs behind Cloak Incognito), updating the
local `.yukon-basins.jsonl` ledger, installing `regents-yukon/SKILL.md`, and
auto-logging outcomes as native Keyfleet ActiveGraph `dead_end` or `finding`
(+ optional `submit_task`) records.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import click
import httpx
from rich.panel import Panel
from rich.table import Table

from regents_cli import mcp_client, output
from regents_cli.errors import EXIT_FAILED, EXIT_UNREACHABLE, CommandError, UsageError
from regents_cli.next_steps import Step, done, human, run
from regents_cli.site import DEFAULT_TIMEOUT_MS, resolve_origin

DEFAULT_BENCHMARK: Final = "eigenlabs/mlxfast-inkling2-mini"
DEFAULT_PROJECT: Final = "general"
DEFAULT_YUKON_API: Final = "https://api.yukon.org"
YUKON_SKILL_PATH: Final = "/keyfleet/skills/yukon/SKILL.md"
LOCAL_LEDGER_FILE: Final = ".yukon-basins.jsonl"

DEFAULT_MLXFAST_EDITABLE_PATHS: Final[tuple[str, ...]] = (
    "Vendor/mlx-swift-lm/Libraries/MLXLLM/Models/Inkling2",
    "Vendor/mlx-swift-lm/Libraries/MLXLMCommon/ContinuousBatchingV2",
    "Vendor/mlx-swift/Source/Cmlx/mlx/mlx/backend/metal/kernels",
    "mtp-head.manifest.json",
)

HARNESS_SKILL_DIRS: Final[tuple[Path, ...]] = (
    Path("~/.claude/skills"),
    Path("~/.agents/skills"),
    Path("~/.codex/skills"),
    Path("~/.openclaw/skills"),
)

LENSES: Final[tuple[tuple[str, str, str], ...]] = (
    (
        "lens-a",
        "Lens A — Hardware-Counter Profiler",
        "Measure prefill vs decode bottlenecks, Metal shader occupancy, register spills, "
        "and CPU-to-GPU command-buffer bubbles before editing code.",
    ),
    (
        "lens-b",
        "Lens B — Algorithmic / Paper Transfer",
        "Ban micro-tuning; port a structurally new mechanism from EAGLE, Medusa, SGLang, "
        "vLLM, or MLX-Swift onto editablePaths.",
    ),
    (
        "lens-c",
        "Lens C — Hot-Path Systems & Runtime Overhead",
        "Eliminate Swift ARC retain/release churn, actor/queue hops, sync barriers, "
        "buffer copies, and paged KV stride fragmentation.",
    ),
    (
        "lens-d",
        "Lens D — Contrarian Falsifier & Hybrid Colab MTP Head",
        "Invert the frontier assumption and test bounded Colab GPU draft-head / "
        "mtp-head.manifest.json experiments verified locally on Apple Silicon.",
    ),
)


@dataclass(frozen=True)
class BenchmarkManifest:
    """Normalized benchmark boundaries loaded from local `benchmark.json`."""

    name: str
    editable_paths: tuple[str, ...]
    score_path: str
    direction: str
    min_bips: int
    baseline_score: float | None
    track: str | None = None


@dataclass(frozen=True)
class ScoreEvaluation:
    """Comparison of a candidate score against the benchmark's promotion gate."""

    candidate_score: float
    baseline_score: float
    delta_bps: int
    min_bips: int
    direction: str
    promoted: bool


@dataclass(frozen=True)
class RunOutcome:
    """Observed output of a local `yukon run` execution."""

    exit_code: int
    score: float | None
    metrics: dict[str, Any]
    stdout: str
    stderr: str
    error: str | None = None


def _slugify(benchmark: str) -> str:
    clean = re.sub(r"[^a-z0-9]+", "-", benchmark.lower()).strip("-")
    return (clean or "yukon-sprint")[:48]


def _normalize_rel_path(path: str) -> str:
    cleaned = path.strip().strip('"')
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.rstrip("/")


def load_benchmark_manifest(
    repo_dir: Path,
    *,
    benchmark_override: str | None = None,
    track: str | None = None,
) -> BenchmarkManifest:
    """Load `benchmark.json` from `repo_dir`, supporting schema v1 and schema v2."""
    manifest_path = repo_dir / "benchmark.json"
    if not manifest_path.is_file():
        if benchmark_override == DEFAULT_BENCHMARK:
            return BenchmarkManifest(
                name=DEFAULT_BENCHMARK,
                editable_paths=DEFAULT_MLXFAST_EDITABLE_PATHS,
                score_path="score.json",
                direction="+",
                min_bips=50,
                baseline_score=0.999098842690661,
                track=track,
            )
        raise CommandError(
            "manifest_missing",
            f"No benchmark.json found in {repo_dir}. Run from a cloned Yukon benchmark checkout "
            "or pass --dir <checkout>.",
            next_steps=[
                run(
                    ("yukon", "clone", benchmark_override or DEFAULT_BENCHMARK),
                    "Clone the benchmark checkout first.",
                ),
            ],
            directory=str(repo_dir),
        )

    try:
        raw = json.loads(manifest_path.read_text("utf-8"))
    except (OSError, ValueError) as exc:
        raise CommandError(
            "manifest_invalid",
            f"Could not parse {manifest_path}: {exc}",
            directory=str(repo_dir),
        ) from exc

    if not isinstance(raw, dict):
        raise CommandError("manifest_invalid", f"{manifest_path} must be a JSON object.")

    target: dict[str, Any] = raw
    selected_track: str | None = track
    tracks = raw.get("tracks")
    if isinstance(tracks, dict) and tracks:
        if track is None:
            selected_track = next(iter(tracks))
        chosen = tracks.get(selected_track)
        if not isinstance(chosen, dict):
            raise UsageError(
                f"Unknown track {track!r}; available tracks: {', '.join(sorted(tracks))}."
            )
        target = {**raw, **chosen}
    elif isinstance(tracks, list) and tracks:
        chosen_item: dict[str, Any] | None = None
        for item in tracks:
            if isinstance(item, dict):
                item_name = item.get("name") or item.get("trackName")
                if track is None or item_name == track:
                    chosen_item = item
                    selected_track = str(item_name) if item_name else track
                    break
        if chosen_item is None:
            raise UsageError(f"Unknown track {track!r} in {manifest_path}.")
        target = {**raw, **chosen_item}

    raw_editable = target.get("editablePaths") or raw.get("editablePaths") or ()
    editable = tuple(
        _normalize_rel_path(str(p))
        for p in raw_editable
        if isinstance(p, str) and _normalize_rel_path(p)
    )
    name = str(benchmark_override or target.get("name") or raw.get("name") or DEFAULT_BENCHMARK)
    score_path = str(target.get("scorePath") or raw.get("scorePath") or "score.json")
    direction = str(target.get("direction") or raw.get("direction") or "+").strip()
    if direction not in {"+", "-"}:
        direction = "+"
    raw_min_bips = target.get("minScoreImprovementBips", raw.get("minScoreImprovementBips", 50))
    min_bips = int(raw_min_bips) if isinstance(raw_min_bips, (int, float)) else 50
    raw_baseline = target.get("baselineScore", raw.get("baselineScore"))
    baseline = float(raw_baseline) if isinstance(raw_baseline, (int, float)) else None

    return BenchmarkManifest(
        name=name,
        editable_paths=editable,
        score_path=score_path,
        direction=direction,
        min_bips=min_bips,
        baseline_score=baseline,
        track=selected_track,
    )


def git_changed_files(repo_dir: Path) -> list[str]:
    """Return modified and untracked repo-relative paths via `git status --porcelain`."""
    proc = subprocess.run(
        ["git", "status", "--porcelain", "-uall"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or "not a git repo"
        raise CommandError(
            "git_status_failed",
            f"Could not inspect git status in {repo_dir}: {detail}",
            directory=str(repo_dir),
        )
    changed: list[str] = []
    for line in proc.stdout.splitlines():
        if len(line) < 4:
            continue
        raw_path = line[3:].strip()
        if " -> " in raw_path:
            raw_path = raw_path.split(" -> ", 1)[1].strip()
        normalized = _normalize_rel_path(raw_path)
        if normalized:
            changed.append(normalized)
    return changed


def path_within_editable(rel_path: str, editable_paths: Sequence[str]) -> bool:
    """Return True if `rel_path` matches or sits under any allowed `editablePaths` prefix."""
    norm = _normalize_rel_path(rel_path)
    for allowed in editable_paths:
        prefix = _normalize_rel_path(allowed)
        if not prefix:
            continue
        if norm == prefix or norm.startswith(prefix + "/"):
            return True
    return False


def find_editable_violations(
    changed_files: Sequence[str],
    editable_paths: Sequence[str],
    *,
    ignored_files: Sequence[str] = (LOCAL_LEDGER_FILE, "score.json"),
) -> tuple[list[str], list[str]]:
    """Split `changed_files` into `(allowed_changed, violations)` against `editable_paths`."""
    ignored = {_normalize_rel_path(p) for p in ignored_files if p}
    allowed_changed: list[str] = []
    violations: list[str] = []
    for raw in changed_files:
        norm = _normalize_rel_path(raw)
        if not norm or norm in ignored:
            continue
        if path_within_editable(norm, editable_paths):
            allowed_changed.append(norm)
        else:
            violations.append(norm)
    return allowed_changed, violations


def evaluate_score(
    candidate_score: float,
    baseline_score: float,
    *,
    direction: str = "+",
    min_bips: int = 50,
) -> ScoreEvaluation:
    """Evaluate whether `candidate_score` clears `min_bips` over `baseline_score`."""
    if baseline_score <= 0:
        delta_bps = 0
    elif direction == "-":
        delta_bps = (
            round(((baseline_score / candidate_score) - 1.0) * 10_000)
            if candidate_score > 0
            else -10_000
        )
    else:
        delta_bps = round(((candidate_score / baseline_score) - 1.0) * 10_000)
    return ScoreEvaluation(
        candidate_score=candidate_score,
        baseline_score=baseline_score,
        delta_bps=delta_bps,
        min_bips=min_bips,
        direction=direction,
        promoted=delta_bps >= min_bips,
    )


def _extract_score(payload: Any) -> tuple[float | None, dict[str, Any]]:
    if not isinstance(payload, dict):
        return None, {}
    for key in ("score", "officialScore", "candidateScore", "composite_score"):
        val = payload.get(key)
        if isinstance(val, (int, float)):
            metrics = payload.get("metrics") or payload.get("officialMetrics") or {}
            return float(val), metrics if isinstance(metrics, dict) else {}
    nested = payload.get("result")
    if isinstance(nested, dict):
        return _extract_score(nested)
    return None, {}


def execute_yukon_run(
    repo_dir: Path,
    *,
    track: str | None,
    score_path: str,
    timeout_s: int,
) -> RunOutcome:
    """Execute `yukon run --json` inside `repo_dir` and parse score + metrics."""
    cmd = ["yukon", "run", "--json"]
    if track:
        cmd.extend(["--track", track])
    try:
        proc = subprocess.run(
            cmd,
            cwd=repo_dir,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except FileNotFoundError as exc:
        raise CommandError(
            "yukon_not_installed",
            "The `yukon` CLI was not found on PATH. Install Yukon CLI before running benchmarks.",
            next_steps=[
                human("Install Yukon CLI from https://yukon.org and run `yukon login`."),
            ],
        ) from exc
    except subprocess.TimeoutExpired as exc:
        return RunOutcome(
            exit_code=124,
            score=None,
            metrics={},
            stdout=str(exc.stdout or ""),
            stderr=str(exc.stderr or ""),
            error=f"yukon run timed out after {timeout_s}s",
        )

    score: float | None = None
    metrics: dict[str, Any] = {}
    if proc.stdout.strip():
        try:
            parsed = json.loads(proc.stdout)
            score, metrics = _extract_score(parsed)
        except ValueError:
            score = None

    if score is None:
        candidate_file = repo_dir / score_path
        if candidate_file.is_file():
            try:
                score, metrics = _extract_score(json.loads(candidate_file.read_text("utf-8")))
            except (OSError, ValueError):
                score = None

    error: str | None = None
    if proc.returncode != 0:
        tail = (proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}")[-400:]
        error = f"yukon run exited with status {proc.returncode}: {tail}"
    elif score is None:
        error = f"yukon run completed without a numeric score in stdout or {score_path}"

    return RunOutcome(
        exit_code=proc.returncode,
        score=score,
        metrics=metrics,
        stdout=proc.stdout,
        stderr=proc.stderr,
        error=error,
    )


def _extract_object_id(reply: Any) -> str:
    if isinstance(reply, dict):
        result = reply.get("result")
        if isinstance(result, dict) and isinstance(result.get("id"), str):
            return str(result["id"])
        if isinstance(reply.get("id"), str):
            return str(reply["id"])
    raise CommandError(
        "unexpected_workspace_reply",
        "Keyfleet workspace write did not return an object id.",
        reply=reply,
    )


def _append_local_ledger(repo_dir: Path, entry: dict[str, Any]) -> Path:
    ledger = repo_dir / LOCAL_LEDGER_FILE
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")
    return ledger


def fetch_yukon_scoreboard(
    benchmark: str,
    *,
    api_origin: str = DEFAULT_YUKON_API,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    top_n: int = 5,
) -> dict[str, Any]:
    """Fetch public unauthenticated benchmark & promoted submissions from Yukon."""
    timeout_s = max(1.0, timeout_ms / 1000.0)
    base = api_origin.rstrip("/")
    try:
        with httpx.Client(timeout=timeout_s) as client:
            bench_resp = client.get(f"{base}/api/benchmarks", params={"name": benchmark})
            bench_resp.raise_for_status()
            bench_data = bench_resp.json()
            benchmarks = bench_data.get("benchmarks") if isinstance(bench_data, dict) else None
            chosen = next(
                (
                    b
                    for b in (benchmarks or [])
                    if isinstance(b, dict) and b.get("name") == benchmark
                ),
                None,
            )
            if chosen is None and isinstance(benchmarks, list) and benchmarks:
                chosen = benchmarks[0] if isinstance(benchmarks[0], dict) else None
            if not isinstance(chosen, dict) or not isinstance(chosen.get("id"), str):
                raise CommandError(
                    "benchmark_not_found",
                    f"Yukon benchmark {benchmark!r} was not found at {base}.",
                    benchmark=benchmark,
                )
            bench_id = chosen["id"]
            subs_resp = client.get(f"{base}/api/benchmarks/{bench_id}/submissions")
            subs_resp.raise_for_status()
            subs_data = subs_resp.json()
    except CommandError:
        raise
    except httpx.HTTPError as exc:
        raise CommandError(
            "yukon_unreachable",
            f"Could not read public Yukon standings from {base}: {exc}",
            exit_code=EXIT_UNREACHABLE,
            benchmark=benchmark,
        ) from exc

    raw_subs = subs_data.get("submissions") if isinstance(subs_data, dict) else []
    submissions = [s for s in raw_subs if isinstance(s, dict)] if isinstance(raw_subs, list) else []
    promoted = [s for s in submissions if s.get("promotionStatus") == "promoted"]
    promoted.sort(key=lambda s: float(s.get("officialScore") or 0.0), reverse=True)

    leaders: list[dict[str, Any]] = []
    for sub in promoted[:top_n]:
        metrics = sub.get("officialMetrics")
        metrics_map = metrics if isinstance(metrics, dict) else {}
        note_lines = str(sub.get("note") or "").splitlines()
        model_line = next((ln[6:].strip() for ln in note_lines if ln.startswith("Model:")), None)
        harness_line = next(
            (ln[8:].strip() for ln in note_lines if ln.startswith("Harness:")), None
        )
        leaders.append(
            {
                "id": sub.get("id"),
                "solver": sub.get("solverUsername") or "unknown",
                "score": sub.get("officialScore"),
                "decode_speedup": metrics_map.get("decode_speedup"),
                "prefill_speedup": metrics_map.get("prefill_speedup"),
                "model": model_line,
                "harness": harness_line,
                "published_at": sub.get("scorePublishedAt") or sub.get("createdAt"),
            }
        )

    frontier = leaders[0]["score"] if leaders else chosen.get("baselineScore")
    return {
        "benchmark": chosen.get("name", benchmark),
        "benchmark_id": bench_id,
        "status": chosen.get("status"),
        "direction": chosen.get("direction", "+"),
        "baseline_score": chosen.get("baselineScore"),
        "frontier_score": frontier,
        "min_bips": chosen.get("minScoreImprovementBips", 50),
        "editable_paths": chosen.get("editablePaths") or [],
        "total_submissions": len(submissions),
        "promoted_count": len(promoted),
        "leaders": leaders,
    }


def _atomic_write_text(dest: Path, content: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".skill.", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def yukon_group() -> click.Group:
    """Register `regents yukon` (`run`, `seed`, `install-skill`, `status`)."""

    @click.group(
        "yukon",
        help="Run Yukon benchmarks (including mlx.fast) behind editablePaths checks and "
        "auto-log outcomes into Keyfleet ActiveGraph dead_end / finding ledgers.",
        no_args_is_help=True,
    )
    def grp() -> None:
        pass

    @grp.command(
        "run",
        help="Check editablePaths, execute `yukon run`, and auto-log a native Keyfleet "
        "ActiveGraph dead_end (on rejection/failure) or finding + optional task submission "
        "(on promotion).",
    )
    @click.option(
        "--fleet",
        "fleet_id",
        required=True,
        help="Target Keyfleet ID (e.g. pf_... or fleet_tech_classic).",
    )
    @click.option(
        "--task", "task_id", required=True, help="ActiveGraph Lens task ID (e.g. task#2)."
    )
    @click.option(
        "--dir",
        "repo_dir",
        type=click.Path(path_type=Path),
        default=Path("."),
        show_default=True,
        help="Cloned Yukon benchmark directory.",
    )
    @click.option("--benchmark", help="Benchmark name override (defaults to benchmark.json).")
    @click.option("--track", help="Schema-v2 track name (optional).")
    @click.option(
        "--as-key",
        type=click.IntRange(1),
        default=1,
        show_default=True,
        help="Key number to write as (1 for Personal Fleets).",
    )
    @click.option(
        "--project", default=DEFAULT_PROJECT, show_default=True, help="ActiveGraph project slug."
    )
    @click.option(
        "--lens",
        default="profiler",
        show_default=True,
        help="Anti-basin lens tag (profiler|transfer|systems|contrarian).",
    )
    @click.option(
        "--hypothesis",
        "what_was_tried",
        help="Short summary of what this candidate tried (stored on dead_end/finding).",
    )
    @click.option(
        "--baseline",
        "baseline_override",
        type=float,
        help="Override control/frontier score to compare against.",
    )
    @click.option(
        "--min-bips", type=click.IntRange(0), help="Override minimum improvement gate in bps."
    )
    @click.option(
        "--score-file",
        type=click.Path(exists=True, dir_okay=False, path_type=Path),
        help="Read a pre-computed score.json instead of spawning `yukon run`.",
    )
    @click.option(
        "--submit-task",
        is_flag=True,
        help="On promotion, also call keyfleet_workspace_submit_task for peer review.",
    )
    @click.option(
        "--expected-version",
        type=click.IntRange(1),
        help="Task version for --submit-task (auto-fetched if omitted).",
    )
    @click.option("--result-ref", help="Result URL/commit ref attached when --submit-task runs.")
    @click.option(
        "--skip-editable-check",
        is_flag=True,
        help="Bypass git editablePaths guard (local debugging only).",
    )
    @click.option(
        "--no-post",
        is_flag=True,
        help="Skip posting to Keyfleet ActiveGraph (still validates and appends local ledger).",
    )
    @click.option(
        "--no-local-ledger", is_flag=True, help="Do not append to local .yukon-basins.jsonl."
    )
    @click.option(
        "--dry-run",
        is_flag=True,
        help="Validate editablePaths and compute exact ActiveGraph payloads without writing.",
    )
    @click.option(
        "--run-timeout-s",
        type=click.IntRange(5, 7200),
        default=900,
        show_default=True,
        help="Timeout in seconds for `yukon run`.",
    )
    @click.option("--base-url", help="Override Regents origin.")
    @click.option(
        "--timeout-ms",
        type=click.IntRange(1, 300_000),
        default=DEFAULT_TIMEOUT_MS,
        show_default=True,
        help="MCP request timeout in ms.",
    )
    @click.option("--json", "as_json", is_flag=True, help="Print machine-readable JSON.")
    def run_cmd(
        fleet_id: str,
        task_id: str,
        repo_dir: Path,
        benchmark: str | None,
        track: str | None,
        as_key: int,
        project: str,
        lens: str,
        what_was_tried: str | None,
        baseline_override: float | None,
        min_bips: int | None,
        score_file: Path | None,
        submit_task: bool,
        expected_version: int | None,
        result_ref: str | None,
        skip_editable_check: bool,
        no_post: bool,
        no_local_ledger: bool,
        dry_run: bool,
        run_timeout_s: int,
        base_url: str | None,
        timeout_ms: int,
        as_json: bool,
    ) -> None:
        resolved_dir = repo_dir.resolve()
        manifest = load_benchmark_manifest(resolved_dir, benchmark_override=benchmark, track=track)
        changed_allowed: list[str] = []
        if not skip_editable_check:
            changed = git_changed_files(resolved_dir)
            changed_allowed, violations = find_editable_violations(
                changed,
                manifest.editable_paths,
                ignored_files=(LOCAL_LEDGER_FILE, manifest.score_path, "score.json"),
            )
            if violations:
                raise CommandError(
                    "editable_paths_violation",
                    "Refusing to run: modified files fall outside benchmark.json editablePaths.",
                    exit_code=EXIT_FAILED,
                    next_steps=[
                        human(
                            "Revert or move files outside editablePaths before running: "
                            + ", ".join(violations)
                        ),
                    ],
                    benchmark=manifest.name,
                    violations=violations,
                    editable_paths=list(manifest.editable_paths),
                )

        if score_file is not None:
            try:
                parsed = json.loads(score_file.read_text("utf-8"))
            except (OSError, ValueError) as exc:
                raise CommandError(
                    "score_file_invalid", f"Could not read {score_file}: {exc}"
                ) from exc
            parsed_score, parsed_metrics = _extract_score(parsed)
            outcome = RunOutcome(
                exit_code=0 if parsed_score is not None else 1,
                score=parsed_score,
                metrics=parsed_metrics,
                stdout="",
                stderr="",
                error=None if parsed_score is not None else f"No numeric score in {score_file}",
            )
        else:
            outcome = execute_yukon_run(
                resolved_dir,
                track=manifest.track,
                score_path=manifest.score_path,
                timeout_s=run_timeout_s,
            )

        baseline = (
            baseline_override if baseline_override is not None else (manifest.baseline_score or 1.0)
        )
        gate_bips = min_bips if min_bips is not None else manifest.min_bips
        evaluation: ScoreEvaluation | None = None
        if outcome.score is not None and outcome.error is None:
            evaluation = evaluate_score(
                outcome.score,
                baseline,
                direction=manifest.direction,
                min_bips=gate_bips,
            )
            verdict = "promoted" if evaluation.promoted else "rejected"
        else:
            verdict = "failed"

        summary_tried = what_was_tried or (
            f"Edited {', '.join(changed_allowed[:4])} under lens `{lens}` on {manifest.name}."
            if changed_allowed
            else f"Ran candidate under lens `{lens}` on {manifest.name}."
        )
        run_id = uuid.uuid4().hex[:12]

        if verdict == "promoted" and evaluation is not None:
            ag_type = "finding"
            ag_data: dict[str, Any] = {
                "title": f"Yukon +{evaluation.delta_bps} bps ({lens}): {manifest.name}",
                "statement": (
                    f"{summary_tried} Candidate scored {evaluation.candidate_score:.6f} vs "
                    f"baseline {evaluation.baseline_score:.6f} (+{evaluation.delta_bps} bps, "
                    f"gate {evaluation.min_bips} bps)."
                ),
                "confidence": "high",
            }
            link_note = (
                f"Promoted candidate (+{evaluation.delta_bps} bps) logged by regents yukon run"
            )
        else:
            ag_type = "dead_end"
            why_failed = (
                outcome.error
                if outcome.error is not None
                else (
                    f"Candidate scored {evaluation.candidate_score:.6f} vs baseline "
                    f"{evaluation.baseline_score:.6f} ({evaluation.delta_bps:+d} bps, below "
                    f"+{evaluation.min_bips} bps promotion gate)."
                    if evaluation is not None
                    else "Candidate did not produce a valid benchmark score."
                )
            )
            ag_data = {
                "title": f"Basin ({lens}): {summary_tried[:72]}",
                "what_was_tried": summary_tried,
                "why_it_failed": why_failed,
            }
            link_note = "Explored dead basin auto-logged by regents yukon run"

        ledger_entry: dict[str, Any] = {
            "recorded_at": datetime.now(UTC).isoformat(),
            "benchmark": manifest.name,
            "fleet_id": fleet_id,
            "task_id": task_id,
            "lens": lens,
            "editable_paths_touched": changed_allowed,
            "baseline_score": baseline,
            "candidate_score": outcome.score,
            "delta_bps": evaluation.delta_bps if evaluation is not None else None,
            "min_bips": gate_bips,
            "verdict": verdict,
            "what_was_tried": summary_tried,
            "error": outcome.error,
        }

        ledger_path: Path | None = None
        if not no_local_ledger and not dry_run:
            ledger_path = _append_local_ledger(resolved_dir, ledger_entry)

        activegraph_result: dict[str, Any] = {
            "posted": False,
            "dry_run": dry_run,
            "object_type": ag_type,
            "object_data": ag_data,
        }

        if not no_post and not dry_run:
            origin = resolve_origin(base_url)
            created_reply, _auth = mcp_client.call_tool(
                origin,
                "workspace",
                "keyfleet_workspace_create",
                {
                    "fleet_id": fleet_id,
                    "as_key": as_key,
                    "command_id": f"yukon-run-{run_id}-{ag_type}",
                    "project": project,
                    "type": ag_type,
                    "data": ag_data,
                },
                timeout_ms,
            )
            created_id = _extract_object_id(created_reply)
            mcp_client.call_tool(
                origin,
                "workspace",
                "keyfleet_workspace_link",
                {
                    "fleet_id": fleet_id,
                    "as_key": as_key,
                    "command_id": f"yukon-run-{run_id}-link",
                    "source": task_id,
                    "target": created_id,
                    "type": "produces",
                    "note": link_note,
                },
                timeout_ms,
            )
            activegraph_result.update(
                {
                    "posted": True,
                    "object_id": created_id,
                    "linked_from": task_id,
                    "relation": "produces",
                }
            )
            if verdict == "promoted" and submit_task:
                version_to_submit = expected_version
                if version_to_submit is None:
                    shown_task, _ = mcp_client.call_tool(
                        origin,
                        "workspace",
                        "keyfleet_workspace_show",
                        {"fleet_id": fleet_id, "id": task_id},
                        timeout_ms,
                    )
                    if isinstance(shown_task, dict):
                        obj = shown_task.get("object")
                        if isinstance(obj, dict) and isinstance(obj.get("version"), int):
                            version_to_submit = obj["version"]
                if version_to_submit is None:
                    version_to_submit = 1
                submit_args: dict[str, Any] = {
                    "fleet_id": fleet_id,
                    "as_key": as_key,
                    "command_id": f"yukon-run-{run_id}-submit",
                    "id": task_id,
                    "expected_version": version_to_submit,
                    "evidence": [created_id],
                    "reason": ag_data["statement"],
                }
                if result_ref:
                    submit_args["result_ref"] = result_ref
                mcp_client.call_tool(
                    origin,
                    "workspace",
                    "keyfleet_workspace_submit_task",
                    submit_args,
                    timeout_ms,
                )
                activegraph_result["task_submitted"] = True

        payload: dict[str, Any] = {
            "benchmark": manifest.name,
            "fleet_id": fleet_id,
            "task_id": task_id,
            "lens": lens,
            "verdict": verdict,
            "editable_paths_checked": not skip_editable_check,
            "editable_paths_touched": changed_allowed,
            "baseline_score": baseline,
            "candidate_score": outcome.score,
            "delta_bps": evaluation.delta_bps if evaluation is not None else None,
            "min_bips": gate_bips,
            "local_ledger": str(ledger_path) if ledger_path else None,
            "activegraph": activegraph_result,
        }

        steps: list[Step] = []
        if verdict == "promoted":
            steps.append(
                done(
                    f"Candidate cleared +{gate_bips} bps gate ({evaluation.delta_bps:+d} bps)"
                    if evaluation
                    else "Candidate promoted"
                )
            )
            steps.append(
                human(
                    "Have a second fleet Key verify the commit, then submit with "
                    "`yukon submit --wait --model <exact-model> --harness <harness> "
                    "--coauthors ...`."
                )
            )
        else:
            steps.append(
                run(
                    (
                        "regents",
                        "yukon",
                        "status",
                        "--benchmark",
                        manifest.name,
                        "--fleet",
                        fleet_id,
                    ),
                    "Check live frontier standings and fleet dead-ends before pivoting lenses.",
                )
            )

        summary = Panel(
            f"[bold]{manifest.name}[/bold] · verdict: [bold]{verdict}[/bold]\n"
            f"Score: {outcome.score} (baseline {baseline}, delta "
            f"{evaluation.delta_bps if evaluation else 'n/a'} bps, gate +{gate_bips} bps)\n"
            f"ActiveGraph: {ag_type} "
            f"({activegraph_result.get('object_id') or ('dry-run' if dry_run else 'not posted')})",
            title="Yukon Run",
        )
        output.emit(payload, as_json=as_json, next_steps=steps, shown=[summary])

    @grp.command(
        "seed",
        help="Idempotently seed a Yukon Anti-Basin sprint (1 goal + 4 orthogonal Lens tasks "
        "+ 1 Basin Ledger note + 5 links) into a Keyfleet ActiveGraph workspace.",
    )
    @click.option("--fleet", "fleet_id", required=True, help="Target Keyfleet ID.")
    @click.option(
        "--benchmark", default=DEFAULT_BENCHMARK, show_default=True, help="Yukon benchmark slug."
    )
    @click.option(
        "--as-key",
        type=click.IntRange(1),
        default=1,
        show_default=True,
        help="Key number to write as.",
    )
    @click.option(
        "--project", default=DEFAULT_PROJECT, show_default=True, help="ActiveGraph project slug."
    )
    @click.option(
        "--dry-run",
        is_flag=True,
        help="Print deterministic command IDs and payloads without writing.",
    )
    @click.option("--base-url", help="Override Regents origin.")
    @click.option(
        "--timeout-ms",
        type=click.IntRange(1, 300_000),
        default=DEFAULT_TIMEOUT_MS,
        show_default=True,
        help="MCP request timeout in ms.",
    )
    @click.option("--json", "as_json", is_flag=True, help="Print machine-readable JSON.")
    def seed_cmd(
        fleet_id: str,
        benchmark: str,
        as_key: int,
        project: str,
        dry_run: bool,
        base_url: str | None,
        timeout_ms: int,
        as_json: bool,
    ) -> None:
        origin = resolve_origin(base_url)
        slug = _slugify(benchmark)
        prefix = f"yukon-sprint-{slug}-v1"
        skill_url = f"{origin}{YUKON_SKILL_PATH}"
        goal_data = {
            "title": f"Yukon Sprint: {benchmark} — Anti-Basin Speedup",
            "outcome": (
                f"Beat the {benchmark} frontier (>= +50 bips) using 4 orthogonal lenses "
                "and a shared ActiveGraph dead_end basin ledger."
            ),
            "status": "open",
        }
        note_data = {
            "title": "Anti-Basin Rules, regents-yukon Skill & Dead-End Ledger",
            "body": (
                f"Install {skill_url}. Read existing ActiveGraph dead_ends before coding, "
                "route Mac spend through Cloak Incognito (http://127.0.0.1:8742), and log every "
                "rejected run with `regents yukon run --fleet ... --task ...`."
            ),
        }

        if dry_run:
            payload: dict[str, Any] = {
                "dry_run": True,
                "fleet_id": fleet_id,
                "benchmark": benchmark,
                "command_prefix": prefix,
                "objects_planned": 6,
                "links_planned": 5,
            }
            output.emit(
                payload,
                as_json=as_json,
                next_steps=[
                    run(
                        ("regents", "yukon", "seed", "--fleet", fleet_id, "--benchmark", benchmark),
                        "Run without --dry-run to write the sprint into ActiveGraph.",
                    )
                ],
            )
            return

        goal_reply, _ = mcp_client.call_tool(
            origin,
            "workspace",
            "keyfleet_workspace_create",
            {
                "fleet_id": fleet_id,
                "as_key": as_key,
                "command_id": f"{prefix}-goal",
                "project": project,
                "type": "goal",
                "data": goal_data,
            },
            timeout_ms,
        )
        goal_id = _extract_object_id(goal_reply)
        task_ids: list[str] = []
        for lens_key, title, deliverable in LENSES:
            task_reply, _ = mcp_client.call_tool(
                origin,
                "workspace",
                "keyfleet_workspace_create",
                {
                    "fleet_id": fleet_id,
                    "as_key": as_key,
                    "command_id": f"{prefix}-{lens_key}",
                    "project": project,
                    "type": "task",
                    "data": {
                        "title": f"{title} ({slug})",
                        "deliverable": deliverable,
                        "progress": "todo",
                    },
                },
                timeout_ms,
            )
            tid = _extract_object_id(task_reply)
            task_ids.append(tid)
            mcp_client.call_tool(
                origin,
                "workspace",
                "keyfleet_workspace_link",
                {
                    "fleet_id": fleet_id,
                    "as_key": as_key,
                    "command_id": f"{prefix}-link-{lens_key}",
                    "source": tid,
                    "target": goal_id,
                    "type": "implements",
                    "note": "Orthogonal Anti-Basin Lens task",
                },
                timeout_ms,
            )

        note_reply, _ = mcp_client.call_tool(
            origin,
            "workspace",
            "keyfleet_workspace_create",
            {
                "fleet_id": fleet_id,
                "as_key": as_key,
                "command_id": f"{prefix}-ledger-note",
                "project": project,
                "type": "note",
                "data": note_data,
            },
            timeout_ms,
        )
        note_id = _extract_object_id(note_reply)
        mcp_client.call_tool(
            origin,
            "workspace",
            "keyfleet_workspace_link",
            {
                "fleet_id": fleet_id,
                "as_key": as_key,
                "command_id": f"{prefix}-link-ledger-note",
                "source": note_id,
                "target": goal_id,
                "type": "references",
                "note": "Shared Anti-Basin rules, regents-yukon skill, and dead_end ledger",
            },
            timeout_ms,
        )

        payload = {
            "fleet_id": fleet_id,
            "benchmark": benchmark,
            "project": project,
            "goal_id": goal_id,
            "task_ids": task_ids,
            "note_id": note_id,
            "links_count": len(task_ids) + 1,
        }
        output.emit(
            payload,
            as_json=as_json,
            next_steps=[
                run(
                    ("regents", "yukon", "run", "--fleet", fleet_id, "--task", task_ids[0]),
                    "Run your first candidate under Lens A and auto-log results.",
                )
            ],
        )

    @grp.command(
        "install-skill",
        help="Atomically download and install the regents-yukon Anti-Basin Solver SKILL.md.",
    )
    @click.option(
        "--dir",
        "target_dir",
        type=click.Path(path_type=Path),
        default=Path("~/.agents/skills"),
        show_default=True,
        help="Skills root directory (writes <dir>/regents-yukon/SKILL.md).",
    )
    @click.option(
        "--all-harnesses",
        is_flag=True,
        help="Install into every existing harness (~/.claude, ~/.agents, ~/.codex, ~/.openclaw).",
    )
    @click.option("--base-url", help="Override Regents origin.")
    @click.option(
        "--timeout-ms",
        type=click.IntRange(1, 300_000),
        default=DEFAULT_TIMEOUT_MS,
        show_default=True,
        help="HTTP timeout in ms.",
    )
    @click.option("--json", "as_json", is_flag=True, help="Print machine-readable JSON.")
    def install_skill_cmd(
        target_dir: Path,
        all_harnesses: bool,
        base_url: str | None,
        timeout_ms: int,
        as_json: bool,
    ) -> None:
        origin = resolve_origin(base_url)
        skill_url = f"{origin}{YUKON_SKILL_PATH}"
        try:
            with httpx.Client(
                timeout=max(1.0, timeout_ms / 1000.0), follow_redirects=True
            ) as client:
                resp = client.get(skill_url, headers={"Accept": "text/markdown"})
                resp.raise_for_status()
                body = resp.text
        except httpx.HTTPError as exc:
            raise CommandError(
                "skill_download_failed",
                f"Could not download {skill_url}: {exc}",
                exit_code=EXIT_UNREACHABLE,
                url=skill_url,
            ) from exc

        if "name: regents-yukon" not in body:
            raise CommandError(
                "skill_invalid",
                f"Downloaded skill from {skill_url} is missing regents-yukon frontmatter.",
                url=skill_url,
            )

        roots: list[Path] = []
        if all_harnesses:
            for candidate in HARNESS_SKILL_DIRS:
                expanded = candidate.expanduser()
                if expanded.parent.exists():
                    roots.append(expanded)
        if not roots:
            roots = [target_dir.expanduser()]

        installed_paths: list[str] = []
        for root in roots:
            dest = root / "regents-yukon" / "SKILL.md"
            _atomic_write_text(dest, body)
            installed_paths.append(str(dest))

        payload = {
            "skill": "regents-yukon",
            "source_url": skill_url,
            "installed_paths": installed_paths,
            "bytes": len(body.encode("utf-8")),
        }
        output.emit(
            payload,
            as_json=as_json,
            next_steps=[
                done(f"Installed regents-yukon to {len(installed_paths)} location(s)."),
                run(("regents", "yukon", "status"), "Inspect the current mlx.fast frontier."),
            ],
        )

    @grp.command(
        "status",
        help="Show live public Yukon benchmark standings alongside your Keyfleet's ActiveGraph "
        "dead_end and finding counts.",
    )
    @click.option(
        "--benchmark", default=DEFAULT_BENCHMARK, show_default=True, help="Yukon benchmark slug."
    )
    @click.option(
        "--fleet",
        "fleet_id",
        help="Optional Keyfleet ID to include ActiveGraph dead_end / finding counts.",
    )
    @click.option(
        "--top",
        "top_n",
        type=click.IntRange(1, 20),
        default=5,
        show_default=True,
        help="Number of promoted leaders to display.",
    )
    @click.option(
        "--yukon-api", default=DEFAULT_YUKON_API, show_default=True, help="Yukon public API origin."
    )
    @click.option("--base-url", help="Override Regents origin.")
    @click.option(
        "--timeout-ms",
        type=click.IntRange(1, 300_000),
        default=DEFAULT_TIMEOUT_MS,
        show_default=True,
        help="Request timeout in ms.",
    )
    @click.option("--json", "as_json", is_flag=True, help="Print machine-readable JSON.")
    def status_cmd(
        benchmark: str,
        fleet_id: str | None,
        top_n: int,
        yukon_api: str,
        base_url: str | None,
        timeout_ms: int,
        as_json: bool,
    ) -> None:
        board = fetch_yukon_scoreboard(
            benchmark,
            api_origin=yukon_api,
            timeout_ms=timeout_ms,
            top_n=top_n,
        )
        fleet_summary: dict[str, Any] | None = None
        if fleet_id:
            origin = resolve_origin(base_url)
            ws_board, _ = mcp_client.call_tool(
                origin,
                "workspace",
                "keyfleet_workspace_board",
                {"fleet_id": fleet_id},
                timeout_ms,
            )
            counts = ws_board.get("counts") if isinstance(ws_board, dict) else {}
            fleet_summary = {
                "fleet_id": fleet_id,
                "counts": counts if isinstance(counts, dict) else {},
            }

        payload = {**board, "fleet": fleet_summary}
        table = Table(title=f"Yukon Frontier — {board['benchmark']}")
        table.add_column("#", justify="right")
        table.add_column("Solver")
        table.add_column("Score", justify="right")
        table.add_column("Decode", justify="right")
        table.add_column("Prefill", justify="right")
        table.add_column("Model / Harness")
        for idx, leader in enumerate(board["leaders"], start=1):
            score_s = (
                f"{leader['score']:.4f}x" if isinstance(leader.get("score"), (int, float)) else "-"
            )
            dec_s = (
                f"{leader['decode_speedup']:.3f}x"
                if isinstance(leader.get("decode_speedup"), (int, float))
                else "-"
            )
            pre_s = (
                f"{leader['prefill_speedup']:.3f}x"
                if isinstance(leader.get("prefill_speedup"), (int, float))
                else "-"
            )
            mh = " / ".join(p for p in (leader.get("model"), leader.get("harness")) if p) or "-"
            table.add_row(str(idx), str(leader["solver"]), score_s, dec_s, pre_s, mh)

        next_list: list[Step] = [
            run(
                ("regents", "yukon", "install-skill"),
                "Install regents-yukon before starting a candidate.",
            )
        ]
        if fleet_id:
            next_list.append(
                run(
                    ("regents", "yukon", "seed", "--fleet", fleet_id, "--benchmark", benchmark),
                    f"Seed the 4-lens ActiveGraph sprint into {fleet_id}.",
                )
            )
        output.emit(payload, as_json=as_json, next_steps=next_list, shown=[table])

    return grp
