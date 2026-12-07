"""`regents techtree orders create`: pack sanitized intake materials (<= 5 MiB .tar.gz)
and submit a Techtree Uplift Factory order with optional Runbook automation settings."""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import re
import struct
import tarfile
import zlib
from dataclasses import replace
from pathlib import Path
from typing import Any, Final

import click
from rich.console import RenderableType
from rich.panel import Panel
from rich.table import Table

from regents_cli import output, siwa
from regents_cli.errors import CommandError, UsageError
from regents_cli.http import Request, base_address, read_stdin, send
from regents_cli.next_steps import Step, run, run_piped
from regents_cli.site import DEFAULT_TIMEOUT_MS
from regents_techtree.commands.answers import BASE_URL, JSON
from regents_techtree.site import site_base

#: Matches Regents' & OrderBridge's 5 MiB intake archive cap and 25 MiB unpacked cap.
MAX_INTAKE_BYTES: Final = 5 * 1024 * 1024
MAX_UNPACKED_INTAKE_BYTES: Final = 25 * 1024 * 1024
MAX_ARCHIVE_ENTRIES: Final = 2_000
_SITE: Final = "regents"
_ORDERS_PATH: Final = "/api/v1/techtree/account/orders"
_SKILLS_PROMO_PATH: Final = "/api/v1/techtree/account/orders/skills-promo"
_LANES: Final = ("skills", "evals", "environments", "models", "forecasting", "model_climb")
_MODES: Final = ("supervised", "auto")
_GPUS: Final = ("auto", "L4", "G4", "A100", "H100")
_TRAIN_MODES: Final = ("sft", "rl")
_SKIP_NAMES: Final = frozenset(
    {".DS_Store", ".git", ".ssh", ".venv", "__MACOSX", "__pycache__", ".netrc"}
)
# Matches uplift-factory Job.Material: strip secrets & macOS metadata while keeping
# safe .env.example / .env.sample / .env.template fixtures for :environments repos.
_SECRET_RE: Final = re.compile(
    r"^(\._.*|\.env(\.(?!example$|sample$|template$).+|rc)?|id_(rsa|dsa|ecdsa|ed25519)|.*\.(pem|key|p12|pfx))$",
    re.I,
)


