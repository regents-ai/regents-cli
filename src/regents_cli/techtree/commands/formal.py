"""Sign a browser-exported Post-Math report with persistent local keys."""

from __future__ import annotations

import base64
import errno
import json
import os
import secrets
import stat
from contextlib import suppress
from pathlib import Path
from typing import Any

import click
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from regents_cli import pqc
from regents_cli.next_steps import run
from regents_cli.techtree.canonical import canonical_bytes, sha256_digest_bytes
from regents_cli.techtree.commands.answers import JSON, emit
from regents_cli.techtree.commands.proof import read_proof_file
from regents_cli.techtree.errors import ValidationError
from regents_cli.techtree.fs import _make_private_directory, atomic_write_bytes
from regents_cli.techtree.models.base import JsonValue
from regents_cli.techtree.post_math import (
    HYBRID,
    MAX_BYTES,
    MAX_OBJECTS,
    OBJECT_VERSION,
    PROOF_VERSION,
    REPORT_KINDS,
    verify_post_math,
)
from regents_cli.techtree.post_math_reports import refuse, verify_report
from regents_cli.techtree.presentation.sanitize import sanitize_label

FORMAL = click.Group("formal", help="Sign, submit, and browse formal verification reports.")


def _referenced_digests(report: dict[str, Any]) -> set[str]:
    spec = report["spec"]
    referenced: set[str] = {report["digest"], spec["toolchain_pin"]}
    if report["kind"] == "FormalProofReport":
        referenced.add(spec["source_artifact"])
    else:
        referenced.update(spec["evidence_artifacts"])
    return referenced


