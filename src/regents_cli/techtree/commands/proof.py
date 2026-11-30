"""`regents techtree proof verify TARGET`: does this proof still hold together?

It reads, hashes and checks signatures; it writes nothing, contacts nothing and needs no
Techtree state, so a proof handed over on a memory stick checks on a machine that has never
run a Climb. A broken proof is a typed failure with the failed checks, not a printed warning.
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable, Sequence
from io import BufferedReader
from pathlib import Path
from typing import Any, Final, Literal

import click
from rich.console import RenderableType
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from regents_cli import output
from regents_cli.next_steps import done
from regents_cli.techtree import paths
from regents_cli.techtree.commands.answers import JSON, emit, warnings
from regents_cli.techtree.commands.publish import publication_service
from regents_cli.techtree.constants import PUBLICATION_SUBMISSION_SCHEMA_VERSION
from regents_cli.techtree.errors import NotFoundError, ValidationError, VerificationError
from regents_cli.techtree.identity.models import (
    VerificationMessage,
    VerificationResult,
    VerificationStatus,
)
from regents_cli.techtree.ids import validate_id
from regents_cli.techtree.models.base import JsonValue
from regents_cli.techtree.post_math import MAX_BYTES, PROOF_VERSION, verify_post_math
from regents_cli.techtree.post_math_reports import refuse
from regents_cli.techtree.presentation.sanitize import sanitize_label
from regents_cli.techtree.publication.downloaded import verify_downloaded_bundle
from regents_cli.techtree.publication.offer import publication_step
from regents_cli.techtree.receipts.bundle import (
    BUNDLE_MANIFEST_FILENAME,
    PROOF_BUNDLE_INVALID,
    proof_bundle_dir,
)
from regents_cli.techtree.receipts.verify import LocalProofVerifier

#: Nothing at that name to verify; distinct from a proof that exists and does not hold.
PROOF_TARGET_NOT_FOUND: Final = "proof_target_not_found"
_MARK: Final[dict[VerificationStatus, output.CheckStatus]] = {
    "passed": "pass",
    "warning": "warn",
    "failed": "fail",
}

type ProofTargetKind = Literal["bundle", "file", "report", "published"]


def verify(target: str, as_json: bool) -> None:
    runs_dir = paths.home().runs_dir
    path, kind = resolve_proof_target(target, runs_dir=runs_dir)
    if kind == "file":
        document = read_proof_file(path, allow_large_legacy=True)
        schema = document.get("schema_version")
        if schema == PROOF_VERSION or ("manifest" in document and "objects" in document):
            post_math = verify_post_math(document)
            post_math.update(target=target, kind="post_math")
            emit(
                post_math,
                as_json=as_json,
                shown=[_post_math_panel(post_math)],
                next_steps=[done("Offline verification is complete.")],
            )
            return
        if path.name == BUNDLE_MANIFEST_FILENAME:
            path, kind = path.parent, "bundle"
        elif schema == PUBLICATION_SUBMISSION_SCHEMA_VERSION:
            kind = "published"
        else:
            kind = "report"
    verifier = LocalProofVerifier()
    if kind == "published":
        result = verify_downloaded_bundle(path)
    elif kind == "report":
        result = verifier.verify_report(path)
    else:
        result = verifier.verify_bundle(path)
    if not result.verified:
        raise VerificationError(
            f"this local proof does not verify: {result.failures[0].detail}",
            code=PROOF_BUNDLE_INVALID,
            details={
                "target": target,
                "failed_checks": [message.id for message in result.failures],
                "codes": sorted({message.code for message in result.failures}),
            },
        )
    summary = verifier.explain(result)
    answer: dict[str, JsonValue] = {
        "target": target,
        "kind": kind,
        "verified": True,
        "summary": [message.model_dump(mode="json") for message in summary],
        "checks": [message.model_dump(mode="json") for message in result.messages],
    }
    if result.warnings:
        answer["warnings"] = warnings(result.warnings)
    # Offered only for a bundle of a run on this machine whose report says it may be published:
    # offering a command that would refuse is worse than offering nothing.
    run_id = _run_of(path, runs_dir) if kind == "bundle" else None
    steps = [done("The proof holds; nothing more to run.")]
    if run_id is not None and publication_service().publication_eligible(run_id):
        steps = [publication_step(run_id)]
    answer["report"] = _report(answer, summary, result)
    emit(answer, as_json=as_json, next_steps=steps, shown=_shown(answer, summary, result))


def resolve_proof_target(target: str, *, runs_dir: Path) -> tuple[Path, ProofTargetKind]:
    """Locate a proof directory, a standalone file, or the proof for a local run."""
    candidate = Path(target).expanduser()
    if candidate.is_dir():
        return candidate, "bundle"
    if candidate.is_file():
        return candidate, "file"
    missing = NotFoundError(
        f"there is no proof to verify for {target}: no such run, directory or file",
        code=PROOF_TARGET_NOT_FOUND,
        details={"target": target},
    )
    try:
        run_id = validate_id(target, "run")
    except ValidationError as error:
        raise missing from error
    directory = proof_bundle_dir(runs_dir / run_id)
    if directory.is_dir():
        return directory, "bundle"
    raise missing


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            key.encode("utf-8")
            refuse("document", f"Proof names {key} twice in one object.")
        obj[key] = value
    return obj


def _header_token(stream: BufferedReader) -> str:
    """Read punctuation or a short JSON string from the start of a large legacy proof."""
    while block := stream.peek(1):
        skipped = len(block) - len(block.lstrip(b" \t\r\n"))
        stream.read(skipped)
        if skipped < len(block):
            break
    first = stream.read(1)
    if first != b'"':
        return first.decode("ascii", errors="replace")
    # The longest recognized identifier, fully Unicode-escaped, fits in 256 bytes.
    token = bytearray(first)
    while len(token) <= 256:
        char = stream.read(1)
        if not char:
            break
        token.extend(char)
        if char == b'"':
            value: str = json.loads(token)
            return value
    return ""


def _large_legacy_file(stream: BufferedReader) -> bool:
    # Legacy reports and publications have disjoint first keys from Post-Math,
    # except schema_version, whose value identifies a publication.
    stream.seek(0)
    if _header_token(stream) != "{":
        return False
    first = _header_token(stream)
    if first == "schema_version":
        return (
            _header_token(stream) == ":"
            and _header_token(stream) == PUBLICATION_SUBMISSION_SCHEMA_VERSION
        )
    return first in ("files", "bundle_digest", "run_id", "payload", "payload_digest", "signature")


def _reject_constant(constant: str) -> Any:
    raise ValueError(f"unsupported JSON constant: {constant}")


def read_proof_file(path: Path, *, allow_large_legacy: bool = False) -> dict[str, Any]:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                refuse("document", "the proof file must be a regular file")
            stream = os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise
        with stream:
            raw = stream.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                if not allow_large_legacy or not _large_legacy_file(stream):
                    refuse("document", f"the proof is larger than {MAX_BYTES} bytes")
                stream.seek(0)
                raw = stream.read()
        document = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_keys,
            parse_constant=_reject_constant,
        )
    except OSError:
        refuse("document", "the proof file could not be read")
    except (ValueError, RecursionError):
        refuse("document", "Proof isn't valid JSON.")
    if not isinstance(document, dict):
        refuse("document", "Proof must be a JSON object.")
    if len(raw) > MAX_BYTES and (
        "manifest" in document or document.get("schema_version") == PROOF_VERSION
    ):
        refuse("document", f"the proof is larger than {MAX_BYTES} bytes")
    return document


def _post_math_panel(answer: dict[str, JsonValue]) -> Panel:
    summary = answer["summary"]
    assert isinstance(summary, dict)
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="bold")
    grid.add_column(overflow="fold")

    def row(label: str, value: JsonValue) -> None:
        grid.add_row(Text(label), Text(sanitize_label(str(value))))

    row("Report", answer["report_kind"])
    if "prover" in summary:
        row("Prover", summary["prover"])
    if "theorem_name" in summary:
        row("Theorem", summary["theorem_name"])
        row("Verdict", summary["claim_classification"])
        axioms = summary["axioms_used"]
        assert isinstance(axioms, list)
        row("Axioms", ", ".join(map(str, axioms)) or "None")
        row("Sorry count", summary["sorry_count"])
    elif "spec_module" in summary:
        row("Module", summary["spec_module"])
        row("Verdict", summary["verdict"])
        row("Model status", summary["model_status"])
        row("Distinct states", summary["distinct_states"])
        row("Max depth", summary["max_depth"])
        row(
            "Planted bugs caught",
            f"{summary['planted_bugs_caught']} of {summary['planted_bugs_total']}",
        )
        row("Conforming traces", f"{summary['traces_conforming']} of {summary['traces_total']}")
    else:
        row("Target", summary["target"])
        row("Verdict", summary["verdict"])
        row("Checks passed", f"{summary['passed_checks']} of {summary['total_checks']}")
    signer = Text(str(answer["signer_algorithm"]))
    if answer["post_quantum_signed"]:
        signer.append("  PQ", style="bold cyan")
    grid.add_row(Text("Signer"), signer)
    row("Attestation", answer["attestation"])
    return Panel(grid, title="Verified Post-Math proof", title_align="left", expand=False)


def _run_of(bundle: Path, runs_dir: Path) -> str | None:
    """The run a proof directory belongs to, read off the directory rather than the argument."""
    run_dir = bundle.parent
    if run_dir.parent.resolve() != runs_dir.resolve():
        return None
    try:
        return validate_id(run_dir.name, "run")
    except ValidationError:
        return None


# The headings a person reads a verification under. The envelope checks are the only ones
# whose sentence does not say what it was about, so the subject is read off the identifier.
_SIGNATURE_ASPECTS: Final = (
    ".payload_digest",
    ".signature",
    ".signature_key",
    ".signature_present",
)
_HEADINGS: Final[tuple[tuple[str, Callable[[str], bool]], ...]] = (
    (
        "Files and key present",
        lambda i: i.endswith(".present") or i.startswith("document.") or i == "bundle.public_key",
    ),
    (
        "Stored file digests",
        lambda i: i.startswith("artifact.") or i == "bundle.root_report_digest",
    ),
    (
        "Linkage and control",
        lambda i: i.startswith(("linkage.", "receipt_set.", "execution_record.")),
    ),
    ("Signatures", lambda i: i.endswith(_SIGNATURE_ASPECTS)),
    ("Aggregate recomputation", lambda i: i.startswith("aggregate.")),
    ("Publication", lambda i: i.startswith("publication.")),
    ("Proof grade conditions", lambda i: i.startswith("p1.")),
    ("Other checks", lambda _: True),
)


def _report(
    answer: dict[str, JsonValue], summary: Sequence[VerificationMessage], result: VerificationResult
) -> str:
    checks = result.messages
    lines = [
        *_opening(answer, checks),
        "",
        *(f"- **{message.status.upper()}** {message.detail}" for message in summary),
        "",
        _what_was_checked(checks),
        *(f"- {heading}: {_tally(group)}" for heading, group in _grouped(checks)),
        *_closing(result),
    ]
    return "\n".join(lines)


def _shown(
    answer: dict[str, JsonValue], summary: Sequence[VerificationMessage], result: VerificationResult
) -> list[RenderableType]:
    """The same report for a person at a terminal, its checks as check lists."""
    checks = result.messages
    closing = _closing(result)
    return [
        output.report("\n".join(_opening(answer, checks))),
        output.checks(
            output.Check(message.id.replace("_", " "), _MARK[message.status], message.detail)
            for message in summary
        ),
        output.report(_what_was_checked(checks)),
        output.checks(
            output.Check(heading, _MARK[_worst(group)], _tally(group))
            for heading, group in _grouped(checks)
        ),
        *([output.report("\n".join(closing))] if closing else []),
    ]


def _opening(answer: dict[str, JsonValue], checks: Sequence[VerificationMessage]) -> list[str]:
    return [
        f"This proof verifies: {len(checks)} checks, all from the stored bytes, with nothing "
        "fetched.",
        "",
        f"Proof: {answer['target']}",
    ]


def _what_was_checked(checks: Sequence[VerificationMessage]) -> str:
    return f"The checks, {len(checks)} in all"


def _closing(result: VerificationResult) -> list[str]:
    lines: list[str] = []
    if result.warnings:
        lines += ["", "Warnings", *(f"- {message.detail}" for message in result.warnings)]
    return lines


def _worst(checks: Sequence[VerificationMessage]) -> VerificationStatus:
    """How one heading came out as one word: a failure, else a warning, else passed."""
    statuses = {message.status for message in checks}
    if "failed" in statuses:
        return "failed"
    if "warning" in statuses:
        return "warning"
    return "passed"


def _grouped(
    checks: Sequence[VerificationMessage],
) -> list[tuple[str, list[VerificationMessage]]]:
    collected: dict[str, list[VerificationMessage]] = {heading: [] for heading, _ in _HEADINGS}
    for message in checks:
        for heading, belongs_here in _HEADINGS:
            if belongs_here(message.id):
                collected[heading].append(message)
                break
    return [(heading, group) for heading, group in collected.items() if group]


def _tally(checks: Sequence[VerificationMessage]) -> str:
    """How one heading came out: its one status, or passed over total with a warning count."""
    if len(checks) == 1:
        return checks[0].status
    passed = sum(1 for message in checks if message.status == "passed")
    warned = len(checks) - passed
    note = "" if not warned else (" (1 warning)" if warned == 1 else f" ({warned} warnings)")
    return f"{passed}/{len(checks)}{note}"


PROOF = click.Group("proof", help="Check proofs, offline, from the bytes they stored.")
PROOF.add_command(
    click.Command(
        "verify",
        callback=verify,
        params=[click.Argument(["target"], metavar="TARGET"), JSON],
        help="Check a proof: a run identifier, a proof bundle directory, a Result bundle "
        "downloaded from the run log, a signed uplift report, or a Post-Math proof JSON file.",
    )
)
