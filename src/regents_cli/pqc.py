"""SIWA v3 Stage 3 native FIPS 204 `ML-DSA-65` key management and hybrid RFC 9421 signing.

Uses `cryptography>=50.0.2` (`cryptography.hazmat.primitives.asymmetric.mldsa`) natively —
zero external C extensions or liboqs dependencies.

Local key material is kept in `<SIWA_AGENT_HOME>/pq_key.json` (`0o600`), completely
separate from the classical v2 `key.json` so existing v2 sign-in stays untouched.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.mldsa import (
    MLDSA65PrivateKey,
    MLDSA65PublicKey,
)

from regents_cli import siwa
from regents_cli.errors import EXIT_AUTH, CommandError, UsageError
from regents_cli.http import Request, data_with

ALGORITHM = "mldsa65"
PUBLIC_KEY_BYTES = 1952
PRIVATE_SEED_BYTES = 32
SIGNATURE_BYTES = 3309
ENROLLMENT_DOMAIN_PREFIX = "siwa-v3-enroll\n"
PQ_KEY_ID_HEADER = "x-siwa-pq-key-id"
CLASSICAL_LABEL = "sig1"
PQ_LABEL = "sig2"
CLASSICAL_ALG = "evm-eip191"

Policy = Literal["hybrid_both", "pq_only"]


@dataclass(frozen=True)
class PqKey:
    """Local FIPS 204 ML-DSA-65 keypair stored alongside the agent's classical wallet key."""

    algorithm: str
    pq_key_id: str
    public_key: bytes
    private_seed: bytes
    created_at: str

    @property
    def public_key_b64(self) -> str:
        return base64.b64encode(self.public_key).decode("ascii")


def pq_key_file() -> Path:
    """Where the local ML-DSA-65 keypair lives (`<SIWA_AGENT_HOME>/pq_key.json`)."""
    return siwa.key_file().parent / "pq_key.json"


def runtime_supported() -> bool:
    """True when this Python `cryptography` build supports native FIPS 204 ML-DSA-65."""
    try:
        priv = MLDSA65PrivateKey.generate()
        pub = priv.public_key()
        sig = priv.sign(b"siwa-v3-self-check")
        pub.verify(sig, b"siwa-v3-self-check")
        return len(sig) == SIGNATURE_BYTES
    except Exception:
        return False


def pq_key_id(public_key: bytes) -> str:
    """Derive canonical `pq_key_id` (`mldsa65:<lowercase_sha256_hex>`), matching Elixir Stage 1."""
    if len(public_key) != PUBLIC_KEY_BYTES:
        raise ValueError(
            f"ML-DSA-65 public key must be {PUBLIC_KEY_BYTES} bytes, got {len(public_key)}"
        )
    digest = hashlib.sha256(public_key).hexdigest()
    return f"{ALGORITHM}:{digest}"


def generate_pq_keypair() -> PqKey:
    """Generate a fresh FIPS 204 ML-DSA-65 keypair in memory (32-byte seed + 1,952-byte pubkey)."""
    priv_obj = MLDSA65PrivateKey.generate()
    pub_obj = priv_obj.public_key()
    pub_raw = pub_obj.public_bytes_raw()
    seed_raw = priv_obj.private_bytes_raw()
    if len(pub_raw) != PUBLIC_KEY_BYTES or len(seed_raw) != PRIVATE_SEED_BYTES:
        raise RuntimeError("Unexpected ML-DSA-65 key length from cryptography backend.")
    now = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return PqKey(
        algorithm=ALGORITHM,
        pq_key_id=pq_key_id(pub_raw),
        public_key=pub_raw,
        private_seed=seed_raw,
        created_at=now,
    )


generate_mldsa65_keypair = generate_pq_keypair


def save_pq_key(key: PqKey, path: Path | None = None) -> Path:
    """Persist `key` atomically with `0o600` owner-only permissions."""
    target = path or pq_key_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "algorithm": key.algorithm,
        "pq_key_id": key.pq_key_id,
        "public_key": base64.b64encode(key.public_key).decode("ascii"),
        "private_seed": base64.b64encode(key.private_seed).decode("ascii"),
        "created_at": key.created_at,
    }
    raw = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    tmp = target.with_name(f".{target.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, raw)
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, target)
    return target


