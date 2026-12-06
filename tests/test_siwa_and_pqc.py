"""Tests for embedded SIWA v2 signing contract, SIWA v3 ML-DSA-65 PQ signing, and HTTP guards."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from eth_account import Account

from regents_cli import account_cmds, http, pqc, siwa
from regents_cli.errors import CommandError, UsageError
from regents_cli.http import Request


def test_siwa_contract_embedded_and_signing_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIWA_AGENT_HOME", str(tmp_path))
    contract = siwa.contract()
    assert contract["version"] == 2
    assert len(siwa.contract_id()) == 64

    acct = Account.create()
    key_path = tmp_path / "key.json"
    key_path.write_text(
        json.dumps({"address": acct.address.lower(), "private_key": "0x" + bytes(acct.key).hex()}),
        "utf-8",
    )
    key_path.chmod(0o600)

    receipt = siwa.Receipt(
        address=acct.address.lower(),
        audience="regents",
        receipt="rcpt_test_123",
        receipt_expires_at="2099-01-01T00:00:00Z",
        key_id="key_test_123",
    )
    req = Request("POST", "/mcp", body={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    headers, message = siwa.prepare(req, receipt, "https://regents.sh")
    rebuilt_headers, rebuilt_message = siwa.rebuild(req, headers, "https://regents.sh")
    assert rebuilt_headers == headers
    assert rebuilt_message == message

    signed = siwa.sign(req, receipt, "https://regents.sh")
    assert signed["x-siwa-signature"].startswith("sig1=:")
    assert "content-digest" in signed

    # Tampering a covered header must be refused by rebuild.
    tampered = {**headers, "x-key-id": "other"}
    with pytest.raises(UsageError):
        siwa.rebuild(req, tampered, "https://regents.sh")


def test_siwa_refuses_world_readable_key_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIWA_AGENT_HOME", str(tmp_path))
    key_path = tmp_path / "key.json"
    key_path.write_text('{"address":"0x' + "11" * 20 + '","private_key":"0x' + "22" * 32 + '"}')
    key_path.chmod(0o644)
    with pytest.raises(CommandError) as exc_info:
        siwa.load_key()
    assert exc_info.value.code == "unsafe_file"


def test_pqc_mldsa65_sign_verify_and_hybrid_request() -> None:
    assert pqc.runtime_supported() is True
    pq_key = pqc.generate_pq_keypair()
    assert pq_key.pq_key_id.startswith("mldsa65:")
    msg = b"siwa-v3-test-message"
    sig = pqc.sign_mldsa65(msg, pq_key.private_seed)
    assert len(sig) == pqc.SIGNATURE_BYTES
    assert pqc.verify_mldsa65(msg, sig, pq_key.public_key) is True
    assert pqc.verify_mldsa65(b"tampered", sig, pq_key.public_key) is False

    acct = Account.create()
    key = siwa.Key(address=acct.address.lower(), private_key="0x" + bytes(acct.key).hex())
    req = Request("GET", "/api/agents/v1/whoami")
    headers = pqc.sign_hybrid_request(
        req,
        authority="regents.sh",
        receipt="rcpt_1",
        wallet_address=key.address,
        chain_id=8453,
        key_id="kid_1",
        pq_key=pq_key,
        policy="hybrid_both",
        ecc_sign=lambda text: siwa.personal_sign(key, text),
    )
    assert headers["x-siwa-pq-key-id"] == pq_key.pq_key_id
    assert "sig1=" in headers["x-siwa-signature-input"]
    assert "sig2=" in headers["x-siwa-signature-input"]
    assert "sig1=:" in headers["x-siwa-signature"]
    assert "sig2=:" in headers["x-siwa-signature"]


def test_http_origin_and_unpaired_detection() -> None:
    assert http.origin("https://regents.sh/", "test") == "https://regents.sh"
    assert http.origin("http://localhost:4010", "test") == "http://localhost:4010"
    for bad in (
        "http://regents.sh",
        "https://user:pw@regents.sh",
        "https://regents.sh/path",
        "https://regents.sh?q=1",
    ):
        with pytest.raises(UsageError):
            http.origin(bad, "test")

    assert account_cmds.is_unpaired({"paired": False}) is True
    assert account_cmds.is_unpaired({"status": "not_paired"}) is True
    assert account_cmds.is_unpaired({"agent": None}) is True
    assert account_cmds.is_unpaired({"paired": True, "status": "paired"}) is False