def pack_materials(path: Path) -> tuple[bytes, str, int]:
    """Pack a local directory or validate an existing .tar.gz into clean <= 5 MiB bytes
    (zero macOS `._*` AppleDouble entries, zero symlinks, zero path traversal)."""
    if path.is_symlink():
        raise UsageError("Materials path must be a directory or archive, not a symlink.")
    if path.is_file():
        with path.open("rb") as archive:
            raw = archive.read(MAX_INTAKE_BYTES + 1)
        _validate_existing_tgz(raw)
        return raw, hashlib.sha256(raw).hexdigest(), len(raw)

    if not path.is_dir():
        raise UsageError(f"Materials path does not exist: {path}")

    root = path.resolve()
    files: list[tuple[str, Path, int]] = []
    total_unpacked = 0
    for item in sorted(root.rglob("*")):
        rel = item.relative_to(root)
        if any(_should_skip(part) for part in rel.parts):
            continue
        if item.is_symlink():
            continue
        if item.is_file():
            if len(files) >= MAX_ARCHIVE_ENTRIES:
                raise UsageError(f"Materials folder holds more than {MAX_ARCHIVE_ENTRIES:,} files.")
            file_size = item.stat().st_size
            total_unpacked += file_size
            if total_unpacked > MAX_UNPACKED_INTAKE_BYTES:
                raise CommandError(
                    "materials_too_large",
                    f"Materials folder exceeds the 25 MiB ({MAX_UNPACKED_INTAKE_BYTES:,} byte) "
                    "unpacked safety limit.",
                )
            files.append((rel.as_posix(), item, file_size))

    if not files:
        raise UsageError(f"Materials folder contains no packable files: {path}")

    buf = io.BytesIO()
    with (
        gzip.GzipFile(filename="", mode="wb", fileobj=buf, compresslevel=6, mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tf,
    ):
        for rel_posix, full_path, size in files:
            info = tarfile.TarInfo(name=rel_posix)
            info.size = size
            info.mode = 0o644
            info.mtime = 0
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            with full_path.open("rb") as source:
                tf.addfile(info, source)

    raw = buf.getvalue()
    _validate_existing_tgz(raw)
    return raw, hashlib.sha256(raw).hexdigest(), len(raw)


def _should_skip(name: str) -> bool:
    return name in _SKIP_NAMES or bool(_SECRET_RE.match(name))


def gunzip_single_stream(raw: bytes, max_unpacked: int) -> bytes:
    """Strictly inflate a single gzip stream up to `max_unpacked` bytes, rejecting
    multi-member concatenated streams, trailing garbage, and gzip bombs.
    Matches `Regents.Techtree.Projects.Package.gunzip/2`."""
    if len(raw) < 18:
        raise UsageError("Archive is not a valid gzipped file or is truncated.")
    decomp = zlib.decompressobj(wbits=31)
    chunks: list[bytes] = []
    total = 0
    view = memoryview(raw)
    step = 65_536
    try:
        for offset in range(0, len(raw), step):
            chunk = decomp.decompress(view[offset : offset + step], max_unpacked - total + 1)
            total += len(chunk)
            if total > max_unpacked:
                raise CommandError(
                    "materials_too_large",
                    f"Archive unpacks past its {max_unpacked:,} byte safety limit.",
                )
            chunks.append(chunk)
            if decomp.eof:
                if decomp.unused_data or offset + step < len(raw):
                    raise UsageError(
                        "Archive has extra bytes or concatenated streams after its gzip stream."
                    )
                break
        if not decomp.eof:
            tail = decomp.flush(max_unpacked - total + 1)
            total += len(tail)
            if total > max_unpacked:
                raise CommandError(
                    "materials_too_large",
                    f"Archive unpacks past its {max_unpacked:,} byte safety limit.",
                )
            chunks.append(tail)
            if not decomp.eof:
                raise UsageError("Archive gzip stream is truncated.")
    except zlib.error as exc:
        raise UsageError(f"Archive is not a valid gzipped file: {exc}") from None

    tar_bytes = b"".join(chunks)
    expected_crc, expected_len = struct.unpack("<II", raw[-8:])
    if (zlib.crc32(tar_bytes) & 0xFFFFFFFF) != expected_crc or (
        len(tar_bytes) & 0xFFFFFFFF
    ) != expected_len:
        raise UsageError("Archive has extra bytes or a mismatched gzip CRC/length trailer.")
    return tar_bytes


def _normalize_tar_path(raw_name: str) -> str:
    return "/".join(part for part in raw_name.split("/") if part not in {"", "."})


def _validate_existing_tgz(raw: bytes) -> None:
    if not raw:
        raise UsageError("Materials archive is empty.")
    if len(raw) > MAX_INTAKE_BYTES:
        raise CommandError(
            "materials_too_large",
            "Materials archive exceeds the 5 MiB intake limit.",
        )
    tar_bytes = gunzip_single_stream(raw, MAX_UNPACKED_INTAKE_BYTES)
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tf:
            members = tf.getmembers()
            if len(members) > MAX_ARCHIVE_ENTRIES:
                raise UsageError(
                    f"Materials archive holds more than {MAX_ARCHIVE_ENTRIES:,} entries."
                )
            seen_paths: set[str] = set()
            has_files = False
            total_unpacked = 0
            for member in members:
                if member.issym() or member.islnk():
                    raise UsageError(
                        f"Materials archive contains a link ({member.name}), which is refused."
                    )
                if not (member.isfile() or member.isdir()):
                    raise UsageError(
                        f"Materials archive contains unsupported entry ({member.name}), "
                        "which is refused."
                    )
                if "\x00" in member.name or member.name.startswith("/") or "\\" in member.name:
                    raise UsageError(f"Materials archive contains unsafe path: {member.name}")
                name = _normalize_tar_path(member.name)
                if not name:
                    continue
                parts = name.split("/")
                if ".." in parts:
                    raise UsageError(f"Materials archive contains unsafe path: {member.name}")
                blocked = next((part for part in parts if _should_skip(part)), None)
                if blocked is not None:
                    raise UsageError(
                        "Materials archive contains sensitive or disallowed entry "
                        f"({member.name}); remove secrets, private keys, .git, "
                        "and macOS metadata before uploading."
                    )
                if name in seen_paths:
                    raise UsageError(f"Materials archive contains duplicate entry: {name}")
                seen_paths.add(name)
                if member.isfile():
                    has_files = True
                    total_unpacked += member.size
                    if total_unpacked > MAX_UNPACKED_INTAKE_BYTES:
                        raise CommandError(
                            "materials_too_large",
                            f"Materials archive unpacks past the 25 MiB "
                            f"({MAX_UNPACKED_INTAKE_BYTES:,} byte) safety limit.",
                        )
            if not has_files:
                raise UsageError("Materials archive contains no files.")
    except tarfile.TarError as exc:
        raise UsageError(f"Materials file is not a valid gzipped tar archive: {exc}") from None


def _render_order(order: dict[str, Any]) -> list[RenderableType]:
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="bold", no_wrap=True)
    grid.add_column(overflow="fold")
    grid.add_row("Order ID", str(order.get("id")))
    grid.add_row("Lane", str(order.get("lane")))
    grid.add_row("Title", str(order.get("title")))
    grid.add_row("Project slug", str(order.get("project_name") or "—"))
    grid.add_row("State", str(order.get("state")))
    runbook = order.get("runbook")
    if isinstance(runbook, dict):
        grid.add_row(
            "Runbook",
            f"mode={runbook.get('mode')} · auto_deliver={runbook.get('auto_deliver')} · "
            f"max_gpu_cents={runbook.get('max_gpu_cents')} · gpu={runbook.get('default_gpu')} · "
            f"training={runbook.get('default_training_mode')}",
        )
    materials = order.get("materials")
    if isinstance(materials, dict):
        grid.add_row(
            "Materials",
            f"{materials.get('size_bytes', 0):,} bytes · sha256:{materials.get('sha256')}",
        )
    return [
        Panel(
            grid,
            title="Techtree · Uplift Factory Order Created",
            title_align="left",
            border_style="cyan",
        )
    ]


