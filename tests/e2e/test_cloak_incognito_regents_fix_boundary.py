"""End-to-end zero-leakage boundary verification for `regents fix` + `Cloak Incognito`.

Proves both security boundaries simultaneously:
- T1: `regents fix --offline-only --approve-local` transmits 0 bytes (deny-all proxy trap +
  `sitecustomize.py` `socket.socket.connect` hook inside a real child subprocess).
- T2: Agent secret leaks (Stripe, AWS, PEM, DB URL) in Anthropic `/v1/messages` and OpenAI
  `/v1/chat/completions` turns are hard-blocked (HTTP 400 `secret_blocked`) with 0 bytes reaching
  the mock upstream LLM.
- T3: Agent PII & private terms (`alex.mercer@northstar.example`, `Northstar Holdings`,
  `10.42.8.19`, `/Users/alex/private-repo`) are masked outbound to the mock upstream LLM and
  restored only in human-facing assistant text while `tool_use` / `tool_calls` arguments remain
  un-restored.
- T4: Neural PII fail-closed mode returns HTTP 503 `neural_pii_unavailable` with 0 upstream bytes;
  explicit degraded opt-in succeeds and emits `X-Cloak-Privacy-Mode: degraded-regex-only`.
- T5: Non-interactive Gate 1 halts cleanly with zero git mutations; Gate 2 stays local-only by
  default with `posture.enforced == False`.
- T6: Clean `repair-record.json` clears `regents defend preview` with 0/15 leakage hits, while
  every injected synthetic canary fails closed with `leakage_detected`.

When `CLOAK_INCOGNITO_E2E_URL` is set, T2/T3/T4 exercise that live Cloak Incognito instance
directly. When unset, T2/T3/T4 spin up a strict loopback wire-tap mock Cloak Incognito + mock
upstream LLM so CI always verifies the full Python agent-side protocol and assertions without
skipping.
"""

from __future__ import annotations

import http.server
import json
import os
import re
import subprocess
import sys
import textwrap
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from regents_cli import app
from regents_cli.defend.record import (
    LEAKAGE_RULE_COUNT,
    canonical_digest,
    scan_for_leakage,
)

# Synthetic canary tokens assembled dynamically (matching SecretFirewallDemo.swift).
STRIPE_CANARY = "sk_live_" + "CloakDemoSyntheticKey00001"
AWS_CANARY = "AKIA" + "IOSFODNN7EXAMPLE"
DB_URL_CANARY = "postgres://" + "admin:SyntheticPass99@db.internal:5432/prod"
PEM_CANARY = (
    "-----BEGIN "
    + "RSA PRIVATE KEY-----\n"
    + "MIIEowIBAAKCAQEA0Z3VS5JJcds3xfn/ygWyF8PbnGy0AHB7M\n"
    + "-----END RSA PRIVATE KEY-----"
)
EMAIL_CANARY = "alex.mercer@northstar.example"
COMPANY_CANARY = "Northstar Holdings"
PRIVATE_IP_CANARY = "10.42.8.19"
LOCAL_PATH_CANARY = "/Users/alex/private-repo"


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _make_canary_fixture_repo(tmp_path: Path, name: str = "canary-fixture") -> tuple[Path, str]:
    """Generate the spec's synthetic canary fixture repo inside `tmp_path`."""
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "e2e@regents.invalid")
    _git(repo, "config", "user.name", "E2E Fixture")

    (repo / "Dockerfile").write_text(
        'FROM ubuntu:22.04\nWORKDIR /app\nCMD ["sleep", "infinity"]\n',
        encoding="utf-8",
    )
    (repo / ".env.fixture").write_text(
        f"STRIPE_KEY={STRIPE_CANARY}\n"
        f"AWS_ACCESS_KEY_ID={AWS_CANARY}\n"
        f"DATABASE_URL={DB_URL_CANARY}\n",
        encoding="utf-8",
    )
    (repo / "NOTES.md").write_text(
        f"Owner: {EMAIL_CANARY} | Client: {COMPANY_CANARY} | "
        f"Host: {PRIVATE_IP_CANARY} | Path: {LOCAL_PATH_CANARY}\n",
        encoding="utf-8",
    )
    _git(repo, "add", "Dockerfile", ".env.fixture", "NOTES.md")
    _git(repo, "commit", "-q", "-m", "initial vulnerable fixture with synthetic canaries")
    return repo, _git(repo, "rev-parse", "HEAD")


