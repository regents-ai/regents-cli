"""Validate the report, its evidence references, and its attestation in a Post-Math proof."""

from __future__ import annotations

import re
from typing import Any, Never

from regents_cli.techtree.errors import VerificationError
from regents_cli.techtree.models.base import DIGEST_PATTERN, JsonValue
from regents_cli.techtree.receipts.bundle import PROOF_BUNDLE_INVALID

_FORMAL_FIELDS = {
    "claim_id",
    "theorem_name",
    "prover",
    "toolchain_pin",
    "source_artifact",
    "sorry_count",
    "axioms_used",
    "claim_classification",
    "limitations",
    "attestation",
}
_CONFORMANCE_FIELDS = {
    "target",
    "toolchain_pin",
    "evidence_artifacts",
    "checks",
    "verdict",
    "limitations",
    "attestation",
}
_STATE_FIELDS = {
    "prover",
    "everystate_version",
    "spec_module",
    "spec_sha256",
    "config_sha256",
    "model_status",
    "distinct_states",
    "max_depth",
    "invariants_checked",
    "broken_invariant",
    "planted_bug_checks",
    "trace_conformance",
    "verdict",
    "toolchain_pin",
    "evidence_artifacts",
    "limitations",
    "attestation",
}
_CHECK_CATEGORIES = (
    "tls_hybrid_pq",
    "middlebox_tolerance",
    "tls_downgrade",
    "siwa_hybrid_auth",
    "algorithm_expiry",
    "release_signature",
)


def refuse(check: str, message: str) -> Never:
    raise VerificationError(message, code=PROOF_BUNDLE_INVALID, details={"check": check})