def _draft_objects(draft: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    if "kind" in draft:
        if draft["kind"] not in REPORT_KINDS:
            refuse("report", "a browser draft must be a Post-Math report")
        metadata = draft.get("operational", {})
        if not isinstance(metadata, dict):
            refuse("objects", "the report's operational field must be an object")
        supporting = metadata.get("supporting_objects")
        if not isinstance(supporting, list):
            refuse("objects", "a browser draft must carry operational.supporting_objects")
        entries = [draft, *supporting]
    else:
        if draft.keys() - {"schema_version", "objects"}:
            refuse("document", "a bundled draft may contain only schema_version and objects")
        carried = draft.get("objects")
        if not isinstance(carried, list):
            refuse("objects", "a bundled draft must contain a list of objects")
        entries = carried
        if draft.get("schema_version", PROOF_VERSION) != PROOF_VERSION:
            refuse("document", f"a bundled draft must be of version {PROOF_VERSION}")

    if len(entries) > MAX_OBJECTS:
        refuse("objects", f"a proof may contain at most {MAX_OBJECTS} objects")
    indexed: dict[str, dict[str, Any]] = {}
    reports = []
    for entry in entries:
        if not isinstance(entry, dict) or not {"kind", "spec"} <= entry.keys():
            refuse("objects", "each object needs a kind and spec")
        if entry.keys() - {"kind", "spec", "schema_version", "operational", "digest"}:
            refuse("objects", "unexpected field on a Post-Math object")
        kind = entry["kind"]
        if kind not in (*REPORT_KINDS, "ToolchainPin", "VerificationArtifact"):
            refuse("objects", "unsupported Post-Math object kind")
        operational = entry.get("operational", {})
        if not isinstance(operational, dict) or not isinstance(entry["spec"], dict):
            refuse("objects", "spec and operational must be objects")
        if entry.get("schema_version", OBJECT_VERSION) != OBJECT_VERSION:
            refuse("objects", f"each object must be of version {OBJECT_VERSION}")
        body = {"schema_version": OBJECT_VERSION, "kind": kind, "spec": entry["spec"]}
        if kind in REPORT_KINDS:
            operational = {k: v for k, v in operational.items() if k != "supporting_objects"}
        try:
            digest = sha256_digest_bytes(canonical_bytes(body))
            if "digest" in entry and entry["digest"] != digest:
                refuse(
                    "objects", "draft object digest does not match its canonical RFC 8785 digest"
                )
            constructed = dict(body, digest=digest, operational=operational)
            canonical_bytes(constructed)
        except (ValidationError, RecursionError, UnicodeError):
            refuse("document", "the draft contains a value JSON cannot canonicalize")
        if digest in indexed:
            refuse("objects", f"{digest} appears twice")
        indexed[digest] = constructed
        if kind in REPORT_KINDS:
            reports.append(constructed)
    if len(reports) != 1:
        refuse("report", "a draft must contain exactly one report")
    report = reports[0]
    verify_report(report, indexed)
    if set(indexed) != _referenced_digests(report):
        refuse("objects", "draft contains objects not referenced by the report")
    return [indexed[digest] for digest in sorted(indexed)], report["digest"]


def _seed(dir_fd: int, key_dir: Path, name: str) -> bytes:
    """Link a fully written private seed into place once, including on concurrent first use."""
    path = key_dir / name
    try:
        os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        tmp_name = f".{name}.{secrets.token_hex(8)}.tmp"
        tmp_fd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=dir_fd,
        )
        try:
            with os.fdopen(tmp_fd, "wb") as pending:
                pending.write(secrets.token_bytes(32))
                pending.flush()
                os.fsync(pending.fileno())
            with suppress(FileExistsError):
                os.link(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            with suppress(OSError):
                os.fsync(dir_fd)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(tmp_name, dir_fd=dir_fd)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValidationError(f"{path} must be an owner-only regular key file") from error
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValidationError(f"{path} must be an owner-only regular key file")
        stream = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with stream:
        seed = stream.read(33)
    if len(seed) != 32:
        raise ValidationError(f"{path} does not contain a 32-byte signing seed")
    return seed


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _open_private_key_dir(key_dir: Path) -> int:
    if key_dir.is_symlink():
        raise ValidationError("select an owner-only (0700) signing key directory")
    if not key_dir.exists():
        _make_private_directory(key_dir)
    try:
        dir_fd = os.open(key_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as error:
        raise ValidationError("select an owner-only (0700) signing key directory") from error
    try:
        info = os.fstat(dir_fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValidationError("select an owner-only (0700) signing key directory")
    except BaseException:
        os.close(dir_fd)
        raise
    return dir_fd


def _manifest(
    key_dir: Path, algorithm: str, report: str, objects: list[dict[str, Any]]
) -> dict[str, Any]:
    hybrid = algorithm == "hybrid"
    if algorithm != "ed25519":
        # Verify ML-DSA-65 runtime support before touching key_dir or writing seed files.
        MLDSA65PrivateKey.from_seed_bytes(b"\x00" * pqc.PRIVATE_SEED_BYTES)
    dir_fd = _open_private_key_dir(key_dir)
    try:
        ed = (
            None
            if algorithm == "mldsa65"
            else Ed25519PrivateKey.from_private_bytes(_seed(dir_fd, key_dir, "ed25519.seed"))
        )
        ml = (
            None
            if algorithm == "ed25519"
            else MLDSA65PrivateKey.from_seed_bytes(_seed(dir_fd, key_dir, "mldsa65.seed"))
        )
    finally:
        os.close(dir_fd)
    ed_public = ed.public_key().public_bytes_raw() if ed else b""
    ml_public = ml.public_key().public_bytes_raw() if ml else b""
    signature = {
        "algorithm": HYBRID if hybrid else algorithm,
        "key_id": sha256_digest_bytes(ed_public + ml_public),
    }
    signer = {**signature, "kind": f"local_{algorithm}"}
    if ed:
        signer["ed25519_public_key" if hybrid else "public_key"] = _b64(ed_public)
    if ml:
        signer["mldsa65_public_key" if hybrid else "public_key"] = _b64(ml_public)
    payload: dict[str, Any] = {
        "schema_version": PROOF_VERSION,
        "report": report,
        "objects": [obj["digest"] for obj in objects],
        "signer": signer,
    }
    digest = sha256_digest_bytes(canonical_bytes(payload))
    message = digest.encode("utf-8")
    if ed:
        signature["ed25519_signature" if hybrid else "signature"] = _b64(ed.sign(message))
    if ml:
        ml_sig = ml.sign(message)
        if len(ml_sig) != pqc.SIGNATURE_BYTES:
            raise ValidationError("ML-DSA-65 runtime produced an unexpected signature length")
        signature["mldsa65_signature" if hybrid else "signature"] = _b64(ml_sig)
    return {"payload": payload, "payload_digest": digest, "signature": signature}


def sign(draft: Path, out: Path | None, algorithm: str, key_dir: Path, as_json: bool) -> None:
    draft = draft.expanduser()
    if out is not None and out == Path("-"):
        raise ValidationError("select a file path rather than '-' for --out")
    out = out.expanduser() if out is not None else draft.with_suffix(".proof.json")
    key_dir = key_dir.expanduser()
    try:
        if not draft.is_file():
            raise ValidationError("select a regular JSON file for the draft")
        if out.exists() and out.samefile(draft):
            raise ValidationError("select an output path separate from the draft")
        objects, report = _draft_objects(read_proof_file(draft))
        if out.parent.resolve() == key_dir.resolve() and out.name.casefold() in {
            "ed25519.seed",
            "mldsa65.seed",
        }:
            raise ValidationError("select an output path separate from the signing keys")
        bundle = {
            "schema_version": PROOF_VERSION,
            "manifest": _manifest(key_dir, algorithm, report, objects),
            "objects": objects,
        }
        verified = verify_post_math(bundle)
        raw = json.dumps(
            bundle, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode()
        if len(raw) > MAX_BYTES:
            refuse("document", f"the signed proof is larger than {MAX_BYTES} bytes")
        atomic_write_bytes(out, raw)
    except OSError as error:
        raise ValidationError(f"could not sign the draft: {error}") from error
    except (RecursionError, UnicodeError):
        refuse("document", "the draft contains a value JSON cannot canonicalize")
    except UnsupportedAlgorithm as error:
        raise ValidationError(f"this runtime does not support {algorithm} signing") from error

    step = run(
        ("regents", "techtree", "formal", "submit", "--file", str(out)),
        "Submit the verified proof to the registry.",
    )
    answer: dict[str, JsonValue] = {
        key: verified[key]
        for key in (
            "report_kind",
            "report_digest",
            "signer_algorithm",
            "signer_key_id",
            "post_quantum_signed",
            "summary",
        )
    }
    answer.update(signed=True, out=str(out), next_command=step.command)
    summary = answer["summary"]
    assert isinstance(summary, dict)
    grid = Table.grid(padding=(0, 2))
    grid.add_row("Report", Text(str(answer["report_kind"])))
    for field, label in (
        ("spec_module", "Module"),
        ("target", "Target"),
        ("theorem_name", "Theorem"),
    ):
        if field in summary:
            grid.add_row(label, Text(sanitize_label(str(summary[field]))))
    signer = Text(str(answer["signer_algorithm"]))
    if answer["post_quantum_signed"]:
        signer.append("  PQ", style="bold cyan")
    grid.add_row("Signer", signer)
    grid.add_row("Output", Text(sanitize_label(str(out))))
    emit(
        answer,
        as_json=as_json,
        shown=[Panel(grid, title="Signed Post-Math proof", expand=False)],
        next_steps=[step],
    )


FORMAL.add_command(
    click.Command(
        "sign",
        callback=sign,
        help="Sign a Post-Math draft (up to 1,048,576 bytes) and save the verified proof "
        "for registry submission.",
        params=[
            click.Argument(
                ["draft"],
                type=click.Path(exists=True, dir_okay=False, readable=True, path_type=Path),
            ),
            click.Option(
                ["--out"],
                type=click.Path(dir_okay=False, path_type=Path),
                help="Write the proof here (default: <draft_stem>.proof.json beside the draft).",
            ),
            click.Option(
                ["--algorithm"],
                type=click.Choice(["hybrid", "mldsa65", "ed25519"]),
                default="hybrid",
                show_default=True,
                help="Signing algorithm.",
            ),
            click.Option(
                ["--key-dir"],
                type=click.Path(file_okay=False, path_type=Path),
                default="~/.regents/techtree/formal-keys",
                show_default=True,
                help="Keep and reuse local signing keys here.",
            ),
            JSON,
        ],
    )
)