def load_pq_key(path: Path | None = None) -> PqKey | None:
    """Load the local ML-DSA-65 keypair, returning None when absent."""
    target = path or pq_key_file()
    if not target.exists():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("algorithm") != ALGORITHM:
            raise ValueError("unsupported algorithm")
        pub_raw = base64.b64decode(str(data["public_key"]), validate=True)
        seed_raw = base64.b64decode(str(data["private_seed"]), validate=True)
        expected_id = pq_key_id(pub_raw)
        if data.get("pq_key_id") != expected_id or len(seed_raw) != PRIVATE_SEED_BYTES:
            raise ValueError("corrupted pq_key.json")
        derived_pub = MLDSA65PrivateKey.from_seed_bytes(seed_raw).public_key().public_bytes_raw()
        if derived_pub != pub_raw:
            raise ValueError("public_key does not match private_seed")
        return PqKey(
            algorithm=ALGORITHM,
            pq_key_id=expected_id,
            public_key=pub_raw,
            private_seed=seed_raw,
            created_at=str(data.get("created_at", "")),
        )
    except Exception as exc:
        raise CommandError(
            "pq_key_unreadable",
            f"Could not read local post-quantum key file {target}: {exc}",
            exit_code=EXIT_AUTH,
        ) from None


def ensure_pq_key(path: Path | None = None) -> tuple[PqKey, bool]:
    """Load the existing ML-DSA-65 keypair or generate and persist a new one."""
    existing = load_pq_key(path)
    if existing is not None:
        return existing, False
    created = generate_pq_keypair()
    save_pq_key(created, path)
    return created, True


def sign_mldsa65(message: bytes, private_seed: bytes) -> bytes:
    """Sign raw `message` bytes with a raw 32-byte FIPS 204 ML-DSA-65 private seed."""
    if len(private_seed) != PRIVATE_SEED_BYTES:
        raise ValueError("ML-DSA-65 private seed must be 32 raw bytes.")
    priv_obj = MLDSA65PrivateKey.from_seed_bytes(private_seed)
    sig = priv_obj.sign(message)
    if len(sig) != SIGNATURE_BYTES:
        raise RuntimeError(f"Expected {SIGNATURE_BYTES}-byte ML-DSA-65 signature, got {len(sig)}.")
    return sig


def verify_mldsa65(message: bytes, signature: bytes, public_key: bytes) -> bool:
    """Verify a raw 3,309-byte ML-DSA-65 signature over `message`. Fails closed."""
    if len(public_key) != PUBLIC_KEY_BYTES or len(signature) != SIGNATURE_BYTES:
        return False
    try:
        pub_obj = MLDSA65PublicKey.from_public_bytes(public_key)
        pub_obj.verify(signature, message)
        return True
    except (InvalidSignature, ValueError):
        return False


def sign_enrollment(challenge_message: str, private_seed: bytes) -> bytes:
    """Sign a SIWA v3 domain-separated enrollment challenge (`"siwa-v3-enroll\\n" + message`)."""
    payload = (ENROLLMENT_DOMAIN_PREFIX + challenge_message).encode("utf-8")
    return sign_mldsa65(payload, private_seed)