def _prepared_request(base: str, req: Request, receipt: siwa.Receipt) -> dict[str, Any]:
    headers, message = siwa.prepare(req, receipt, base)
    return {
        "contract": siwa.contract_id(),
        "origin": base,
        "method": req.method,
        "path": req.target,
        "body": (req.content or b"").decode("utf-8"),
        "headers": headers,
        "message": message,
    }


def _send_signed_step(ready: dict[str, Any], command: list[str]) -> Step:
    piped = json.dumps({"request": ready, "signature": "<signature of message>"})
    return run_piped(
        piped,
        command,
        "Sign message with your wallet, replace <signature of message>, and send it.",
    )


def _signed_by_caller(base: str, req: Request, timeout_ms: int) -> Request:
    """Verify a `--phase prepare` envelope piped back with its external SIWA signature."""
    piped = read_stdin(timeout_ms)
    shape = (
        '{"request": …, "signature": …} '
        "(the request is --phase prepare's answer, less its next_steps)"
    )
    if not isinstance(piped, dict) or set(piped) != {"request", "signature"}:
        raise UsageError(f"stdin must hold {shape}.")
    given, signature = piped["request"], piped["signature"]
    keys = {"contract", "origin", "method", "path", "body", "headers", "message"}
    if (
        not isinstance(given, dict)
        or set(given) != keys
        or not isinstance(given["headers"], dict)
        or not isinstance(given["body"], str)
        or not isinstance(signature, str)
    ):
        raise UsageError(f"stdin must hold {shape}.")
    if given["contract"] != siwa.contract_id():
        raise UsageError(
            "This request was prepared under another signing contract than this regents signs "
            "with. Prepare it again with --phase prepare and sign the new message."
        )
    if (given["origin"], given["method"], given["path"]) != (base, req.method, req.target):
        raise UsageError("The prepared request is for another site, method or path.")
    expected_bytes = req.content
    if expected_bytes is None or given["body"].encode("utf-8") != expected_bytes:
        raise UsageError("The prepared body does not match this command's flags and materials.")
    headers, message = siwa.rebuild(req, given["headers"], base)
    if message != given["message"]:
        raise UsageError("The prepared message does not match its request.")
    return replace(req, headers=siwa.with_signature(headers, signature))