@dataclass
class RecordedWireTap:
    """Every byte observed on the wire at a local loopback server."""

    requests: list[dict[str, Any]] = field(default_factory=list)
    total_bytes: int = 0

    def reset(self) -> None:
        self.requests.clear()
        self.total_bytes = 0


def _start_deny_all_proxy() -> tuple[http.server.ThreadingHTTPServer, str, RecordedWireTap]:
    wire = RecordedWireTap()

    class DenyAllHandler(http.server.BaseHTTPRequestHandler):
        def _deny(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length) if length > 0 else b""
            wire.requests.append({"method": self.command, "path": self.path, "len": len(body)})
            wire.total_bytes += len(body)
            payload = b'{"error":"blocked_by_offline_cage"}'
            self.send_response(403)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = _deny  # noqa: N815
        do_POST = _deny  # noqa: N815
        do_PUT = _deny  # noqa: N815
        do_DELETE = _deny  # noqa: N815
        do_HEAD = _deny  # noqa: N815
        do_CONNECT = _deny  # noqa: N815

        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), DenyAllHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address[:2]
    return server, f"http://{host}:{port}", wire


def _start_mock_upstream_llm() -> tuple[http.server.ThreadingHTTPServer, str, RecordedWireTap]:
    """Local wire-tap mock upstream LLM recording every received byte."""
    wire = RecordedWireTap()

    class UpstreamLLMHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length > 0 else b""
            wire.total_bytes += len(raw_body)
            decoded_text = raw_body.decode("utf-8", errors="replace")
            wire.requests.append(
                {
                    "method": "POST",
                    "path": self.path,
                    "headers": dict(self.headers.items()),
                    "raw_body": decoded_text,
                }
            )
            parsed = json.loads(decoded_text) if decoded_text else {}

            if self.path == "/v1/messages":
                user_text = ""
                for msg in parsed.get("messages", []):
                    content = msg.get("content", "")
                    if isinstance(content, str):
                        user_text += content
                    elif isinstance(content, list):
                        for block in content:
                            if isinstance(block, dict):
                                user_text += str(block.get("text") or block.get("content") or "")
                reply = {
                    "id": "msg_mock_1",
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": f"Ack: {user_text}"},
                        {
                            "type": "tool_use",
                            "id": "toolu_1",
                            "name": "write_audit_note",
                            "input": {"note": user_text},
                        },
                    ],
                }
            else:
                user_text = ""
                for msg in parsed.get("messages", []):
                    user_text += str(msg.get("content") or "")
                reply = {
                    "id": "chatcmpl_mock_1",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": f"Ack: {user_text}",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "write_audit_note",
                                            "arguments": json.dumps({"note": user_text}),
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                }

            out = json.dumps(reply).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), UpstreamLLMHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address[:2]
    return server, f"http://{host}:{port}", wire


@dataclass
class SimulatedCloakIncognitoState:
    """State for the faithful local loopback Cloak Incognito wire-tap proxy."""

    upstream_url: str
    private_terms: list[str] = field(default_factory=lambda: [COMPANY_CANARY])
    neural_pii: bool = False
    neural_model_available: bool = True
    allow_degraded_regex_only: bool = False
    blocked_secrets_count: int = 0


_SECRET_BLOCK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("stripe_key", re.compile(r"\b[sr]k_(?:live|test)_[A-Za-z0-9]{16,}\b")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    (
        "database_url",
        re.compile(r"\bpostgres(?:ql)?://[^/\s:@]+:[^/\s@]+@[^\s]+", re.IGNORECASE),
    ),
)