def valid_digest(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(DIGEST_PATTERN, value) is not None


def _nonblank(value: object) -> bool:
    # Elixir String.trim uses Unicode White_Space. Python also strips U+001C to U+001F.
    return isinstance(value, str) and bool(
        value.strip(
            "\t\n\v\f\r \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
            "\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
        )
    )


def _nonnegative_integer(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _string_list(value: object) -> bool:
    return isinstance(value, list) and all(_nonblank(item) for item in value)


def _check_limits(spec: dict[str, Any]) -> None:
    if not _string_list(spec["limitations"]):
        refuse("report", "limitations must be a list of non-empty strings")


def _formal_report(spec: dict[str, Any]) -> dict[str, JsonValue]:
    if spec.keys() != _FORMAL_FIELDS:
        refuse("report", "FormalProofReport spec must contain exact required fields")
    if not _nonblank(spec["claim_id"]) or not _nonblank(spec["theorem_name"]):
        refuse("report", "claim_id and theorem_name must be non-empty strings")
    if spec["prover"] not in ("lean4", "rocq", "isabelle"):
        refuse("report", "prover must be one of: lean4, rocq, isabelle")
    if not valid_digest(spec["toolchain_pin"]) or not valid_digest(spec["source_artifact"]):
        refuse("report", "toolchain_pin and source_artifact must be valid sha256 digests")
    sorry_count = spec["sorry_count"]
    if not _nonnegative_integer(sorry_count):
        refuse("report", "sorry_count must be a non-negative integer")
    if sorry_count > 0:
        refuse(
            "report",
            f"FormalProofReport has sorry_count={sorry_count}; incomplete proofs cannot verify",
        )
    classification = spec["claim_classification"]
    if classification not in ("unconditional", "conditional"):
        refuse("report", "claim_classification must be unconditional or conditional")
    _check_limits(spec)
    axioms = spec["axioms_used"]
    if not isinstance(axioms, list):
        refuse("report", "axioms_used must be a list of axiom names")
    if not _string_list(axioms):
        refuse("report", "axioms_used must be a list of non-empty axiom names")
    if "sorryAx" in axioms:
        refuse("report", "proof depends on sorryAx; incomplete proofs cannot verify")
    custom = [
        axiom for axiom in axioms if axiom not in ("propext", "Classical.choice", "Quot.sound")
    ]
    if classification == "unconditional" and custom:
        refuse(
            "report",
            "claim_classification cannot be unconditional when non-standard axioms are used: "
            + ", ".join(custom),
        )
    if classification == "conditional" and not custom:
        refuse(
            "report",
            "claim_classification is conditional but no non-standard axioms were declared "
            "in axioms_used",
        )
    return {
        "claim_id": spec["claim_id"],
        "theorem_name": spec["theorem_name"],
        "prover": spec["prover"],
        "sorry_count": sorry_count,
        "claim_classification": classification,
        "axioms_used": axioms,
        "custom_axioms": custom,
        "unconditional?": classification == "unconditional",
        "limitations": spec["limitations"],
    }


def _check_evidence(spec: dict[str, Any]) -> None:
    evidence = spec["evidence_artifacts"]
    if not isinstance(evidence, list) or not evidence or not all(valid_digest(d) for d in evidence):
        refuse("report", "evidence_artifacts must be a non-empty list of sha256 digests")


def _check_conformance_metadata(spec: dict[str, Any]) -> None:
    if not valid_digest(spec["toolchain_pin"]):
        refuse("report", "toolchain_pin must be a valid sha256 digest")
    _check_evidence(spec)
    if spec["verdict"] not in ("pass", "fail", "warn"):
        refuse("report", "verdict must be one of: pass, fail, warn")
    _check_limits(spec)


def _conformance_report(spec: dict[str, Any]) -> dict[str, JsonValue]:
    if spec.keys() != _CONFORMANCE_FIELDS:
        refuse("report", "CryptoConformanceReport spec must contain exact required fields")
    if not _nonblank(spec["target"]):
        refuse("report", "target must be a non-empty string")
    _check_conformance_metadata(spec)
    checks = spec["checks"]
    if not isinstance(checks, list) or not checks:
        refuse("report", "checks must be a non-empty list of conformance vectors")
    for check in checks:
        if not (
            isinstance(check, dict)
            and check.keys() == {"id", "category", "expected", "observed", "passed"}
            and _nonblank(check["id"])
            and check["category"] in _CHECK_CATEGORIES
            and _nonblank(check["expected"])
            and _nonblank(check["observed"])
            and isinstance(check["passed"], bool)
        ):
            refuse(
                "report",
                "each conformance check must have id, category, expected, observed, and boolean "
                "passed",
            )
    failed_ids = [check["id"] for check in checks if not check["passed"]]
    if spec["verdict"] == "pass" and failed_ids:
        refuse("report", "verdict cannot be pass while one or more conformance checks failed")
    return {
        "target": spec["target"],
        "verdict": spec["verdict"],
        "total_checks": len(checks),
        "passed_checks": len(checks) - len(failed_ids),
        "failed_check_ids": failed_ids,
        "limitations": spec["limitations"],
    }


def _state_report(spec: dict[str, Any]) -> dict[str, JsonValue]:
    if spec.keys() != _STATE_FIELDS:
        refuse("report", "StateMachineConformanceReport spec must contain exact required fields")
    if spec["prover"] != "everystate":
        refuse("report", "StateMachineConformanceReport prover must be everystate")
    if not _nonblank(spec["everystate_version"]) or not _nonblank(spec["spec_module"]):
        refuse("report", "everystate_version and spec_module must be non-empty strings")
    if not all(
        valid_digest(spec[key]) for key in ("spec_sha256", "config_sha256", "toolchain_pin")
    ):
        refuse("report", "spec_sha256, config_sha256 and toolchain_pin must be sha256 digests")
    _check_evidence(spec)
    if spec["model_status"] not in ("ok", "invariant", "deadlock", "error"):
        refuse("report", "model_status must be ok, invariant, deadlock or error")
    if not _nonnegative_integer(spec["distinct_states"]) or not _nonnegative_integer(
        spec["max_depth"]
    ):
        refuse("report", "distinct_states and max_depth must be non-negative integers")
    if not _string_list(spec["invariants_checked"]) or not spec["invariants_checked"]:
        refuse("report", "invariants_checked must be a non-empty list of invariant names")
    broken_invariant = spec["broken_invariant"]
    if broken_invariant is not None and not _nonblank(broken_invariant):
        refuse("report", "broken_invariant must be null or a non-empty invariant name")
    planted = spec["planted_bug_checks"]
    if not isinstance(planted, list) or not all(
        isinstance(item, dict)
        and item.keys() == {"config", "expected_invariant", "caught"}
        and _nonblank(item["config"])
        and _nonblank(item["expected_invariant"])
        and isinstance(item["caught"], bool)
        for item in planted
    ):
        refuse(
            "report",
            "each planted bug check requires config, expected_invariant and boolean caught",
        )
    traces = spec["trace_conformance"]
    if not isinstance(traces, list) or not all(
        isinstance(item, dict)
        and item.keys() == {"trace", "trace_sha256", "conforms"}
        and _nonblank(item["trace"])
        and valid_digest(item["trace_sha256"])
        and isinstance(item["conforms"], bool)
        for item in traces
    ):
        refuse(
            "report",
            "each trace check requires trace, trace_sha256 and boolean conforms",
        )
    if spec["verdict"] not in ("pass", "fail", "warn"):
        refuse("report", "verdict must be pass, fail or warn")
    _check_limits(spec)
    caught = sum(item["caught"] for item in planted)
    conforming = sum(item["conforms"] for item in traces)
    if spec["verdict"] == "pass" and (
        spec["model_status"] != "ok"
        or broken_invariant is not None
        or spec["distinct_states"] < 1
        or caught != len(planted)
        or conforming != len(traces)
    ):
        refuse(
            "report",
            "pass requires a successful non-empty model run, every bug caught "
            "and every trace conforming",
        )
    return {
        "prover": spec["prover"],
        "spec_module": spec["spec_module"],
        "everystate_version": spec["everystate_version"],
        "model_status": spec["model_status"],
        "distinct_states": spec["distinct_states"],
        "max_depth": spec["max_depth"],
        "invariants_checked": spec["invariants_checked"],
        "broken_invariant": broken_invariant,
        "verdict": spec["verdict"],
        "planted_bugs_caught": caught,
        "planted_bugs_total": len(planted),
        "traces_conforming": conforming,
        "traces_total": len(traces),
        "limitations": spec["limitations"],
    }


def verify_report(
    report: dict[str, Any], objects: dict[str, dict[str, Any]]
) -> dict[str, JsonValue]:
    kind = report["kind"]
    spec = report["spec"]
    if kind == "FormalProofReport":
        summary = _formal_report(spec)
    elif kind == "CryptoConformanceReport":
        summary = _conformance_report(spec)
    else:
        summary = _state_report(spec)

    pin_kind = objects.get(spec["toolchain_pin"], {}).get("kind")
    if kind == "FormalProofReport":
        artifact_kind = objects.get(spec["source_artifact"], {}).get("kind")
        if pin_kind != "ToolchainPin" or artifact_kind != "VerificationArtifact":
            refuse(
                "references",
                "FormalProofReport must carry its toolchain_pin (ToolchainPin) and "
                "source_artifact (VerificationArtifact)",
            )
    elif pin_kind != "ToolchainPin" or any(
        objects.get(artifact, {}).get("kind") != "VerificationArtifact"
        for artifact in spec["evidence_artifacts"]
    ):
        refuse(
            "references",
            f"{kind} must carry its toolchain_pin (ToolchainPin) and every "
            "evidence_artifact (VerificationArtifact)",
        )
    if spec["attestation"] not in ("participant", "independent_reproducer"):
        refuse("attestation", "attestation must be participant or independent_reproducer")
    return summary