def sign_hybrid_request(
    request: Request,
    *,
    authority: str,
    receipt: str,
    wallet_address: str,
    chain_id: int,
    key_id: str,
    pq_key: PqKey,
    policy: Policy = "hybrid_both",
    ecc_sign: Callable[[str], str] | None = None,
    created: int | None = None,
    expires: int | None = None,
    nonce: str | None = None,
) -> dict[str, str]:
    """Produce RFC 9421 SIWA v3 signed headers matching Elixir `Siwa.HybridRequestAuth`.

    For `policy == "hybrid_both"`, emits BOTH `sig1` (classical `evm-eip191` EIP-191) and
    `sig2` (FIPS 204 `mldsa65`) over the same covered components (including `x-siwa-pq-key-id`),
    with each signature label carrying its own `keyid` and `alg` parameter.
    """
    rules = siwa.contract()
    now = int(time.time()) if created is None else created
    exp = now + int(rules["lifetime_seconds"]) if expires is None else expires
    req_nonce = f"sig-nonce-{secrets.token_hex(16)}" if nonce is None else nonce

    values: dict[str, str | int] = {
        "method": request.method.lower(),
        "path": request.target,
        "authority": authority,
        "receipt": receipt,
        "key_id": key_id,
        "created": now,
        "expires": exp,
        "nonce": req_nonce,
        "wallet_address": wallet_address,
        "chain_id": chain_id,
        "pq_key_id": pq_key.pq_key_id,
    }

    components: list[tuple[str, str]] = [
        (str(c["name"]), str(c["from"])) for c in rules["components"]
    ]
    components.append((PQ_KEY_ID_HEADER, "pq_key_id"))

    covered: list[tuple[str, str]] = [(name, str(values[src])) for name, src in components]
    if request.content is not None and len(request.content) > 0:
        body_rule = rules["body"]
        alg_name = str(body_rule["algorithm"])
        digest = hashlib.new(alg_name.replace("-", ""), request.content).digest()
        digest_val = f"{alg_name}=:{base64.b64encode(digest).decode('ascii')}:"
        covered.append((str(body_rule["component"]), digest_val))

    comp_names = [name for name, _val in covered]
    headers: dict[str, str] = {name: value for name, value in covered if not name.startswith("@")}

    def _format_params(sig_key_id: str, alg: str) -> str:
        joined = " ".join(f'"{name}"' for name in comp_names)
        return (
            f"({joined});created={now};expires={exp};"
            f'nonce="{req_nonce}";keyid="{sig_key_id}";alg="{alg}"'
        )

    def _signing_base(sig_params: str) -> str:
        lines = [f'"{name}": {value}' for name, value in covered]
        lines.append(f'"@signature-params": {sig_params}')
        return "\n".join(lines)

    sig2_params = _format_params(pq_key.pq_key_id, ALGORITHM)
    base2 = _signing_base(sig2_params)
    pq_sig = sign_mldsa65(base2.encode("utf-8"), pq_key.private_seed)
    pq_sig_b64 = base64.b64encode(pq_sig).decode("ascii")

    if policy == "pq_only":
        headers[str(rules["signature_input_header"])] = f"{PQ_LABEL}={sig2_params}"
        headers[str(rules["signature_header"])] = f"{PQ_LABEL}=:{pq_sig_b64}:"
        return headers

    if policy != "hybrid_both":
        raise UsageError(f"Unsupported SIWA v3 policy: {policy!r}")
    if ecc_sign is None:
        raise UsageError("hybrid_both signing requires an ecc_sign callable.")

    sig1_params = _format_params(key_id, CLASSICAL_ALG)
    base1 = _signing_base(sig1_params)
    ecc_hex = ecc_sign(base1)
    if not ecc_hex.startswith("0x"):
        raise UsageError("ECC signature must be 0x-prefixed hex.")
    ecc_bytes = bytes.fromhex(ecc_hex[2:])
    ecc_sig_b64 = base64.b64encode(ecc_bytes).decode("ascii")

    headers[str(rules["signature_input_header"])] = (
        f"{CLASSICAL_LABEL}={sig1_params}, {PQ_LABEL}={sig2_params}"
    )
    headers[str(rules["signature_header"])] = (
        f"{CLASSICAL_LABEL}=:{ecc_sig_b64}:, {PQ_LABEL}=:{pq_sig_b64}:"
    )
    return headers


def enroll_with_broker(
    ecc_key: siwa.Key,
    pq_key: PqKey,
    timeout_ms: int,
) -> dict[str, Any]:
    """Run the 2-step SIWA v3 Stage 2 dual-PoP enrollment against `SIWA_BROKER`."""
    chain_id = siwa.chain_for(ecc_key.address)
    challenge_resp = siwa._post(
        "/api/shared/siwa/pq/enroll-challenge",
        {
            "wallet_address": ecc_key.address,
            "chain_id": chain_id,
            "algorithm": ALGORITHM,
            "public_key": pq_key.public_key_b64,
        },
        timeout_ms,
    )
    challenge = data_with(challenge_resp, "nonce", "message", "pqKeyId")
    message = str(challenge["message"])
    ecc_sig = siwa.personal_sign(ecc_key, message)
    pq_sig = base64.b64encode(sign_enrollment(message, pq_key.private_seed)).decode("ascii")

    enrolled_resp = siwa._post(
        "/api/shared/siwa/pq/enroll",
        {
            "wallet_address": ecc_key.address,
            "chain_id": chain_id,
            "pq_key_id": str(challenge["pqKeyId"]),
            "nonce": str(challenge["nonce"]),
            "message": message,
            "ecc_signature": ecc_sig,
            "pq_signature": pq_sig,
        },
        timeout_ms,
    )
    return data_with(enrolled_resp, "subject", "pqKeyId", "algorithm", "policy", "enrolledAt")