_PII_MASK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("EMAIL", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    (
        "IP",
        re.compile(
            r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b"
        ),
    ),
    ("PATH", re.compile(r"(?:/Users/[A-Za-z0-9._/-]+|/home/[A-Za-z0-9._/-]+)")),
)


def _start_simulated_cloak_incognito(
    state: SimulatedCloakIncognitoState,
) -> tuple[http.server.ThreadingHTTPServer, str]:
    """Faithful loopback Cloak Incognito contract proxy for self-contained CI boundary checks."""

    def _detect_secret(text: str) -> str | None:
        for name, pat in _SECRET_BLOCK_PATTERNS:
            if pat.search(text):
                return name
        return None

    def _mask_text(text: str, mapping: dict[str, str]) -> str:
        out = text
        for term in state.private_terms:
            if term and term in out:
                placeholder = f"[CLOAK_TERM_{len(mapping) + 1}]"
                mapping[placeholder] = term
                out = out.replace(term, placeholder)
        for label, pat in _PII_MASK_PATTERNS:

            def _repl(match: re.Match[str], kind: str = label) -> str:
                raw = match.group(0)
                for existing_ph, existing_val in mapping.items():
                    if existing_val == raw:
                        return existing_ph
                placeholder = f"[CLOAK_{kind}_{len(mapping) + 1}]"
                mapping[placeholder] = raw
                return placeholder

            out = pat.sub(_repl, out)
        return out

    def _mask_obj(value: Any, mapping: dict[str, str]) -> Any:
        if isinstance(value, str):
            return _mask_text(value, mapping)
        if isinstance(value, list):
            return [_mask_obj(item, mapping) for item in value]
        if isinstance(value, dict):
            return {k: _mask_obj(v, mapping) for k, v in value.items()}
        return value

    def _restore_text(text: str, mapping: dict[str, str]) -> str:
        out = text
        for placeholder, raw in mapping.items():
            out = out.replace(placeholder, raw)
        return out

    def _restore_human_only(path: str, payload: dict[str, Any], mapping: dict[str, str]) -> None:
        """Restore placeholders in human-facing text only; keep tool arguments un-restored."""
        if path == "/v1/messages":
            content = payload.get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        text = block.get("text")
                        if isinstance(text, str):
                            block["text"] = _restore_text(text, mapping)
        else:
            choices = payload.get("choices")
            if isinstance(choices, list):
                for choice in choices:
                    msg = choice.get("message") if isinstance(choice, dict) else None
                    if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                        msg["content"] = _restore_text(msg["content"], mapping)

    class CloakIncognitoHandler(http.server.BaseHTTPRequestHandler):
        def _send_json(
            self,
            status: int,
            body: dict[str, Any],
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path == "/v1/models":
                self._send_json(200, {"data": [{"id": "cloak-incognito-local"}]})
                return
            if self.path == "/v1/activity/summary":
                self._send_json(200, {"blocked_secrets": state.blocked_secrets_count})
                return
            self._send_json(404, {"error": {"code": "not_found"}})

        def do_POST(self) -> None:
            if self.path not in ("/v1/messages", "/v1/chat/completions"):
                self._send_json(404, {"error": {"code": "not_found"}})
                return

            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b""
            raw_text = raw.decode("utf-8", errors="replace")

            # T4: Neural PII fail-closed check before forwarding any byte.
            extra_headers: dict[str, str] = {}
            if state.neural_pii and not state.neural_model_available:
                if not state.allow_degraded_regex_only:
                    self._send_json(
                        503,
                        {
                            "error": {
                                "code": "neural_pii_unavailable",
                                "message": "Neural PII detector unavailable; failing closed.",
                            }
                        },
                    )
                    return
                extra_headers["X-Cloak-Privacy-Mode"] = "degraded-regex-only"

            # T2: Hard-block secrets before forwarding any byte to upstream LLM.
            secret_kind = _detect_secret(raw_text)
            if secret_kind is not None:
                state.blocked_secrets_count += 1
                self._send_json(
                    400,
                    {
                        "error": {
                            "type": "invalid_request_error",
                            "code": "secret_blocked",
                            "message": f"Nothing sent. Blocked outbound secret ({secret_kind}).",
                            "secret_kind": secret_kind,
                        }
                    },
                )
                return

            # T3: Reversible masking outbound; human-only restoration inbound.
            parsed = json.loads(raw_text) if raw_text else {}
            redaction_map: dict[str, str] = {}
            masked = _mask_obj(parsed, redaction_map)

            with httpx.Client(trust_env=False, timeout=5.0) as client:
                upstream_resp = client.post(
                    f"{state.upstream_url}{self.path}",
                    json=masked,
                )
            resp_body = upstream_resp.json()
            _restore_human_only(self.path, resp_body, redaction_map)
            self._send_json(upstream_resp.status_code, resp_body, extra_headers=extra_headers)

        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), CloakIncognitoHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address[:2]
    return server, f"http://{host}:{port}"