def _prepare_send_command(
    *,
    lane: str,
    title: str,
    success: str,
    project_name: str | None,
    materials: Path | None,
    company: str | None,
    contact_name: str | None,
    contact_email: str | None,
    adoption_workflow: str | None,
    adoption_setup: str | None,
    adoption_owner: str | None,
    adoption_target: str | None,
    adoption_failure_cost: str | None,
    adoption_blocker: str | None,
    mode: str,
    auto_deliver: bool,
    max_gpu_cents: int,
    gpu: str,
    learning_rate: float,
    training_mode: str,
    base_url: str | None,
    timeout_ms: int,
    as_json: bool,
) -> list[str]:
    return [
        "regents",
        "techtree",
        "orders",
        "create",
        "--lane",
        lane,
        "--title",
        title,
        "--success",
        success,
        *(["--project-name", project_name] if project_name else []),
        *(["--materials", str(materials)] if materials is not None else []),
        *(["--company", company] if company else []),
        *(["--contact-name", contact_name] if contact_name else []),
        *(["--contact-email", contact_email] if contact_email else []),
        *(["--adoption-workflow", adoption_workflow] if adoption_workflow else []),
        *(["--adoption-setup", adoption_setup] if adoption_setup else []),
        *(["--adoption-owner", adoption_owner] if adoption_owner else []),
        *(["--adoption-target", adoption_target] if adoption_target else []),
        *(["--adoption-failure-cost", adoption_failure_cost] if adoption_failure_cost else []),
        *(["--adoption-blocker", adoption_blocker] if adoption_blocker else []),
        "--mode",
        mode,
        "--auto-deliver" if auto_deliver else "--no-auto-deliver",
        "--max-gpu-cents",
        str(max_gpu_cents),
        "--gpu",
        gpu,
        "--learning-rate",
        str(learning_rate),
        "--training-mode",
        training_mode,
        *(["--base-url", base_url] if base_url else []),
        *(["--timeout-ms", str(timeout_ms)] if timeout_ms != DEFAULT_TIMEOUT_MS else []),
        "--phase",
        "send",
        *(["--json"] if as_json else []),
    ]


def create_order(
    lane: str,
    title: str,
    success: str,
    project_name: str | None,
    materials: Path | None,
    company: str | None,
    contact_name: str | None,
    contact_email: str | None,
    adoption_workflow: str | None,
    adoption_setup: str | None,
    adoption_owner: str | None,
    adoption_target: str | None,
    adoption_failure_cost: str | None,
    adoption_blocker: str | None,
    mode: str,
    auto_deliver: bool,
    max_gpu_cents: int,
    gpu: str,
    learning_rate: float,
    training_mode: str,
    phase: str | None,
    base_url: str | None,
    timeout_ms: int,
    as_json: bool,
) -> None:
    body: dict[str, Any] = {
        "lane": lane,
        "title": title,
        "success": success,
        "runbook": {
            "mode": mode,
            "auto_deliver": auto_deliver,
            "max_gpu_cents": max_gpu_cents,
            "default_gpu": gpu,
            "default_learning_rate": learning_rate,
            "default_training_mode": training_mode,
        },
    }
    if project_name:
        body["project_name"] = project_name
    if company:
        body["customer_company"] = company
    if contact_name:
        body["customer_contact_name"] = contact_name
    if contact_email:
        body["customer_contact_email"] = contact_email
    if adoption_workflow:
        body["adoption_workflow"] = adoption_workflow
    if adoption_setup:
        body["adoption_setup"] = adoption_setup
    if adoption_owner:
        body["adoption_owner"] = adoption_owner
    if adoption_target:
        body["adoption_target"] = adoption_target
    if adoption_failure_cost:
        body["adoption_failure_cost"] = adoption_failure_cost
    if adoption_blocker:
        body["adoption_blocker"] = adoption_blocker

    if materials is not None:
        raw, digest, _size = pack_materials(materials)
        body["material_archive_base64"] = base64.b64encode(raw).decode("ascii")
        body["material_archive_sha256"] = digest

    base = base_address(
        base_url,
        "TECHTREE_BASE_URL",
        site_base(None),
        fallback_env_var="REGENTS_BASE_URL",
    )
    req = Request("POST", _ORDERS_PATH, body=body)

    siwa.signs_for(_SITE, base, timeout_ms)
    if phase == "send":
        signed = _signed_by_caller(base, req, timeout_ms)
    else:
        receipt = siwa.current(_SITE, timeout_ms)
        if phase == "prepare":
            ready = _prepared_request(base, req, receipt)
            send_cmd = _prepare_send_command(
                lane=lane,
                title=title,
                success=success,
                project_name=project_name,
                materials=materials,
                company=company,
                contact_name=contact_name,
                contact_email=contact_email,
                adoption_workflow=adoption_workflow,
                adoption_setup=adoption_setup,
                adoption_owner=adoption_owner,
                adoption_target=adoption_target,
                adoption_failure_cost=adoption_failure_cost,
                adoption_blocker=adoption_blocker,
                mode=mode,
                auto_deliver=auto_deliver,
                max_gpu_cents=max_gpu_cents,
                gpu=gpu,
                learning_rate=learning_rate,
                training_mode=training_mode,
                base_url=base_url,
                timeout_ms=timeout_ms,
                as_json=as_json,
            )
            output.emit(
                ready,
                as_json=as_json,
                next_steps=[_send_signed_step(ready, send_cmd)],
            )
            return
        signed = replace(req, headers=siwa.sign(req, receipt, base))

    created = send(base, signed, max(timeout_ms, 60_000))
    if not isinstance(created, dict) or not created.get("id"):
        raise CommandError("invalid_response", "The site did not return the created order.")

    order_id = str(created["id"])
    shared = [*(["--base-url", base_url] if base_url else []), *(["--json"] if as_json else [])]
    steps: list[Step] = [
        run(
            [
                "regents",
                "call",
                "techtree_orders_show",
                "--scope",
                "techtree",
                "-a",
                f"id={order_id}",
                *shared,
            ],
            "Check the order's quote and delivery status.",
        ),
        run(
            ["regents", "call", "techtree_orders_list", "--scope", "techtree", *shared],
            "List all Techtree Uplift Factory orders.",
        ),
    ]
    shown = None if as_json else _render_order(created)
    output.emit(created, as_json=as_json, next_steps=steps, shown=shown)


