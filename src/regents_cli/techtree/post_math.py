"""Offline verification of a signed Techtree Post-Math object graph."""

from __future__ import annotations

import base64
import json
from typing import Any, Final

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from regents_cli import pqc
from regents_cli.techtree.canonical import canonical_bytes, sha256_digest_bytes
from regents_cli.techtree.errors import ValidationError
from regents_cli.techtree.models.base import JsonValue
from regents_cli.techtree.post_math_reports import refuse, valid_digest, verify_report

PROOF_VERSION: Final = "techtree.post-math.proof.v1alpha1"
OBJECT_VERSION: Final = "techtree.post-math.v1alpha1"
MAX_BYTES: Final = 1_048_576
MAX_OBJECTS: Final = 64
STATE_REPORT: Final = "StateMachineConformanceReport"
REPORT_KINDS = ("FormalProofReport", "CryptoConformanceReport", STATE_REPORT)
HYBRID: Final = "hybrid_ed25519_mldsa65"
SIGNER_ERROR = (
    "signer must be local_ed25519 (ed25519), local_mldsa65 (mldsa65), "
    "or local_hybrid (hybrid_ed25519_mldsa65)"
)


def _object_index(document: dict[str, Any]) -> dict[str, dict[str, Any]]:
    entries = document["objects"]
    if not isinstance(entries, list) or len(entries) > MAX_OBJECTS:
        refuse("document", f"objects must be a list of at most {MAX_OBJECTS} objects")
    # Some standalone Everystate exports omit operational metadata throughout.
    # Keep the five-field object contract for all other bundles, including mixed shapes.
    fields = {"schema_version", "kind", "spec", "digest", "operational"}
    manifest = document["manifest"]
    payload = manifest.get("payload") if isinstance(manifest, dict) else None
    if (
        isinstance(payload, dict)
        and all(
            isinstance(obj, dict)
            and "operational" not in obj
            and obj.get("kind") in (STATE_REPORT, "ToolchainPin", "VerificationArtifact")
            for obj in entries
        )
        and any(
            obj.get("kind") == STATE_REPORT and obj.get("digest") == payload.get("report")
            for obj in entries
        )
    ):
        fields.remove("operational")
    objects: dict[str, dict[str, Any]] = {}
    for obj in entries:
        if not isinstance(obj, dict) or obj.keys() != fields:
            refuse(
                "objects",
                "every object must have exactly schema_version, kind, spec, operational and digest",
            )
        if obj["schema_version"] != OBJECT_VERSION:
            refuse("objects", f"every object must be of version {OBJECT_VERSION}")
        if obj["kind"] not in (*REPORT_KINDS, "ToolchainPin", "VerificationArtifact"):
            refuse(
                "objects",
                f"{json.dumps(obj['kind'], ensure_ascii=False)} is not a "
                "Post-Math Techtree object kind",
            )
        if not isinstance(obj["spec"], dict) or not isinstance(obj.get("operational", {}), dict):
            refuse("objects", "every object spec and operational field must be a JSON object")
        body = {field: obj[field] for field in ("schema_version", "kind", "spec")}
        digest = sha256_digest_bytes(canonical_bytes(body))
        if digest != obj["digest"]:
            refuse(
                "objects",
                f"{json.dumps(obj['digest'], ensure_ascii=False)} does not match "
                "the canonical RFC 8785 digest",
            )
        if digest in objects:
            refuse("objects", f"{digest} appears twice")
        objects[digest] = obj
    return objects


