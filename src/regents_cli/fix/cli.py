"""Click command `regents fix`: unified single-command security repair workflow."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, cast

import click
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from regents_cli import next_steps, output
from regents_cli.defend.cli import _render_record_panel
from regents_cli.defend.recipes import RECIPES
from regents_cli.defend.record import LEAKAGE_RULE_COUNT, RepairRecord
from regents_cli.errors import EXIT_CANCELLED, EXIT_FAILED, CommandError, UsageError
from regents_cli.fix.orchestrator import (
    DEFAULT_CLOAK_INCOGNITO_URL,
    FIX_SCHEMA_VERSION,
    CloakIncognitoState,
    FixPlan,
    ShareResult,
    ShareTarget,
    build_suite_reveal,
    check_cloak_incognito,
    format_repair_record_for_envelope,
    resolve_repo_slug,
    stage_clean_room_reproduce,
    stage_commit_and_record,
    stage_discover,
    stage_plan,
    stage_share_record,
    validate_git_repo,
    write_repair_record,
)
from regents_cli.site import DEFAULT_TIMEOUT_MS, resolve_origin


def _is_interactive(*, as_json: bool) -> bool:
    return (not as_json) and sys.stdin.isatty() and sys.stdout.isatty()


def _render_diff_text(unified_diff: str) -> Text:
    rendered = Text()
    for line in unified_diff.splitlines(keepends=True):
        if line.startswith(("+++", "---")):
            rendered.append(line, style="bold")
        elif line.startswith("+"):
            rendered.append(line, style="green")
        elif line.startswith("-"):
            rendered.append(line, style="red")
        elif line.startswith("@@"):
            rendered.append(line, style="cyan")
        else:
            rendered.append(line)
    return rendered


def _render_plan_panel(plan: FixPlan) -> Panel:
    table = Table.grid(padding=(0, 2))
    table.add_column(style="bold", no_wrap=True)
    table.add_column(overflow="fold")
    table.add_row("Target file", plan.target_file)
    table.add_row("Recipe", plan.recipe_id)
    table.add_row("Findings", f"{plan.before_findings} ({plan.before_summary})")
    table.add_row("Commit message", plan.commit_message)
    table.add_row("Diff", _render_diff_text(plan.unified_diff))
    return Panel(table, title="Gate 1 — Review Local Diff & Commit", border_style="yellow")


def _render_share_preview_panel(record: RepairRecord) -> Panel:
    body = json.dumps(record.model_dump(mode="json"), indent=2)
    header = (
        f"Allowlisted regents.repair-record.v1 payload "
        f"(0/{LEAKAGE_RULE_COUNT} specified leakage hits):\n\n"
    )
    return Panel(
        Text(header + body),
        title="Gate 2 — Optional Scrubbed Receipt Sharing",
        border_style="magenta",
    )


def _render_reveal_panel(reveal: dict[str, str]) -> Panel:
    table = Table.grid(padding=(0, 2))
    table.add_column(style="bold cyan", no_wrap=True)
    table.add_column(overflow="fold")
    table.add_row("Patchbay", reveal["patchbay"])
    table.add_row("Defend", reveal["defend"])
    table.add_row("Techtree", reveal["techtree"])
    return Panel(table, title="Patchbay -> Defend -> Techtree", border_style="green")


def _build_approval_command(
    *,
    target_dir: Path,
    plan: FixPlan,
    domain: str | None,
    lockfile: str | None,
    commit_message: str | None,
    offline_only: bool,
    require_cloak_incognito: bool,
    cloak_incognito_url: str,
    out_dir: Path | None,
    as_json: bool,
) -> list[str]:
    cmd = [
        "regents",
        "fix",
        "--target",
        str(target_dir),
        "--recipe",
        plan.recipe_id,
        "--file",
        plan.target_file,
    ]
    if domain:
        cmd.extend(["--domain", domain])
    if lockfile:
        cmd.extend(["--lockfile", lockfile])
    if commit_message:
        cmd.extend(["--commit-message", commit_message])
    if offline_only:
        cmd.append("--offline-only")
    if require_cloak_incognito:
        cmd.append("--require-cloak-incognito")
    if cloak_incognito_url != DEFAULT_CLOAK_INCOGNITO_URL:
        cmd.extend(["--cloak-incognito-url", cloak_incognito_url])
    if out_dir is not None:
        cmd.extend(["--out", str(out_dir)])
    cmd.append("--approve-local")
    if as_json:
        cmd.append("--json")
    return cmd


def _boundaries_payload(
    cloak_incognito: CloakIncognitoState,
    *,
    patchbay_used: bool,
    siwa_auth_used: bool,
) -> dict[str, Any]:
    return {
        "defend_offline_egress_bytes": 0,
        "cloak_incognito_detected": cloak_incognito.detected,
        "cloak_incognito_url": cloak_incognito.url,
        "patchbay_discovery_used": patchbay_used,
        "siwa_auth_used": siwa_auth_used,
    }


def _plan_payload(plan: FixPlan) -> dict[str, Any]:
    return {
        "recipe_id": plan.recipe_id,
        "target_file": plan.target_file,
        "before_findings": plan.before_findings,
        "unified_diff": plan.unified_diff,
    }


def fix_command() -> click.Command:
    recipe_choices = sorted(RECIPES.keys())

    @click.command(
        "fix",
        help=(
            "Find a security or PQC issue in a local git repo, review the exact unified diff "
            "(Gate 1), apply & commit deterministically, reproduce cleanly from pinned commits "
            "via git archive with zero egress, and optionally share the scrubbed "
            "regents.repair-record.v1 receipt (Gate 2)."
        ),
    )
    @click.option(
        "--target",
        "target_dir",
        type=click.Path(exists=True, file_okay=False, path_type=Path),
        default=Path("."),
        show_default=True,
        help="Authorized local git repository root.",
    )
    @click.option(
        "--domain",
        type=str,
        default=None,
        help="Optional public hostname to probe via anonymous Patchbay crypto diagnostics.",
    )
    @click.option(
        "--lockfile",
        type=str,
        default=None,
        help="Optional repo-relative dependency manifest sent to anonymous Patchbay diagnostics.",
    )
    @click.option(
        "--recipe",
        "recipe_id",
        metavar="RECIPE",
        type=click.Choice(recipe_choices),
        default=None,
        help="Explicitly pin one defense recipe instead of auto-matching.",
    )
    @click.option(
        "--file",
        "rel_file",
        type=str,
        default=None,
        help="Explicitly pin one repo-relative target file.",
    )
    @click.option(
        "--commit-message",
        type=str,
        default=None,
        help="Commit message used after Gate 1 approval.",
    )
    @click.option(
        "--approve-local",
        is_flag=True,
        default=False,
        help="Gate 1 approval: apply the deterministic patch, commit locally, and reproduce.",
    )
    @click.option(
        "--approve-share",
        type=click.Choice(["none", "patchbay", "techtree", "both"]),
        default="none",
        show_default=True,
        help="Gate 2 approval: keep local-only (none) or share scrubbed receipt via SIWA.",
    )
    @click.option(
        "--offline-only",
        is_flag=True,
        default=False,
        help="Skip all Patchbay discovery and run strictly offline with zero network egress.",
    )
    @click.option(
        "--require-cloak-incognito",
        is_flag=True,
        default=False,
        help=(
            "Fail closed unless agent env routes through Cloak Incognito and /v1/models "
            "responds 200."
        ),
    )
    @click.option(
        "--cloak-incognito-url",
        type=str,
        default=DEFAULT_CLOAK_INCOGNITO_URL,
        show_default=True,
        help="Local Cloak Incognito base URL checked by --require-cloak-incognito.",
    )
    @click.option(
        "--out",
        "out_dir",
        type=click.Path(file_okay=False, path_type=Path),
        default=None,
        help="Optional artifact directory where scrubbed repair-record.json is written.",
    )
    @click.option(
        "--repo-slug",
        type=str,
        default=None,
        help="Optional public owner/repo identifier (inferred from git origin when omitted).",
    )
    @click.option(
        "--base-url",
        type=str,
        default=None,
        help="Override Regents origin for optional discovery/sharing (also REGENTS_BASE_URL).",
    )
    @click.option(
        "--timeout-ms",
        type=click.IntRange(1, 300_000),
        default=DEFAULT_TIMEOUT_MS,
        show_default=True,
        help="Network timeout in milliseconds for optional Patchbay/Cloak Incognito/SIWA requests.",
    )
    @click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
    @click.pass_context
    def cmd(
        ctx: click.Context,
        target_dir: Path,
        domain: str | None,
        lockfile: str | None,
        recipe_id: str | None,
        rel_file: str | None,
        commit_message: str | None,
        approve_local: bool,
        approve_share: str,
        offline_only: bool,
        require_cloak_incognito: bool,
        cloak_incognito_url: str,
        out_dir: Path | None,
        repo_slug: str | None,
        base_url: str | None,
        timeout_ms: int,
        as_json: bool,
    ) -> None:
        share_choice = cast(ShareTarget, approve_share)
        if offline_only and share_choice != "none":
            raise UsageError("--approve-share cannot be combined with --offline-only.")

        # Pre-flight guards: git repository validity + Cloak Incognito boundary check.
        validate_git_repo(target_dir)
        cloak_incognito = check_cloak_incognito(
            cloak_incognito_url,
            require_cloak_incognito=require_cloak_incognito,
            timeout_ms=timeout_ms,
        )
        site_origin = resolve_origin(base_url) if not offline_only else ""

        # Stage 1: DISCOVER
        discovery = stage_discover(
            target_dir,
            site_origin=site_origin,
            domain=domain,
            lockfile=lockfile,
            explicit_recipe=recipe_id,
            explicit_file=rel_file,
            offline_only=offline_only,
            timeout_ms=timeout_ms,
        )

        # Stage 2: PLAN
        plan = stage_plan(
            target_dir,
            discovery,
            explicit_recipe=recipe_id,
            explicit_file=rel_file,
            commit_message=commit_message,
        )
        if plan is None:
            envelope: dict[str, Any] = {
                "schema_version": FIX_SCHEMA_VERSION,
                "status": "no_findings",
                "boundaries": _boundaries_payload(
                    cloak_incognito,
                    patchbay_used=discovery.patchbay_used,
                    siwa_auth_used=False,
                ),
                "plan": None,
                "gates": {
                    "gate_1_local_apply": {
                        "approved": False,
                        "base_commit": None,
                        "repaired_commit": None,
                    },
                    "gate_2_share": {"approved": False, "target": "none"},
                },
                "repair_record": None,
                "warnings": discovery.warnings,
            }
            output.emit(
                envelope,
                as_json=as_json,
                next_steps=[
                    next_steps.done(
                        "No actionable security findings detected in target repository."
                    )
                ],
            )
            return

        # Stage 3: GATE_1_LOCAL_APPLY
        interactive = _is_interactive(as_json=as_json)
        if not approve_local:
            if interactive:
                output.show(_render_plan_panel(plan))
                confirmed = click.confirm(
                    "Apply this deterministic patch and commit locally?",
                    default=False,
                )
                if not confirmed:
                    raise CommandError(
                        "gate_1_declined",
                        "Gate 1 declined; repository was left untouched.",
                        exit_code=EXIT_CANCELLED,
                    )
            else:
                approval_cmd = _build_approval_command(
                    target_dir=target_dir,
                    plan=plan,
                    domain=domain,
                    lockfile=lockfile,
                    commit_message=commit_message,
                    offline_only=offline_only,
                    require_cloak_incognito=require_cloak_incognito,
                    cloak_incognito_url=cloak_incognito_url,
                    out_dir=out_dir,
                    as_json=as_json,
                )
                halt_payload: dict[str, Any] = {
                    "schema_version": FIX_SCHEMA_VERSION,
                    "status": "awaiting_gate_1_local_approval",
                    "boundaries": _boundaries_payload(
                        cloak_incognito,
                        patchbay_used=discovery.patchbay_used,
                        siwa_auth_used=False,
                    ),
                    "plan": _plan_payload(plan),
                    "gates": {
                        "gate_1_local_apply": {
                            "approved": False,
                            "base_commit": None,
                            "repaired_commit": None,
                        },
                        "gate_2_share": {"approved": False, "target": "none"},
                    },
                    "repair_record": None,
                    "warnings": discovery.warnings,
                }
                output.emit(
                    halt_payload,
                    as_json=as_json,
                    next_steps=[
                        next_steps.run(
                            approval_cmd,
                            "Review the unified diff and run with --approve-local to apply, "
                            "commit, and reproduce in a clean room.",
                        )
                    ],
                    shown=[_render_plan_panel(plan)],
                )
                return

        # Stage 4: COMMIT_AND_RECORD
        resolved_slug = resolve_repo_slug(target_dir, repo_slug)
        commit_result = stage_commit_and_record(
            target_dir,
            plan,
            repo_slug=resolved_slug,
        )

        # Stage 5: CLEAN_ROOM_REPRODUCE
        repro = stage_clean_room_reproduce(target_dir, commit_result)
        if not repro.ok or repro.record is None:
            fail_envelope: dict[str, Any] = {
                "schema_version": FIX_SCHEMA_VERSION,
                "status": "reproduction_failed",
                "boundaries": _boundaries_payload(
                    cloak_incognito,
                    patchbay_used=discovery.patchbay_used,
                    siwa_auth_used=False,
                ),
                "plan": _plan_payload(plan),
                "gates": {
                    "gate_1_local_apply": {
                        "approved": True,
                        "base_commit": commit_result.base_commit,
                        "repaired_commit": commit_result.repaired_commit,
                    },
                    "gate_2_share": {
                        "approved": False,
                        "target": "none",
                        "blocked": True,
                    },
                },
                "repair_record": (
                    format_repair_record_for_envelope(repro.record)
                    if repro.record is not None
                    else None
                ),
                "leakage_audit": {
                    "hits": len(repro.leakage_hits),
                    "rules_checked": LEAKAGE_RULE_COUNT,
                },
                "error": {
                    "code": repro.failure_code or "reproduction_failed",
                    "message": repro.failure_message or "Clean-room reproduction failed.",
                },
                "warnings": discovery.warnings,
            }
            output.emit(
                fail_envelope,
                as_json=as_json,
                next_steps=[
                    next_steps.human(
                        "Inspect the local commit and clean-room failure; Gate 2 sharing was "
                        "hard-blocked."
                    )
                ],
            )
            ctx.exit(EXIT_FAILED)

        verified_record = repro.record

        # Stage 6: GATE_2_OPTIONAL_SHARE
        written_to: Path | None = None
        if out_dir is not None:
            written_to = write_repair_record(out_dir, verified_record)

        chosen_share: ShareTarget = share_choice
        if chosen_share == "none" and interactive and not offline_only:
            output.show(_render_share_preview_panel(verified_record))
            chosen_share = cast(
                ShareTarget,
                click.prompt(
                    "Share scrubbed receipt externally? [none/patchbay/techtree/both]",
                    type=click.Choice(["none", "patchbay", "techtree", "both"]),
                    default="none",
                    show_choices=False,
                ),
            )

        if chosen_share != "none":
            share_result = stage_share_record(
                verified_record,
                target=chosen_share,
                site_origin=site_origin,
                timeout_ms=timeout_ms,
                local_commit=commit_result.repaired_commit,
                written_to=written_to,
            )
        else:
            share_result = ShareResult(
                approved=False,
                target="none",
                siwa_auth_used=False,
            )

        reveal = build_suite_reveal(
            recipe_id=plan.recipe_id,
            patchbay_used=discovery.patchbay_used,
            share_target=share_result.target,
            leakage_hits=len(repro.leakage_hits),
        )

        gate_2_payload: dict[str, Any] = {
            "approved": share_result.approved,
            "target": share_result.target,
        }
        if share_result.receipts:
            gate_2_payload["receipts"] = share_result.receipts

        completed_payload: dict[str, Any] = {
            "schema_version": FIX_SCHEMA_VERSION,
            "status": "completed",
            "boundaries": _boundaries_payload(
                cloak_incognito,
                patchbay_used=discovery.patchbay_used,
                siwa_auth_used=share_result.siwa_auth_used,
            ),
            "plan": _plan_payload(plan),
            "gates": {
                "gate_1_local_apply": {
                    "approved": True,
                    "base_commit": commit_result.base_commit,
                    "repaired_commit": commit_result.repaired_commit,
                },
                "gate_2_share": gate_2_payload,
            },
            "repair_record": format_repair_record_for_envelope(verified_record),
            "leakage_audit": {
                "hits": len(repro.leakage_hits),
                "rules_checked": LEAKAGE_RULE_COUNT,
            },
            "suite_reveal": reveal,
            "warnings": discovery.warnings,
            **({"written_to": str(written_to)} if written_to is not None else {}),
        }

        steps: list[next_steps.Step] = []
        if written_to is not None:
            steps.append(
                next_steps.run(
                    ["regents", "defend", "preview", str(written_to)],
                    "Audit the written scrubbed Repair Record locally at any time.",
                )
            )
        steps.append(
            next_steps.done(
                f"Repaired {plan.target_file} in commit {commit_result.repaired_commit[:12]} "
                "and verified clean-room reproduction (live enforcement still requires deploy)."
            )
        )

        output.emit(
            completed_payload,
            as_json=as_json,
            next_steps=steps,
            shown=[
                _render_record_panel(
                    verified_record,
                    title="Completed Fix & Clean-Room Reproduction",
                ),
                _render_reveal_panel(reveal),
            ],
        )

    return cmd