def create_skills_promo(
    materials: Path | None,
    request_id: Any | None,
    phase: str | None,
    base_url: str | None,
    timeout_ms: int,
    as_json: bool,
) -> None:
    """Start an at-cost Skills promotion order from `--materials <PATH>` or JSON on stdin."""
    base = base_address(
        base_url,
        "TECHTREE_BASE_URL",
        site_base(None),
        fallback_env_var="REGENTS_BASE_URL",
    )
    siwa.signs_for(_SITE, base, timeout_ms)

    if phase == "send":
        signed = _signed_by_caller(base, Request("POST", _SKILLS_PROMO_PATH, body={}), timeout_ms)
    else:
        body: dict[str, Any]
        if materials is not None:
            raw, sha, _size = pack_materials(materials)
            body = {
                "material_archive_base64": base64.b64encode(raw).decode("ascii"),
                "material_archive_sha256": sha,
            }
            if request_id is not None:
                body["request_id"] = str(request_id)
        else:
            piped = read_stdin(timeout_ms)
            if not isinstance(piped, dict) or not isinstance(
                piped.get("material_archive_base64"), str
            ):
                raise UsageError(
                    "Pass --materials <DIR_OR_TAR_GZ> or pipe "
                    '{"material_archive_base64": "<b64>", '
                    '"material_archive_sha256": "<optional-64-hex>", '
                    '"request_id": "<optional-uuid>"} '
                    "on stdin."
                )
            unknown = sorted(
                set(piped) - {"material_archive_base64", "material_archive_sha256", "request_id"}
            )
            if unknown:
                raise UsageError(
                    "Skills promo stdin accepts ONLY material_archive_base64 and optional "
                    "material_archive_sha256 / request_id; "
                    f"unexpected: {', '.join(unknown)}."
                )
            body = dict(piped)
            if request_id is not None and "request_id" not in body:
                body["request_id"] = str(request_id)

        req = Request("POST", _SKILLS_PROMO_PATH, body=body)
        receipt = siwa.current(_SITE, timeout_ms)
        if phase == "prepare":
            ready = _prepared_request(base, req, receipt)
            shared = [
                *(["--base-url", base_url] if base_url else []),
                *(["--json"] if as_json else []),
            ]
            again = [
                "regents",
                "techtree",
                "orders",
                "create-skills-promo",
                "--phase",
                "send",
                *shared,
            ]
            output.emit(ready, as_json=as_json, next_steps=[_send_signed_step(ready, again)])
            return
        signed = replace(req, headers=siwa.sign(req, receipt, base))

    created = send(base, signed, max(timeout_ms, 60_000))
    if not isinstance(created, dict):
        raise CommandError("invalid_response", "The site did not return the created promo order.")

    raw_order = created.get("order")
    order_obj: dict[str, Any] = raw_order if isinstance(raw_order, dict) else created
    order_id = str(order_obj.get("id", ""))
    shared = [*(["--base-url", base_url] if base_url else []), *(["--json"] if as_json else [])]
    steps: list[Step] = []
    if order_id:
        steps.append(
            run(
                [
                    "regents",
                    "tools",
                    "--scope",
                    "techtree",
                    "--schema",
                    "techtree_orders_plan_adoption",
                ],
                "Save your pre-run adoption plan while the owner completes checkout on order_url.",
            )
        )
        steps.append(
            run(
                [
                    "regents",
                    "call",
                    "techtree_orders_show",
                    "--scope",
                    "techtree",
                    "-a",
                    f"id={order_id}",
                    *shared,
                ],
                "Check order payment and delivery status.",
            )
        )
    shown = None if as_json else _render_order(order_obj)
    output.emit(created, as_json=as_json, next_steps=steps, shown=shown)