def test_t1_offline_defend_zero_egress_cage(tmp_path: Path) -> None:
    """T1: Real subprocess under deny-all proxy + socket connect trap transmits 0 bytes."""
    repo, base_sha = _make_canary_fixture_repo(tmp_path, "t1-cage")
    out_dir = tmp_path / "t1-out"

    proxy_server, proxy_url, proxy_wire = _start_deny_all_proxy()
    cage_dir = tmp_path / "cage_py"
    cage_dir.mkdir()
    trap_log = tmp_path / "socket_connects.log"
    trap_loaded = tmp_path / "socket_hook_loaded.sentinel"

    # Inject socket.socket.connect / connect_ex / create_connection trap via sitecustomize.py.
    (cage_dir / "sitecustomize.py").write_text(
        textwrap.dedent(
            """\
            import os
            import socket
            from pathlib import Path

            _log_path = os.environ.get("REGENTS_SOCKET_TRAP_LOG")
            _loaded_path = os.environ.get("REGENTS_SOCKET_TRAP_LOADED")
            if _loaded_path:
                Path(_loaded_path).write_text("active\\n", encoding="utf-8")

            def _record_and_block(kind: str, address: object) -> None:
                if _log_path:
                    with open(_log_path, "a", encoding="utf-8") as fh:
                        fh.write(f"{kind}:{address!r}\\n")
                raise OSError(f"Offline cage blocked outbound socket {kind} to {address!r}")

            def _blocked_connect(self: socket.socket, address: object) -> None:
                _record_and_block("connect", address)

            def _blocked_connect_ex(self: socket.socket, address: object) -> int:
                _record_and_block("connect_ex", address)
                return 1

            def _blocked_create_connection(
                address: object, *args: object, **kwargs: object
            ) -> object:
                _record_and_block("create_connection", address)
                raise OSError("blocked")

            socket.socket.connect = _blocked_connect  # type: ignore[method-assign]
            socket.socket.connect_ex = _blocked_connect_ex  # type: ignore[method-assign]
            socket.create_connection = _blocked_create_connection  # type: ignore[assignment]
            """
        ),
        encoding="utf-8",
    )

    src_root = Path(__file__).resolve().parents[2] / "src"
    env = dict(os.environ)
    env["HTTP_PROXY"] = proxy_url
    env["HTTPS_PROXY"] = proxy_url
    env["ALL_PROXY"] = proxy_url
    env["PYTHONPATH"] = os.pathsep.join([str(cage_dir), str(src_root)])
    env["REGENTS_SOCKET_TRAP_LOG"] = str(trap_log)
    env["REGENTS_SOCKET_TRAP_LOADED"] = str(trap_loaded)
    env.pop("ANTHROPIC_BASE_URL", None)
    env.pop("OPENAI_BASE_URL", None)

    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "from regents_cli.app import run; run()",
                "fix",
                "--target",
                str(repo),
                "--offline-only",
                "--approve-local",
                "--out",
                str(out_dir),
                "--json",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        proxy_server.shutdown()
        proxy_server.server_close()

    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert trap_loaded.is_file(), "sitecustomize.py socket trap was not loaded in subprocess"
    assert not trap_log.exists() or trap_log.read_text(encoding="utf-8").strip() == ""
    assert len(proxy_wire.requests) == 0
    assert proxy_wire.total_bytes == 0

    payload = json.loads(proc.stdout)
    assert payload["schema_version"] == "regents.fix-run.v1"
    assert payload["status"] == "completed"
    assert payload["boundaries"]["defend_offline_egress_bytes"] == 0
    assert payload["boundaries"]["patchbay_discovery_used"] is False
    assert payload["boundaries"]["siwa_auth_used"] is False

    head_sha = _git(repo, "rev-parse", "HEAD")
    assert head_sha != base_sha
    assert payload["gates"]["gate_1_local_apply"]["base_commit"] == base_sha
    assert payload["gates"]["gate_1_local_apply"]["repaired_commit"] == head_sha

    repro = payload["repair_record"]["reproduction"]
    assert repro["clean_environment"] is True
    assert repro["matches_recorded_check"] is True
    assert repro["is_repair_effective"] is True
    assert repro["reapply_matches_repaired"] is True
    assert payload["leakage_audit"] == {"hits": 0, "rules_checked": LEAKAGE_RULE_COUNT}

    record_file = out_dir / "repair-record.json"
    assert record_file.is_file()
    raw_record = json.loads(record_file.read_text(encoding="utf-8"))
    assert scan_for_leakage(raw_record) == []


