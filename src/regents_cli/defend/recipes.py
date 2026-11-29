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


@dataclass(frozen=True)
class RecipeSpec:
    """Public metadata describing one defense recipe."""

    recipe_id: str
    title: str
    check_kind: str
    summary: str
    supports_apply: bool = True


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
    effective_user: str | None
    recommended_user: str | None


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
    # Track raw stage boundaries (0-indexed inclusive line bounds).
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


def check_container_nonroot_runtime(dockerfile_text: str) -> CheckOutcome:
    """Check whether the final runtime stage of a Dockerfile runs as a non-root user."""
    stages = _parse_dockerfile_stages(dockerfile_text)
    if not stages:
        return CheckOutcome(
            status="fail",
            findings=1,
            summary="No FROM stage found in Dockerfile.",
            effective_user=None,
            recommended_user=None,
        )
    final = stages[-1]
    if final.allow_root_annotated:
        return CheckOutcome(
            status="pass",
            findings=0,
            summary="Final runtime stage carries an explicit defend:allow-root justification.",
            effective_user=final.effective_user or "root",
            recommended_user=None,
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
            recommended_user=None,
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
    """Insert a canonical non-root USER directive into the final runtime stage if missing.

    Returns `(updated_text, changed, user_name)`.
    """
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

    # Insert immediately before the first runtime declaration (EXPOSE/HEALTHCHECK/ENTRYPOINT/CMD)
    # in the final stage, or at the end of the final stage if none exist.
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


def run_recipe_check(recipe_id: str, file_path: Path) -> CheckOutcome:
    """Run the named defense recipe check on `file_path`."""
    if recipe_id not in RECIPES:
        raise ValueError(f"Unknown defense recipe: {recipe_id}")
    text = file_path.read_text(encoding="utf-8")
    if recipe_id == "container-nonroot-runtime":
        return check_container_nonroot_runtime(text)
    raise ValueError(f"Unsupported recipe: {recipe_id}")


def run_recipe_apply(recipe_id: str, file_path: Path) -> tuple[CheckOutcome, CheckOutcome, bool]:
    """Inspect, optionally apply the deterministic repair, and re-verify `file_path`."""
    if recipe_id not in RECIPES:
        raise ValueError(f"Unknown defense recipe: {recipe_id}")
    original = file_path.read_text(encoding="utf-8")
    if recipe_id == "container-nonroot-runtime":
        before = check_container_nonroot_runtime(original)
        updated, changed, _user = apply_container_nonroot_runtime(original)
        if changed:
            file_path.write_text(updated, encoding="utf-8")
        after = check_container_nonroot_runtime(updated)
        return before, after, changed
    raise ValueError(f"Unsupported recipe: {recipe_id}")