def _decode(value: object, length: int) -> bytes | None:
    if not isinstance(value, str) or len(value) != 4 * ((length + 2) // 3):
        return None
    try:
        raw = base64.b64decode(value, validate=True)
    except ValueError:
        return None
    return raw if len(raw) == length else None


def _public_keys(signer: Any) -> tuple[bytes, bytes]:
    if not isinstance(signer, dict) or not valid_digest(signer.get("key_id")):
        refuse("manifest", SIGNER_ERROR)
    fields = {"kind", "algorithm", "key_id"}
    ed: bytes | None = b""
    ml: bytes | None = b""
    match signer.get("kind"), signer.get("algorithm"):
        case "local_ed25519", "ed25519":
            fields.add("public_key")
            ed = _decode(signer.get("public_key"), 32)
        case "local_mldsa65", "mldsa65":
            fields.add("public_key")
            ml = _decode(signer.get("public_key"), pqc.PUBLIC_KEY_BYTES)
        case "local_hybrid", "hybrid_ed25519_mldsa65":
            fields.update(("ed25519_public_key", "mldsa65_public_key"))
            ed = _decode(signer.get("ed25519_public_key"), 32)
            ml = _decode(signer.get("mldsa65_public_key"), pqc.PUBLIC_KEY_BYTES)
        case _:
            refuse("manifest", SIGNER_ERROR)
    if fields != signer.keys() or ed is None or ml is None:
        refuse("manifest", SIGNER_ERROR)
    return ed, ml


def _verify_signature(manifest: dict[str, Any], ed: bytes, ml: bytes) -> None:
    signer = manifest["payload"]["signer"]
    algorithm = signer["algorithm"]
    key_id = signer["key_id"]
    sig = manifest["signature"]
    hybrid = algorithm == HYBRID
    ed_field = "ed25519_signature" if hybrid else "signature"
    ml_field = "mldsa65_signature" if hybrid else "signature"
    if not (
        isinstance(sig, dict)
        and sig.get("algorithm") == algorithm
        and sig.get("key_id") == key_id
        and (not ed or isinstance(sig.get(ed_field), str))
        and (not ml or isinstance(sig.get(ml_field), str))
    ):
        if hybrid:
            refuse(
                "signature",
                "hybrid signature must include algorithm, key_id, "
                "ed25519_signature, and mldsa65_signature",
            )
        refuse("signature", f"signature must match {{algorithm: {algorithm}, key_id, signature}}")
    if sha256_digest_bytes(ed + ml) != key_id:
        refuse("signature", "signer key_id does not match the digest of its public key bytes")

    message = manifest["payload_digest"].encode("utf-8")
    failure = (
        "hybrid signature failed; both Ed25519 and ML-DSA-65 signatures must verify"
        if hybrid
        else f"{'Ed25519' if ed else 'ML-DSA-65'} signature does not verify under signer public key"
    )
    try:
        if ed:
            ed_sig = _decode(sig[ed_field], 64)
            if ed_sig is None:
                refuse("signature", failure)
            Ed25519PublicKey.from_public_bytes(ed).verify(ed_sig, message)
        if ml:
            ml_sig = _decode(sig[ml_field], pqc.SIGNATURE_BYTES)
            if ml_sig is None or not pqc.verify_mldsa65(message, ml_sig, ml):
                refuse("signature", failure)
    except (InvalidSignature, ValueError):
        refuse("signature", failure)
    except UnsupportedAlgorithm:
        refuse("signature", f"runtime does not support {algorithm} verification")


def verify_post_math(document: dict[str, Any]) -> dict[str, JsonValue]:
    try:
        canonical = canonical_bytes(document)
    except (ValidationError, RecursionError, UnicodeError):
        refuse("document", "the document contains a value JSON cannot canonicalize")
    if len(canonical) > MAX_BYTES:
        refuse("document", f"the proof is larger than {MAX_BYTES} bytes")
    if document.keys() != {"schema_version", "manifest", "objects"}:
        refuse("document", "a proof has exactly schema_version, manifest and objects")
    if document["schema_version"] != PROOF_VERSION:
        refuse("document", f"this verifier reads proofs of version {PROOF_VERSION}")
    objects = _object_index(document)
    manifest = document["manifest"]
    if not isinstance(manifest, dict) or manifest.keys() != {
        "payload",
        "payload_digest",
        "signature",
    }:
        refuse("manifest", "the manifest must have exactly payload, payload_digest and signature")
    payload = manifest["payload"]
    if not isinstance(payload, dict) or payload.keys() != {
        "schema_version",
        "report",
        "objects",
        "signer",
    }:
        refuse(
            "manifest",
            "the manifest payload must have exactly schema_version, report, objects and signer",
        )
    if payload["schema_version"] != PROOF_VERSION:
        refuse("manifest", f"the manifest must be of version {PROOF_VERSION}")
    listed = payload["objects"]
    if not (
        isinstance(listed, list)
        and listed
        and all(valid_digest(item) for item in listed)
        and listed == sorted(set(listed))
    ):
        refuse("manifest", "the manifest must list every object digest once, sorted")
    signer = payload["signer"]
    ed, ml = _public_keys(signer)
    if sha256_digest_bytes(canonical_bytes(payload)) != manifest["payload_digest"]:
        refuse("manifest", "payload_digest does not match the canonical payload digest")
    _verify_signature(manifest, ed, ml)
    if sorted(objects) != listed:
        refuse("carried", "carried objects do not match the manifest object digest list")
    report_digest = payload["report"]
    report = objects.get(report_digest) if isinstance(report_digest, str) else None
    if report is None or report["kind"] not in REPORT_KINDS:
        refuse(
            "report",
            "manifest report must name a FormalProofReport, CryptoConformanceReport "
            "or StateMachineConformanceReport carried in objects",
        )
    summary = verify_report(report, objects)
    return {
        "verified": True,
        "schema_version": PROOF_VERSION,
        "report_kind": report["kind"],
        "report_digest": report["digest"],
        "signer_algorithm": signer["algorithm"],
        "signer_key_id": signer["key_id"],
        "post_quantum_signed": bool(ml),
        "attestation": report["spec"]["attestation"],
        "request_digest": sha256_digest_bytes(canonical),
        "summary": summary,
        "checks": [
            "document",
            "objects",
            "manifest",
            "signature",
            "carried",
            "report",
            "references",
            "attestation",
        ],
    }