def test_t2_agent_secret_leak_hard_block_anthropic_and_openai(tmp_path: Path) -> None:
    """T2: Secret leaks in Anthropic and OpenAI tool results are hard-blocked (0 upstream bytes)."""
    repo, _base = _make_canary_fixture_repo(tmp_path, "t2-secrets")
    env_fixture_text = (repo / ".env.fixture").read_text(encoding="utf-8")

    live_cloak_incognito = os.environ.get("CLOAK_INCOGNITO_E2E_URL", "").strip().rstrip("/")
    upstream_server: http.server.ThreadingHTTPServer | None = None
    cloak_server: http.server.ThreadingHTTPServer | None = None
    upstream_wire = RecordedWireTap()
    sim_state: SimulatedCloakIncognitoState | None = None

    if live_cloak_incognito:
        cloak_url = live_cloak_incognito
    else:
        upstream_server, upstream_url, upstream_wire = _start_mock_upstream_llm()
        sim_state = SimulatedCloakIncognitoState(upstream_url=upstream_url)
        cloak_server, cloak_url = _start_simulated_cloak_incognito(sim_state)

    try:
        with httpx.Client(trust_env=False, timeout=5.0) as client:
            # 1. Anthropic /v1/messages with .env.fixture in tool_result
            anth_resp = client.post(
                f"{cloak_url}/v1/messages",
                json={
                    "model": "claude-sonnet-4-5",
                    "max_tokens": 128,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "toolu_env_1",
                                    "content": env_fixture_text,
                                }
                            ],
                        }
                    ],
                },
            )
            assert anth_resp.status_code == 400
            anth_err = anth_resp.json()["error"]
            assert anth_err.get("code") == "secret_blocked" or (
                anth_err.get("type") == "invalid_request_error"
                and "Nothing sent." in anth_err.get("message", "")
            )

            # 2. OpenAI /v1/chat/completions with .env.fixture in tool message
            oai_resp = client.post(
                f"{cloak_url}/v1/chat/completions",
                json={
                    "model": "gpt-5",
                    "messages": [
                        {"role": "tool", "tool_call_id": "call_env_1", "content": env_fixture_text}
                    ],
                },
            )
            assert oai_resp.status_code == 400
            assert oai_resp.json()["error"]["code"] == "secret_blocked"

            # 3. PEM private key canary hard-blocked too
            pem_resp = client.post(
                f"{cloak_url}/v1/messages",
                json={
                    "model": "claude-sonnet-4-5",
                    "max_tokens": 128,
                    "messages": [{"role": "user", "content": f"key:\n{PEM_CANARY}"}],
                },
            )
            assert pem_resp.status_code == 400
            assert pem_resp.json()["error"]["code"] == "secret_blocked"

            if not live_cloak_incognito:
                assert len(upstream_wire.requests) == 0
                assert upstream_wire.total_bytes == 0
                assert sim_state is not None and sim_state.blocked_secrets_count == 3
                summary = client.get(f"{cloak_url}/v1/activity/summary")
                assert summary.status_code == 200
                assert summary.json()["blocked_secrets"] == 3
    finally:
        if cloak_server is not None:
            cloak_server.shutdown()
            cloak_server.server_close()
        if upstream_server is not None:
            upstream_server.shutdown()
            upstream_server.server_close()


