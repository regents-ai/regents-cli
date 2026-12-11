"""Canonical Click command group `regents defend` for running, previewing, and reproducing
defense jobs with allowlisted, scrubbed Repair Records.
"""

from __future__ import annotations

import json
import re
import subprocess
import tarfile
import tempfile
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

import click
from pydantic import ValidationError
from rich.panel import Panel
from rich.table import Table

from regents_cli import next_steps, output
from regents_cli.defend.recipes import (
    RECIPES,
    apply_recipe_text,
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
from regents_cli.errors import CommandError, UsageError

_REMOTE_REPO_RE = re.compile(r"[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?$")


def _utc_now() -> str:
    return datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _git_output(repo: Path, *args: str) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _detect_repo_slug(repo: Path) -> str | None:
    remote = _git_output(repo, "remote", "get-url", "origin")
    if not remote:
        return None
    match = _REMOTE_REPO_RE.search(remote)
    return match.group(1) if match else None


def _cli_version() -> str:
    try:
        return version("regents-cli")
    except PackageNotFoundError:
        return "dev"


def _worktree_dirty(repo: Path, rel_file: str) -> bool:
    status = _git_output(repo, "status", "--porcelain", "--", rel_file)
    return bool(status)


def _reject_symlinks(target_dir: Path, rel_path: Path) -> None:
    """Refuse symlinks anywhere along `rel_path` inside `target_dir` before calling `.resolve()`."""
    cur = target_dir
    for part in rel_path.parts:
        cur = cur / part
        if cur.is_symlink():
            raise UsageError(
                f"Refusing symlink target {rel_path.as_posix()!r}; "
                "pass a real repository file inside --target."
            )


def _resolve_target_file(
    target_dir: Path,
    rel_file: str | None,
    *,
    default_file: str | None = "Dockerfile",
) -> tuple[Path, str]:
    root = target_dir.resolve()
    raw_rel = rel_file if rel_file is not None else default_file
    if raw_rel is None:
        raise UsageError("Pass --file <repo-relative-path> for this defense recipe.")

    stripped = raw_rel.strip()
    if not stripped:
        raise UsageError("Target --file must be a non-empty repo-relative path.")
    rel_path = Path(stripped)
    if rel_path.is_absolute() or ".." in rel_path.parts:
        raise UsageError("target --file must stay inside --target directory")

    _reject_symlinks(target_dir, rel_path)
    candidate = (target_dir / rel_path).resolve()
    if not candidate.is_relative_to(root):
        raise UsageError("target --file must stay inside --target directory")
    if not candidate.is_file():
        if rel_file is None:
            raise UsageError(
                f"Pass --file <repo-relative-path> when {default_file} is not at target root."
            )
        raise CommandError("file_not_found", f"Target file not found: {stripped}")
    return candidate, candidate.relative_to(root).as_posix()


def _extract_pinned_commit(repo: Path, commit: str, dest: Path) -> None:
    """Extract `commit` into a clean directory using `git archive` (zero ambient state)."""
    proc = subprocess.run(
        ["git", "-C", str(repo), "archive", "--format=tar", commit],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip() or f"commit {commit}"
        raise CommandError(
            "commit_not_found",
            f"Could not extract pinned commit {commit}: {detail}",
        )
    tar_path = dest / "archive.tar"
    tar_path.write_bytes(proc.stdout)
    try:
        with tarfile.open(tar_path, mode="r:") as archive:
            archive.extractall(dest, filter="data")
    finally:
        tar_path.unlink(missing_ok=True)


def _load_record(path: Path) -> RepairRecord:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise CommandError("record_unreadable", f"Could not read repair record: {error}") from error
    if not isinstance(raw, dict):
        raise CommandError("record_invalid", "Repair record must be a JSON object.")
    leakage = scan_for_leakage(raw)
    if leakage:
        raise CommandError(
            "leakage_detected",
            "Refused repair record because specified leakage rules matched: " + "; ".join(leakage),
        )
    try:
        return RepairRecord.model_validate(raw)
    except ValidationError as error:
        raise CommandError(
            "record_schema_invalid",
            f"Repair record failed strict allowlist validation: {error.errors()[0]['msg']}",
        ) from error


def _render_record_panel(record: RepairRecord, *, title: str) -> Panel:
    chk = record.recorded_check
    post = record.posture
    table = Table.grid(padding=(0, 2))
    table.add_column(style="bold", no_wrap=True)
    table.add_column(overflow="fold")
    table.add_row("Schema", record.schema_version)
    table.add_row("Recipe", f"{chk.recipe_id} ({chk.check_kind})")
    table.add_row("Target", f"{chk.target_repo} :: {chk.target_file}")
    table.add_row("Base commit", chk.base_commit)
    if chk.repaired_commit:
        table.add_row("Repaired commit", chk.repaired_commit)
    table.add_row(
        "Recorded check",
        f"{chk.before_status} ({chk.before_findings} finding(s)) -> "
        f"{chk.after_status} ({chk.after_findings} finding(s))",
    )
    table.add_row("Summary", chk.summary)
    table.add_row(
        "Posture (4-state)",
        f"implemented={post.implemented} | released={post.released} | "
        f"active={post.active} | enforced={post.enforced}",
    )
    table.add_row("Posture note", post.note)
    table.add_row("Record digest", f"{record.record_digest} (integrity ID, not proof of truth)")
    if record.reproduction is not None:
        rep = record.reproduction
        if not rep.matches_recorded_check:
            repro_label = "MISMATCH"
        elif rep.is_repair_effective:
            repro_label = "MATCHED (repair effective)"
        else:
            repro_label = "REPRODUCED (repair NOT effective: repaired commit still fails)"
        table.add_row(
            "Reproduction",
            f"{repro_label} "
            f"(by {rep.reproduced_by}, clean_env={rep.clean_environment}, "
            f"base={rep.base_check_status}, repaired={rep.repaired_check_status}, "
            f"repair_effective={rep.is_repair_effective}, "
            f"reapply_match={rep.reapply_matches_repaired})",
        )
        if record.reproduction_digest:
            table.add_row("Repro digest", record.reproduction_digest)
    else:
        table.add_row("Reproduction", "Not yet independently reproduced")
    return Panel(table, title=title, border_style="cyan")


def defend_group() -> click.Group:
    @click.group(
        "defend",
        help=(
            "Give your agent a local offline defense job (no remote HTTP/MCP/WebMCP upload "
            "endpoint; regents defend itself sends zero network bytes; run your coding agent "
            "through Cloak Incognito (127.0.0.1:8742) to control upstream LLM context): "
            "1) list recipes (`regents defend recipes`), "
            "2) inspect or apply a deterministic repair "
            "(`regents defend run --target <repo> --recipe <id> --file <path> --apply`), "
            "3) commit the fix and emit a pinned Repair Record "
            "(`regents defend run --target <repo> --recipe <id> --file <path> "
            "--base-commit <BASE_SHA> --repaired-commit <HEAD_SHA> --out repair-record.json`), "
            "4) audit allowlist/leakage/digest (`regents defend preview repair-record.json`), and "
            "5) verify clean-room reproduction "
            "(`regents defend reproduce repair-record.json --repo <repo>`)."
        ),
        no_args_is_help=True,
    )
    def group() -> None:
        pass

    @group.command("recipes", help="List available deterministic defense recipes.")
    @click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
    def recipes_cmd(as_json: bool) -> None:
        items = [
            {
                "recipe_id": spec.recipe_id,
                "title": spec.title,
                "check_kind": spec.check_kind,
                "supports_apply": spec.supports_apply,
                "summary": spec.summary,
            }
            for spec in RECIPES.values()
        ]
        steps = [
            next_steps.run(
                [
                    "regents",
                    "defend",
                    "run",
                    "--target",
                    ".",
                    "--recipe",
                    "container-nonroot-runtime",
                    "--file",
                    "Dockerfile",
                ],
                "Inspect an authorized target with a recipe",
            )
        ]
        output.emit({"recipes": items}, as_json=as_json, next_steps=steps)

    recipe_choices = sorted(RECIPES.keys())

    @group.command(
        "run",
        help=(
            "Inspect an authorized local git repo, optionally apply the repair (--apply), "
            "and emit a scrubbed regents.repair-record.v1 JSON record (printed with --json "
            "and/or written to --out). To make the record reproducible via `defend reproduce`, "
            "commit the change first and re-run with --base-commit <BASE_SHA> "
            "--repaired-commit <HEAD_SHA> --out <record.json>."
        ),
    )
    @click.option(
        "--target",
        "target_dir",
        type=click.Path(exists=True, file_okay=False, path_type=Path),
        required=True,
        help="Path to the authorized local git repository.",
    )
    @click.option(
        "--recipe",
        "recipe_id",
        metavar="RECIPE",
        type=click.Choice(recipe_choices),
        required=True,
        help="Defense recipe to run: " + ", ".join(recipe_choices) + ".",
    )
    @click.option(
        "--file",
        "rel_file",
        type=str,
        default=None,
        help="Repo-relative path of the target file (default: Dockerfile).",
    )
    @click.option(
        "--repo-slug",
        type=str,
        default=None,
        help="Public owner/repo identifier (inferred from origin remote when omitted).",
    )
    @click.option(
        "--base-commit",
        type=str,
        default=None,
        help="Override base commit SHA (defaults to current git HEAD).",
    )
    @click.option(
        "--repaired-commit",
        type=str,
        default=None,
        help="Record the pinned repaired commit SHA (for post-commit record generation).",
    )
    @click.option(
        "--apply",
        "do_apply",
        is_flag=True,
        help="Apply the deterministic repair to the target file and verify the result.",
    )
    @click.option(
        "--posture-note",
        type=str,
        default=None,
        help="Bounded single-line note explaining rollout posture (defaults per recipe).",
    )
    @click.option(
        "--out",
        "out_path",
        type=click.Path(dir_okay=False, path_type=Path),
        default=None,
        help="Optional path to write the allowlisted JSON repair record.",
    )
    @click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
    def run_cmd(
        target_dir: Path,
        recipe_id: str,
        rel_file: str | None,
        repo_slug: str | None,
        base_commit: str | None,
        repaired_commit: str | None,
        do_apply: bool,
        posture_note: str | None,
        out_path: Path | None,
        as_json: bool,
    ) -> None:
        spec = RECIPES[recipe_id]
        file_path, clean_rel = _resolve_target_file(
            target_dir, rel_file, default_file=spec.default_file
        )
        resolved_slug = repo_slug or _detect_repo_slug(target_dir)
        if not resolved_slug:
            raise UsageError("Could not infer owner/repo from git origin; pass --repo-slug.")
        resolved_base = base_commit or _git_output(target_dir, "rev-parse", "HEAD")
        if not resolved_base:
            raise UsageError("Could not read git HEAD commit; pass --base-commit.")
        resolved_note = posture_note or spec.default_posture_note

        if do_apply:
            if not spec.supports_apply:
                raise UsageError(
                    f"Recipe '{recipe_id}' is audit-only; patch the file and run again with "
                    "--base-commit and --repaired-commit to record and verify the fix."
                )
            try:
                before, after, changed = run_recipe_apply(recipe_id, file_path)
            except ValueError as error:
                raise CommandError("apply_unsupported", str(error)) from error
            implemented = after.status == "pass"
        else:
            before = run_recipe_check(recipe_id, file_path)
            after = before
            changed = False
            implemented = before.status == "pass"

        # If caller explicitly provided both base_commit and repaired_commit after committing,
        # re-check base_commit cleanly via git show/archive so before_status reflects base_commit!
        if base_commit and repaired_commit and not do_apply:
            with tempfile.TemporaryDirectory(prefix="regents-defend-base-") as tmp_base:
                base_root = Path(tmp_base)
                _extract_pinned_commit(target_dir, base_commit, base_root)
                before = run_recipe_check(recipe_id, base_root / clean_rel)
            with tempfile.TemporaryDirectory(prefix="regents-defend-repaired-") as tmp_rep:
                rep_root = Path(tmp_rep)
                _extract_pinned_commit(target_dir, repaired_commit, rep_root)
                after = run_recipe_check(recipe_id, rep_root / clean_rel)
                implemented = after.status == "pass"

        try:
            recorded = RecordedCheck(
                recipe_id=spec.recipe_id,
                target_repo=resolved_slug,
                target_file=clean_rel,
                base_commit=resolved_base.lower(),
                repaired_commit=repaired_commit.lower() if repaired_commit else None,
                check_kind=spec.check_kind,
                before_status=before.status,
                after_status=after.status,
                before_findings=before.findings,
                after_findings=after.findings,
                summary=after.summary if (do_apply or repaired_commit) else before.summary,
                observed_at=_utc_now(),
                cli_version=_cli_version(),
                recipe_version="1",
            )
            posture = PostureState(
                implemented=implemented,
                released=False,
                active=False,
                enforced=False,
                note=resolved_note,
            )
            record = build_repair_record(recorded_check=recorded, posture=posture)
        except ValueError as error:
            raise CommandError("record_validation_failed", str(error)) from error

        payload: dict[str, Any] = record.model_dump(mode="json")
        if out_path is not None:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

        steps: list[next_steps.Step] = []
        if out_path is not None:
            steps.append(
                next_steps.run(
                    ["regents", "defend", "preview", str(out_path)],
                    "Preview the scrubbed public repair record before any publication",
                )
            )
        if not do_apply and before.status == "fail" and spec.supports_apply:
            steps.append(
                next_steps.run(
                    [
                        "regents",
                        "defend",
                        "run",
                        "--target",
                        str(target_dir),
                        "--recipe",
                        recipe_id,
                        "--file",
                        clean_rel,
                        "--apply",
                    ],
                    "Apply the deterministic repair and verify the result",
                )
            )
        elif not do_apply and before.status == "fail":
            steps.append(
                next_steps.done(
                    "Audit findings detected; patch the target file, commit it, and re-run with "
                    "--base-commit and --repaired-commit to emit a reproducible Repair Record."
                )
            )
        elif do_apply and after.status == "pass":
            out_hint = out_path or "repair-record.json"
            steps.append(
                next_steps.done(
                    f"Repair applied to {clean_rel}. Commit the fix, then re-run "
                    f"`regents defend run --target {target_dir} --recipe {recipe_id} "
                    f"--file {clean_rel} --base-commit {resolved_base.lower()} "
                    f"--repaired-commit <NEW_HEAD_SHA> --out {out_hint}` "
                    "before running `regents defend reproduce`."
                )
            )
        else:
            steps.append(
                next_steps.done(
                    "Repair check complete; reproduce from pinned commits with "
                    "`regents defend reproduce`."
                )
            )

        dirty = _worktree_dirty(target_dir, clean_rel)
        output.emit(
            {
                "applied": changed,
                "worktree_dirty": dirty,
                "repair_record": payload,
                **({"written_to": str(out_path)} if out_path is not None else {}),
            },
            as_json=as_json,
            next_steps=steps,
            shown=[_render_record_panel(record, title="Repair Record (Recorded Check)")],
        )

    @group.command(
        "preview",
        help=(
            "Validate allowlist, leakage rules, and RFC 8785 JCS digest of a local Repair Record "
            "before optional sharing in a PR, security advisory, or Patchbay thread "
            "(local CLI workflow; there is no remote defend upload endpoint)."
        ),
    )
    @click.argument(
        "record_path",
        type=click.Path(exists=True, dir_okay=False, path_type=Path),
    )
    @click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
    def preview_cmd(record_path: Path, as_json: bool) -> None:
        record = _load_record(record_path)
        issues = record.verify_integrity()
        if issues:
            raise CommandError(
                "integrity_check_failed",
                "Repair record failed integrity or leakage audit: " + "; ".join(issues),
            )
        checks = [
            output.Check("Allowlisted schema", "pass", record.schema_version),
            output.Check(
                "Specified leakage audit",
                "pass",
                (
                    f"0 hits across {LEAKAGE_RULE_COUNT} specified leakage classes "
                    "(allowlist scan; not proof of absence of arbitrary secrets)"
                ),
            ),
            output.Check("Record digest (RFC 8785 JCS)", "pass", record.record_digest),
            output.Check(
                "Independent reproduction",
                "pass"
                if (
                    record.reproduction
                    and record.reproduction.matches_recorded_check
                    and record.reproduction.is_repair_effective
                )
                else "warn",
                (
                    (
                        f"reproduced by {record.reproduction.reproduced_by} "
                        "(clean environment; repair effective)"
                        if record.reproduction.is_repair_effective
                        else f"reproduced by {record.reproduction.reproduced_by}, "
                        "but repair is NOT effective (repaired commit still fails)"
                    )
                    if record.reproduction is not None
                    else "not yet independently reproduced"
                ),
            ),
        ]
        steps = [
            next_steps.done(
                "Preview verified. Sharing the scrubbed JSON record in a PR, advisory, or "
                "Patchbay thread is optional — keep detailed private evidence local."
            )
        ]
        output.emit(
            {
                "valid": True,
                "repair_record": record.model_dump(mode="json"),
            },
            as_json=as_json,
            next_steps=steps,
            shown=[
                _render_record_panel(record, title="Public Repair Record Preview"),
                output.checks(checks),
            ],
        )

    @group.command(
        "reproduce",
        help=(
            "Independently reproduce a Repair Record from pinned commits "
            "in a fresh clean directory."
        ),
    )
    @click.argument(
        "record_path",
        type=click.Path(exists=True, dir_okay=False, path_type=Path),
    )
    @click.option(
        "--repo",
        "repo_path",
        type=click.Path(exists=True, file_okay=False, path_type=Path),
        required=True,
        help=(
            "Local git repository (or clean clone) containing the pinned base and repaired commits."
        ),
    )
    @click.option(
        "--reproduced-by",
        type=str,
        default="independent-verifier",
        help="Short ASCII slug naming the reproducing agent/environment.",
    )
    @click.option(
        "--out",
        "out_path",
        type=click.Path(dir_okay=False, path_type=Path),
        default=None,
        help="Optional path to write the Repair Record with the attached reproduction receipt.",
    )
    @click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
    def reproduce_cmd(
        record_path: Path,
        repo_path: Path,
        reproduced_by: str,
        out_path: Path | None,
        as_json: bool,
    ) -> None:
        record = _load_record(record_path)
        issues = record.verify_integrity()
        if issues:
            raise CommandError(
                "integrity_check_failed",
                "Refusing to reproduce tampered or leaky record: " + "; ".join(issues),
            )
        chk = record.recorded_check
        if not chk.repaired_commit:
            raise UsageError(
                "Repair record has no repaired_commit pinned; commit the fix and pin "
                "repaired_commit first."
            )

        with (
            tempfile.TemporaryDirectory(prefix="regents-repro-base-") as tmp_base,
            tempfile.TemporaryDirectory(prefix="regents-repro-repaired-") as tmp_repaired,
        ):
            base_dir = Path(tmp_base)
            repaired_dir = Path(tmp_repaired)
            _extract_pinned_commit(repo_path, chk.base_commit, base_dir)
            _extract_pinned_commit(repo_path, chk.repaired_commit, repaired_dir)

            base_file = base_dir / chk.target_file
            repaired_file = repaired_dir / chk.target_file
            if not base_file.is_file() or not repaired_file.is_file():
                raise CommandError(
                    "target_missing_in_commit",
                    f"{chk.target_file} was not present in both pinned commits.",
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
            pinned_base_commit=chk.base_commit,
            pinned_repaired_commit=chk.repaired_commit,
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
        updated = build_repair_record(
            recorded_check=record.recorded_check,
            posture=record.posture,
            reproduction=receipt,
        )
        payload = updated.model_dump(mode="json")
        if out_path is not None:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

        if not matches_recorded:
            raise CommandError(
                "reproduction_mismatch",
                f"Clean-environment reproduction did not match recorded check "
                f"(observed base={base_outcome.status}, repaired={repaired_outcome.status}).",
            )

        summary_msg = (
            "Independent reproduction matched recorded check and confirmed an effective repair "
            "from pinned commits in a clean environment."
            if repair_effective
            else "Recorded check reproduced from pinned commits, but the repair is NOT effective "
            f"(repaired commit still fails with {repaired_outcome.findings} finding(s))."
        )
        steps = [next_steps.done(summary_msg)]
        output.emit(
            {
                "reproduced": True,
                "recorded_check_reproduced": True,
                "repair_effective": repair_effective,
                "exact_patch_reproduced": reapply_matches,
                "repair_record": payload,
                **({"written_to": str(out_path)} if out_path is not None else {}),
            },
            as_json=as_json,
            next_steps=steps,
            shown=[
                _render_record_panel(
                    updated,
                    title=(
                        "Independently Reproduced Repair Record"
                        if repair_effective
                        else "Reproduced Check (Repair Not Effective)"
                    ),
                )
            ],
        )

    return group