ORDERS = click.Group(
    "orders",
    help=(
        "Pack and upload local <= 5 MiB .tar.gz archives for Techtree Uplift Factory orders "
        "(`create`, `create-skills-promo`). Automatically computes and sends "
        "`material_archive_sha256` with `--materials` (check size limits first with "
        "`POST /api/v1/techtree/upload-preflight`). For order inspection, adoption plans/reports, "
        "traces, payment, or cancellation, use live MCP via `regents tools --scope techtree` and "
        "`regents call techtree_orders_list|techtree_orders_show|techtree_orders_plan_adoption|"
        "techtree_orders_trace|techtree_orders_report_adoption|techtree_orders_cancel "
        "--scope techtree`."
    ),
    no_args_is_help=True,
)
ORDERS.add_command(
    click.Command(
        "create",
        callback=create_order,
        help="Submit a new Techtree Uplift Factory order with optional <= 5 MiB materials "
        "(directory packed cleanly in Python or verified .tar.gz; automatically attaches "
        "material_archive_sha256; preflight limits at POST /api/v1/techtree/upload-preflight) "
        "and Runbook policy.",
        params=[
            click.Option(
                ["--lane"],
                type=click.Choice(_LANES),
                metavar="LANE",
                required=True,
                help=f"Choose from {', '.join(_LANES)}.",
            ),
            click.Option(["--title"], required=True, help="Short order title (1-200 chars)."),
            click.Option(
                ["--success"],
                required=True,
                help="Measurable success statement (1-2000 chars).",
            ),
            click.Option(
                ["--project-name"],
                help="Optional lowercase-hyphenated project slug (at most 63 chars).",
            ),
            click.Option(
                ["--materials"],
                type=click.Path(exists=True, path_type=Path),
                help="Directory or .tar.gz archive of intake materials, including .csv and "
                ".parquet series (5 MiB compressed, 25 MiB unpacked, up to 2,000 entries).",
            ),
            click.Option(["--company"], help="Customer company name."),
            click.Option(["--contact-name"], help="Customer contact name."),
            click.Option(["--contact-email"], help="Customer contact email."),
            click.Option(
                ["--adoption-workflow"],
                help="Optional pre-run adoption plan: recurring workflow using the deliverable.",
            ),
            click.Option(
                ["--adoption-setup"],
                help="Optional pre-run adoption plan: agent harness, runtime, and model setup.",
            ),
            click.Option(
                ["--adoption-owner"],
                help="Optional pre-run adoption plan: person or team installing the result.",
            ),
            click.Option(
                ["--adoption-target"],
                help="Optional pre-run adoption plan: measurable bar needed before adopting.",
            ),
            click.Option(
                ["--adoption-failure-cost"],
                help="Optional pre-run adoption plan: cost or impact when this workflow fails.",
            ),
            click.Option(
                ["--adoption-blocker"],
                help="Optional pre-run adoption plan: known review or operational blocker.",
            ),
            click.Option(
                ["--mode"],
                type=click.Choice(_MODES),
                default="supervised",
                show_default=True,
                help="Factory Runbook automation mode.",
            ),
            click.Option(
                ["--auto-deliver/--no-auto-deliver"],
                default=False,
                show_default=True,
                help="Allow invariant-gated auto-delivery once the final report passes.",
            ),
            click.Option(
                ["--max-gpu-cents"],
                type=click.IntRange(0, 1_000_000),
                default=500,
                show_default=True,
                help="Maximum GPU spend cap in cents for auto-approval.",
            ),
            click.Option(
                ["--gpu"],
                type=click.Choice(_GPUS),
                default="auto",
                show_default=True,
                help="Preferred Colab GPU tier.",
            ),
            click.Option(
                ["--learning-rate"],
                type=click.FloatRange(min=1e-7, max=1.0),
                default=0.0002,
                show_default=True,
                help="Default learning rate for model training.",
            ),
            click.Option(
                ["--training-mode"],
                type=click.Choice(_TRAIN_MODES),
                default="sft",
                show_default=True,
                help="Default model training mode (sft or rl).",
            ),
            click.Option(
                ["--phase"],
                type=click.Choice(["prepare", "send"]),
                default=None,
                help=(
                    "For an external SIWA signer: --phase prepare prints the request and message "
                    'to personal_sign; --phase send reads {"request": ..., "signature": ...} '
                    "from stdin and sends it."
                ),
            ),
            BASE_URL,
            click.Option(
                ["--timeout-ms"],
                type=click.IntRange(1, 300_000),
                default=DEFAULT_TIMEOUT_MS,
                show_default=True,
                help="How long to wait for the answer.",
            ),
            JSON,
        ],
    )
)
ORDERS.add_command(
    click.Command(
        "create-skills-promo",
        callback=create_skills_promo,
        help=(
            "Start an at-cost Techtree Skills promotion order from a local Skill directory or "
            ".tar.gz (--materials PATH, which computes and attaches material_archive_sha256) or "
            "base64 JSON on stdin "
            '({"material_archive_base64": "...", "material_archive_sha256": "<optional-64-hex>", '
            '"request_id": "<optional-uuid>"}).\n\n'
            "Strict archive & case validation rules (preflight size/digest at "
            "POST /api/v1/techtree/upload-preflight):\n"
            "- Archive <= 5 MiB compressed (<= 6,990,508 base64 chars on HTTP/CLI; <= 500,000 "
            "chars over Hosted /mcp), root or single top-level directory, no symlinks, excluding "
            ".git, .env*, __MACOSX, and .DS_Store.\n"
            "- Must include SKILL.md and >= 3 cases/<id>.json files.\n"
            '- Each cases/<id>.json must contain ONLY {"prompt", "answer", "wrong"} with '
            "distinct prompts, trimmed answers (no leading/trailing whitespace), and "
            "wrong != answer.\n\n"
            "Same as the WebMCP tool techtree_orders_create_skills_promo on regents.sh. "
            "Card checkout completes on the returned order_url in the owner's browser."
        ),
        params=[
            click.Option(
                ["--materials"],
                type=click.Path(exists=True, path_type=Path),
                help="Local Skill directory (containing SKILL.md and cases/*.json) or .tar.gz "
                "archive to pack and upload automatically (alternative to piping base64 JSON on "
                "stdin).",
            ),
            click.Option(
                ["--request-id"],
                type=click.UUID,
                help="Optional client UUID for idempotent retries.",
            ),
            click.Option(
                ["--phase"],
                type=click.Choice(["prepare", "send"]),
                default=None,
                help=(
                    "For an external SIWA signer: --phase prepare prints the request and message "
                    'to personal_sign; --phase send reads {"request": ..., "signature": ...} '
                    "from stdin and sends it."
                ),
            ),
            BASE_URL,
            click.Option(
                ["--timeout-ms"],
                type=click.IntRange(1, 300_000),
                default=DEFAULT_TIMEOUT_MS,
                show_default=True,
                help="How long to wait for the answer.",
            ),
            JSON,
        ],
    )
)