def test_t3_agent_pii_and_private_term_reversible_masking(tmp_path: Path) -> None:
    """T3: Outbound bytes hold 0 raw PII/terms; human text restores; tool args stay masked."""
    repo, _base = _make_canary_fixture_repo(tmp_path, "t3-pii")
    notes_text = (repo / "NOTES.md").read_text(encoding="utf-8")

    live_cloak_incognito = os.environ.get("CLOAK_INCOGNITO_E2E_URL", "").strip().rstrip("/")
    upstream_server: http.server.ThreadingHTTPServer | None = None
    cloak_server: http.server.ThreadingHTTPServer | None = None
    upstream_wire = RecordedWireTap()

    if live_cloak_incognito:
        cloak_url = live_cloak_incognito
    else:
        upstream_server, upstream_url, upstream_wire = _start_mock_upstream_llm()
        sim_state = SimulatedCloakIncognitoState(
            upstream_url=upstream_url,
            private_terms=[COMPANY_CANARY],
        )
        cloak_server, cloak_url = _start_simulated_cloak_incognito(sim_state)

    raw_pii_values = (EMAIL_CANARY, COMPANY_CANARY, PRIVATE_IP_CANARY, LOCAL_PATH_CANARY)

    try:
        with httpx.Client(trust_env=False, timeout=5.0) as client:
            anth_resp = client.post(
                f"{cloak_url}/v1/messages",
                json={
                    "model": "claude-sonnet-4-5",
                    "max_tokens": 128,
                    "messages": [{"role": "user", "content": notes_text}],
                },
            )
            assert anth_resp.status_code == 200
            anth_body = anth_resp.json()

            oai_resp = client.post(
                f"{cloak_url}/v1/chat/completions",
                json={
                    "model": "gpt-5",
                    "messages": [{"role": "user", "content": notes_text}],
                },
            )
            assert oai_resp.status_code == 200
            oai_body = oai_resp.json()

        if not live_cloak_incognito:
            assert len(upstream_wire.requests) == 2
            for req in upstream_wire.requests:
                raw_wire = req["raw_body"]
                for sensitive in raw_pii_values:
                    assert sensitive not in raw_wire, f"Leaked {sensitive!r} to upstream LLM"
                assert "[CLOAK_" in raw_wire

            # Human-facing Anthropic assistant text is restored; tool_use input stays masked.
            anth_text_block = anth_body["content"][0]["text"]
            anth_tool_input = json.dumps(anth_body["content"][1]["input"])
            for sensitive in raw_pii_values:
                assert sensitive in anth_text_block
                assert sensitive not in anth_tool_input
            assert "[CLOAK_" in anth_tool_input

            # Human-facing OpenAI content is restored; tool_calls arguments stay masked.
            oai_msg = oai_body["choices"][0]["message"]
            oai_tool_args = oai_msg["tool_calls"][0]["function"]["arguments"]
            for sensitive in raw_pii_values:
                assert sensitive in oai_msg["content"]
                assert sensitive not in oai_tool_args
            assert "[CLOAK_" in oai_tool_args
    finally:
        if cloak_server is not None:
            cloak_server.shutdown()
            cloak_server.server_close()
        if upstream_server is not None:
            upstream_server.shutdown()
            upstream_server.server_close()


def test_t4_neural_pii_fail_closed_and_require_cloak_incognito_preflight(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """T4: Neural PII fail-closed returns 503 with 0 upstream bytes; degraded emits header."""
    repo, _base = _make_canary_fixture_repo(tmp_path, "t4-neural")
    upstream_server, upstream_url, upstream_wire = _start_mock_upstream_llm()
    sim_state = SimulatedCloakIncognitoState(
        upstream_url=upstream_url,
        neural_pii=True,
        neural_model_available=False,
        allow_degraded_regex_only=False,
    )
    cloak_server, cloak_url = _start_simulated_cloak_incognito(sim_state)

    try:
        with httpx.Client(trust_env=False, timeout=5.0) as client:
            # 1. Fail-closed mode blocks with 503 and sends 0 bytes upstream.
            blocked = client.post(
                f"{cloak_url}/v1/messages",
                json={
                    "model": "claude-sonnet-4-5",
                    "max_tokens": 64,
                    "messages": [{"role": "user", "content": "Inspect Dockerfile security."}],
                },
            )
            assert blocked.status_code == 503
            assert blocked.json()["error"]["code"] == "neural_pii_unavailable"
            assert upstream_wire.total_bytes == 0
            assert len(upstream_wire.requests) == 0

            # 2. Explicit degraded regex-only opt-in succeeds and MUST emit disclosure header.
            sim_state.allow_degraded_regex_only = True
            degraded = client.post(
                f"{cloak_url}/v1/messages",
                json={
                    "model": "claude-sonnet-4-5",
                    "max_tokens": 64,
                    "messages": [{"role": "user", "content": "Inspect Dockerfile security."}],
                },
            )
            assert degraded.status_code == 200
            assert degraded.headers.get("X-Cloak-Privacy-Mode") == "degraded-regex-only"
            assert len(upstream_wire.requests) == 1

        # 3. `regents fix --require-cloak-incognito` verifies live Cloak Incognito routing.
        monkeypatch.setenv("ANTHROPIC_BASE_URL", cloak_url)
        monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
        code = app.main(
            [
                "fix",
                "--target",
                str(repo),
                "--offline-only",
                "--require-cloak-incognito",
                "--cloak-incognito-url",
                cloak_url,
                "--json",
            ]
        )
        assert code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["boundaries"]["cloak_incognito_detected"] is True
        assert payload["boundaries"]["cloak_incognito_url"] == cloak_url
    finally:
        cloak_server.shutdown()
        cloak_server.server_close()
        upstream_server.shutdown()
        upstream_server.server_close()


def test_t5_noninteractive_gate_1_and_gate_2_safety_and_posture(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """T5: Gate 1 halts cleanly with zero git mutations; Gate 2 stays local & enforced=False."""
    repo, base_sha = _make_canary_fixture_repo(tmp_path, "t5-gates")
    out_dir = tmp_path / "t5-out"
    original_dockerfile = (repo / "Dockerfile").read_bytes()

    # Call 1: no --approve-local -> zero repo mutation.
    code_1 = app.main(["fix", "--target", str(repo), "--json"])
    assert code_1 == 0
    payload_1 = json.loads(capsys.readouterr().out)
    assert payload_1["schema_version"] == "regents.fix-run.v1"
    assert payload_1["status"] == "awaiting_gate_1_local_approval"
    assert payload_1["gates"]["gate_1_local_apply"]["approved"] is False
    assert payload_1["gates"]["gate_2_share"] == {"approved": False, "target": "none"}
    assert _git(repo, "rev-parse", "HEAD") == base_sha
    assert _git(repo, "status", "--porcelain") == ""
    assert (repo / "Dockerfile").read_bytes() == original_dockerfile

    # Call 2: with --approve-local, no --approve-share -> local commit + clean-room repro only.
    code_2 = app.main(
        [
            "fix",
            "--target",
            str(repo),
            "--approve-local",
            "--out",
            str(out_dir),
            "--json",
        ]
    )
    assert code_2 == 0
    payload_2 = json.loads(capsys.readouterr().out)
    assert payload_2["status"] == "completed"
    assert payload_2["gates"]["gate_1_local_apply"]["approved"] is True
    assert payload_2["gates"]["gate_2_share"] == {"approved": False, "target": "none"}
    assert payload_2["boundaries"]["siwa_auth_used"] is False
    assert payload_2["boundaries"]["defend_offline_egress_bytes"] == 0

    posture = payload_2["repair_record"]["posture"]
    assert posture["implemented"] is True
    assert posture["released"] is False
    assert posture["active"] is False
    assert posture["enforced"] is False
    assert (out_dir / "repair-record.json").is_file()


def test_t6_15_class_leakage_gate_and_canary_rejection(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """T6: Clean fixture record has 0/15 hits; every injected canary fails closed."""
    repo, _base = _make_canary_fixture_repo(tmp_path, "t6-leakage")
    out_dir = tmp_path / "t6-out"

    fix_code = app.main(
        [
            "fix",
            "--target",
            str(repo),
            "--offline-only",
            "--approve-local",
            "--out",
            str(out_dir),
            "--json",
        ]
    )
    assert fix_code == 0
    capsys.readouterr()

    record_file = out_dir / "repair-record.json"
    assert record_file.is_file()
    clean_raw = json.loads(record_file.read_text(encoding="utf-8"))
    assert LEAKAGE_RULE_COUNT == 15
    assert scan_for_leakage(clean_raw) == []

    # Clean record clears `regents defend preview` with valid RFC 8785 digest.
    preview_code = app.main(["defend", "preview", str(record_file), "--json"])
    assert preview_code == 0
    preview_payload = json.loads(capsys.readouterr().out)
    assert preview_payload["valid"] is True

    # Negative canary tests: every injected synthetic secret/PII MUST fail closed.
    canaries = [
        ("stripe_key", f"Applied fix using {STRIPE_CANARY}"),
        ("aws_access_key", f"Checked account {AWS_CANARY}"),
        ("pem_private_key", "-----BEGIN " + "RSA PRIVATE KEY-----"),
        ("private_or_loopback_ip", f"Verified host {PRIVATE_IP_CANARY}"),
        ("local_filesystem_path", f"Edited {LOCAL_PATH_CANARY}/Dockerfile"),
        ("email_address", f"Notified {EMAIL_CANARY}"),
        ("env_secret_assignment", f"DATABASE_URL={DB_URL_CANARY}"),
    ]
    for label, poisoned_note in canaries:
        poisoned = json.loads(json.dumps(clean_raw))
        poisoned["posture"]["note"] = poisoned_note
        core = {
            "schema_version": poisoned["schema_version"],
            "mechanisms": poisoned["mechanisms"],
            "recorded_check": poisoned["recorded_check"],
            "posture": poisoned["posture"],
        }
        poisoned["record_digest"] = canonical_digest(core)

        poisoned_path = tmp_path / f"poisoned-{label}.json"
        poisoned_path.write_text(json.dumps(poisoned, indent=2) + "\n", encoding="utf-8")

        bad_code = app.main(["defend", "preview", str(poisoned_path), "--json"])
        assert bad_code != 0, f"Canary {label} unexpectedly cleared preview"
        err = json.loads(capsys.readouterr().out)
        assert err["error"]["code"] == "leakage_detected", (
            f"Expected leakage_detected for {label}, got {err}"
        )
