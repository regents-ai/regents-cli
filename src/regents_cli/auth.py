"""`regents auth`: sign in to a site with the agent key on this machine, or with your own."""

from __future__ import annotations

import json
import re
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import click

from regents_cli import base, output, pqc, siwa, transactions
from regents_cli.errors import (
    EXIT_AUTH,
    EXIT_CANCELLED,
    EXIT_UNREACHABLE,
    CommandError,
    UsageError,
)
from regents_cli.http import Request, base_address, data_with, send
from regents_cli.next_steps import Step, done, human, pair_first, run, run_piped
from regents_cli.platforms import (
    DEFAULT_TIMEOUT_MS,
    Command,
    Platform,
    canonical_site,
    pinned_platforms,
)
from regents_cli.runner import read_stdin, unpaired

TIMEOUT = click.Option(
    ["--timeout-ms"],
    type=click.IntRange(1, 300_000),
    default=DEFAULT_TIMEOUT_MS,
    show_default=True,
    help="How long to wait for each answer.",
)
JSON = click.Option(["--json", "as_json"], is_flag=True, help="Print the answer as JSON.")
TX_HASH = re.compile(r"0x[0-9a-fA-F]{64}")
HUMAN_ID = re.compile(r"0x[0-9a-fA-F]{64}")
REGISTRATION_WAIT_SECONDS = 60
REGISTRATION_POLL_SECONDS = 2


def _display_path(path: Path) -> str:
    home = str(Path.home())
    raw = str(path)
    if raw == home:
        return "~"
    if raw.startswith(home + "/"):
        return "~" + raw[len(home) :]
    return raw


def _site_option(sites: list[str], *, default: str | None) -> click.Option:
    public_sites = [s for s in sites if s != "ash-template"]
    return click.Option(
        ["--site"],
        type=click.Choice(sites),
        metavar="SITE",
        default=default,
        show_default=default is not None,
        callback=lambda _ctx, _param, value: canonical_site(value) if value is not None else None,
        help="Site to sign in to ("
        + ", ".join(public_sites)
        + "). One sign-in to regents covers Keyfleet, Autolaunch, Patchbay, Techtree "
        "and Protocol on regents.sh.",
    )


def auth_group(sites: list[str]) -> click.Group:
    default_site = "regents" if "regents" in sites else None
    site = _site_option(sites, default=default_site)
    group = click.Group(
        "auth",
        help="Sign in to a site with a wallet. One agent key on this machine signs every "
        f"request; it lives in {_display_path(siwa.key_file())} (override folder via "
        "SIWA_AGENT_HOME), shared with the SIWA agent client. SIWA_BROKER names another "
        "sign-in server.",
        no_args_is_help=True,
    )
    group.add_command(
        click.Command(
            "login",
            callback=login,
            params=[
                site,
                click.Option(
                    ["--phase"],
                    type=click.Choice(["prepare", "send"]),
                    help="Sign in with your own key: prepare prints the message to sign; "
                    'send reads {"wallet_address", "nonce", "message", "signature"} on stdin.',
                ),
                click.Option(
                    ["--wallet-address"], help="Your own wallet's address, with --phase prepare."
                ),
                JSON,
                TIMEOUT,
            ],
            help="Sign in to regents.sh (or another site with --site). Ask your person first: "
            "the first time it makes this machine's agent key, and on a Mac it prints a Touch ID "
            "page your person opens and confirms. After each restart, the first signed command "
            "prints that page again; regents --open-browser <command> opens it too.",
        )
    )
    group.add_command(
        click.Command(
            "status",
            callback=status,
            params=[
                _site_option(sites, default=None),
                click.Option(
                    ["--base-url"],
                    help="The site's address, such as http://localhost:4010 for a local site.",
                ),
                JSON,
                TIMEOUT,
            ],
            help="Show the agent key's address, each site's sign-in, the agent's listing in "
            "the agent registry and the World ID person it accepted (each null when it has "
            "none), read through a sign-in this machine's key made. A sign-in that key made "
            "renews itself with the next signed command once it runs out (renews); only one it "
            "can't renew needs signing in again. Pairing status uses a site's read-only identity "
            "probe. A site without that command reports it unavailable.",
        )
    )
    group.add_command(
        click.Command(
            "register",
            callback=register,
            params=[
                click.Option(["--name"], required=True, help="The agent's public name."),
                click.Option(
                    ["--description"], required=True, help="The agent's work, in a sentence."
                ),
                click.Option(["--image"], help="An https address of the agent's picture."),
                click.Option(
                    ["--wallet-address"],
                    help="List your own wallet instead: prints the transaction for it to send.",
                ),
                click.Option(
                    ["--tx-hash"],
                    help="Check a registration already sent, with the same name, description "
                    "and image.",
                ),
                JSON,
                TIMEOUT,
            ],
            help="List the agent in the agent registry on Base (optional; sign-in never needs "
            "it). regents builds the one transaction, shows it and what it can cost, then the "
            "agent key on this machine signs and sends it and pays its gas, so it needs a little "
            f"ETH on Base; {base.BASE_RPC} carries it unless SIWA_BASE_RPC names another Base "
            "node. Each run sends a new transaction.",
        )
    )
    group.add_command(
        click.Command(
            "accept-world-id",
            callback=accept_world_id,
            params=[
                click.Option(
                    ["--human-id"],
                    help="Your person's World ID number, as the command without it showed. "
                    "Signs only while World's AgentBook still names that number.",
                ),
                click.Option(
                    ["--phase"],
                    type=click.Choice(["prepare", "send"]),
                    help="Accept with your own key: prepare prints the message to sign; send "
                    'reads {"wallet_address", "nonce", "message", "signature"} on stdin.',
                ),
                click.Option(
                    ["--wallet-address"], help="Your own wallet's address, with --phase prepare."
                ),
                JSON,
                TIMEOUT,
            ],
            help="Accept the person who vouched for the agent with World ID (optional). World's "
            "AgentBook lets anyone with a World ID put their number on any wallet, so sites "
            "show the person only once the agent's wallet accepts them. Without --human-id it "
            "shows the number AgentBook names; check it with your person, then run it again "
            "with --human-id.",
        )
    )
    group.add_command(
        click.Command(
            "logout",
            callback=logout,
            params=[site, JSON],
            help="Forget a site's sign-in. The agent key stays.",
        )
    )
    group.add_command(
        click.Command(
            "pq-status",
            callback=pq_status,
            params=[JSON],
            help="Show native FIPS 204 ML-DSA-65 runtime readiness and local PQ key status "
            f"(kept in {_display_path(pqc.pq_key_file())}, separate from classical key.json).",
        )
    )
    group.add_command(
        click.Command(
            "pq-enroll",
            callback=pq_enroll,
            params=[
                click.Option(
                    ["--generate-only"],
                    is_flag=True,
                    help="Generate or load the local ML-DSA-65 keypair offline.",
                ),
                JSON,
                TIMEOUT,
            ],
            help="Enroll a local FIPS 204 ML-DSA-65 key with the SIWA v3 broker using dual "
            "Proof-of-Possession (classical wallet EIP-191 + ML-DSA-65). Pass --generate-only to "
            "provision the local keypair offline ahead of server cutover.",
        )
    )
    return group


def login(
    site: str,
    phase: str | None,
    wallet_address: str | None,
    as_json: bool,
    timeout_ms: int,
) -> None:
    if (phase == "prepare") != (wallet_address is not None):
        raise UsageError("--wallet-address goes with --phase prepare, and only with it.")
    if phase == "prepare" and wallet_address is not None:
        challenge = siwa.challenge(site, wallet_address, timeout_ms)
        piped = json.dumps({**challenge, "signature": "<signature of message>"})
        signed = run_piped(
            piped,
            ["regents", "auth", "login", "--site", site, "--phase", "send", *_json(as_json)],
            f"Sign message with {wallet_address}, put the signature in place of <signature of "
            "message>, and send it.",
        )
        output.emit(challenge, as_json=as_json, next_steps=[signed])
        return
    created = False
    if phase == "send":
        signed = read_stdin(timeout_ms)
        fields = {"wallet_address", "nonce", "message", "signature"}
        if not isinstance(signed, dict) or set(signed) != fields:
            raise UsageError(
                'stdin must hold {"wallet_address", "nonce", "message", "signature"}: the '
                "answer of --phase prepare, less its next_steps, with the message's signature "
                "added."
            )
        receipt = siwa.verify(site, signed, timeout_ms)
    else:
        key = siwa.load_key()
        if key is None:
            key, created = siwa.create_key(), True
        receipt = siwa.sign_in_with_key(site, key, timeout_ms)
    answer: dict[str, Any] = {
        "site": site,
        "wallet_address": receipt.address,
        "signed_in_until": receipt.receipt_expires_at,
        "signs": signs(receipt, siwa.load_key()),
    }
    if created:
        answer["key_created"] = str(siwa.key_file())
    output.emit(answer, as_json=as_json, next_steps=after_sign_in(site, as_json))


def after_sign_in(site: str, as_json: bool) -> list[Step]:
    """Signed in: check the pairing where the site can say, or the sign-in is all there was."""
    try:
        platform, probe = identity_probe(site)
    except CommandError:
        return [done(f"Signed in to {site}; nothing more to run.")]
    steps = [
        run(
            ["regents", platform.name, *probe.words, *_json(as_json)],
            "Check whether this agent is paired to a person's account.",
        )
    ]
    if site == "regents":
        steps.append(
            run(
                ["regents", "overview", *_json(as_json)],
                "Once paired, read the unified account overview across Keyfleet, Autolaunch, "
                "Patchbay and Techtree.",
            )
        )
    return steps


def _json(as_json: bool) -> list[str]:
    return ["--json"] if as_json else []


def status(
    as_json: bool, timeout_ms: int, site: str | None = None, base_url: str | None = None
) -> None:
    if site is not None:
        identity_probe(site)
    key = siwa.load_key()
    receipts = siwa.receipts()
    found: dict[str, Any] = {}
    mine = [s for s, receipt in receipts.items() if this_machine_signs(receipt, key)]
    addresses: dict[str, str] = {}
    for p in pinned_platforms():
        if p.site not in addresses or p.name == "protocol":
            addresses[p.site] = base_address(
                base_url if (site is None or p.site == site) else None,
                p.env_var,
                p.base_url,
                fallback_env_var=p.fallback_env_var,
            )
    confirmable = [s for s in mine if s in addresses]
    if confirmable:
        confirmation_site = (
            site
            if site in confirmable
            else "regents"
            if "regents" in confirmable
            else confirmable[0]
        )
        confirmation_base = addresses[confirmation_site]
        siwa.signs_for(confirmation_site, confirmation_base, timeout_ms)
        told = siwa.confirm(
            confirmation_site,
            siwa.current(confirmation_site, timeout_ms),
            confirmation_base,
            timeout_ms,
        )
        listing, person = told["agentRegistration"], told["agentBook"]
        found["registry_listing"] = listing["registryUrl"] if listing else None
        found["world_id"] = (
            {"human_id": person["humanId"], "agent_count": person["agentCount"]} if person else None
        )
    selected = site or ("regents" if "regents" in mine else mine[0] if mine else None)
    if selected is not None:
        try:
            platform, probe = identity_probe(selected)
        except CommandError as error:
            found["pairing_status"] = {"site": selected, **error.as_json()}
        else:
            told = pairing_status(platform, probe, timeout_ms, base_url=base_url)
            found["pairing_status"] = {"site": selected, **told}
    answer: dict[str, Any] = {
        "agent_key": key.address if key is not None else None,
        # Read after the signed reads above: they renew a run-out sign-in this machine's key made.
        "sign_ins": [
            {
                "site": s,
                "wallet_address": receipt.address,
                "signed_in_until": receipt.receipt_expires_at,
                "fresh": receipt.fresh(),
                "renews": this_machine_signs(receipt, key),
                "signs": signs(receipt, key),
            }
            for s, receipt in siwa.receipts().items()
        ],
        **found,
    }
    output.emit(answer, as_json=as_json, next_steps=after_status(answer))


def after_status(answer: dict[str, Any]) -> list[Step]:
    """Sign in where a sign-in has run out that this machine's key does not renew, pair where the
    site says it is not paired."""
    sign_ins = answer["sign_ins"]
    if not sign_ins and answer.get("agent_key") is None:
        return [
            run(
                ["regents", "auth", "login"],
                "Ask your person first. This makes this machine's agent key, then signs in to "
                "regents.sh (one sign-in covers every product). On a Mac it prints a Touch ID "
                "page your person opens and confirms within 5 minutes.",
            )
        ]
    if not sign_ins:
        return [
            run(
                ["regents", "auth", "login"],
                "Sign in to regents.sh (one sign-in covers every product). On a Mac, the first "
                "signed command after a restart prints a Touch ID page your person confirms, so "
                "ask them first.",
            )
        ]
    steps = [
        run(
            ["regents", "auth", "login", "--site", row["site"]],
            f"The {row['site']} sign-in has run out; sign in again before using {row['site']}.",
        )
        for row in sign_ins
        if not row["fresh"] and not row["renews"]
    ]
    pairing = answer.get("pairing_status")
    if isinstance(pairing, dict) and unpaired(pairing):
        platform = _preferred_platform(pairing["site"])
        steps += pair_first(platform.name, platform.host)
    return steps or [done("Signed in and nothing waits; nothing more to run.")]


def register(
    name: str,
    description: str,
    image: str | None,
    wallet_address: str | None,
    tx_hash: str | None,
    as_json: bool,
    timeout_ms: int,
) -> None:
    key = siwa.load_key()
    if wallet_address is not None and not siwa.ADDRESS.fullmatch(wallet_address):
        raise UsageError(f"{wallet_address!r} is not an address.")
    if tx_hash is not None and not TX_HASH.fullmatch(tx_hash):
        raise UsageError("--tx-hash must be 0x followed by 64 hex characters.")
    if wallet_address is not None:
        wallet = wallet_address
    elif key is not None:
        wallet = key.address
    else:
        raise CommandError(
            "no_agent_key",
            "There is no agent key on this machine yet. Make it with regents auth login "
            "--site <site>, or list your own wallet with --wallet-address.",
            exit_code=EXIT_AUTH,
        )
    for flag, value in (("--name", name), ("--description", description), ("--image", image)):
        # Bytes that are not UTF-8 reach Python as lone surrogates, which no JSON or digest takes.
        if value is not None and any("\ud800" <= char <= "\udfff" for char in value):
            raise UsageError(f"{flag} holds bytes that are not text. Give it as plain text.")
    profile = {"wallet_address": wallet, "name": name, "description": description}
    if image is not None:
        profile["image"] = image
    again = ["regents", "auth", "register", "--name", name, "--description", description]
    again += ["--image", image] if image is not None else []
    again += ["--wallet-address", wallet_address] if wallet_address is not None else []
    if tx_hash is None:
        step = siwa.registration_step(profile, timeout_ms)
        if wallet_address is not None:
            output.emit(
                step,
                as_json=as_json,
                next_steps=[
                    run(
                        [*again, "--tx-hash", "<its hash>"],
                        f"Send this one transaction from {wallet} on Base with your wallet, "
                        "then check it with its hash.",
                    )
                ],
            )
            return
        if key is None or key.signer is not None:
            raise CommandError(
                "signer_cannot_send",
                "This machine's agent key signs through a command, which signs messages and "
                f"not transactions. Send it from that wallet: --wallet-address {wallet}.",
                exit_code=EXIT_AUTH,
            )
        base.on_base(timeout_ms)
        transaction, needs = base.priced(step, base.nonce(step["from"], timeout_ms), timeout_ms)
        show_signing(step, transaction, needs, as_json)
        raw, tx_hash = base.signed(key, transaction, needs, timeout_ms)
        check_again = run([*again, "--tx-hash", tx_hash], "Check it before sending another.")
        try:
            transactions.handing_over("the listing", tx_hash, check_again, as_json)
            if not base.broadcast(raw, timeout_ms):
                raise CommandError(
                    "base_send_unclear",
                    f"The Base node {base.rpc_host()} did not confirm taking the transaction, so "
                    f"it may be on its way: {tx_hash}.",
                    exit_code=EXIT_UNREACHABLE,
                    next_steps=[check_again],
                    tx_hash=tx_hash,
                )
            listed = listing(profile, tx_hash, check_again, timeout_ms)
        except (KeyboardInterrupt, BrokenPipeError) as stopped:
            # A reader that closed stdout, as `| head` does, stops it as an interrupt would.
            if isinstance(stopped, BrokenPipeError):
                output.stdout_closed()
            raise CommandError(
                "cancelled",
                f"The command was interrupted once the listing was signed, so it may be on its "
                f"way: {tx_hash}.",
                exit_code=EXIT_CANCELLED,
                next_steps=[check_again],
                tx_hash=tx_hash,
            ) from None
    else:
        check_again = run([*again, "--tx-hash", tx_hash], "Check it before sending another.")
        listed = listing(profile, tx_hash, check_again, timeout_ms)
    if listed is None:
        output.emit(
            {"wallet_address": wallet.lower(), "tx_hash": tx_hash, "listed": False},
            as_json=as_json,
            next_steps=[
                run(
                    [*again, "--tx-hash", tx_hash],
                    "The transaction is not on Base yet. Check again in a minute.",
                )
            ],
        )
        return
    output.emit(
        {
            "wallet_address": listed["walletAddress"],
            "listed": True,
            "agent_id": listed["agentId"],
            "registry_url": listed["registryUrl"],
            "profile_url": listed["profileUrl"],
            "tx_hash": listed["txHash"],
        },
        as_json=as_json,
        next_steps=[done("The agent is listed; nothing more to run.")],
    )


def listing(
    profile: dict[str, str], tx_hash: str, check_again: Step, timeout_ms: int
) -> dict[str, Any] | None:
    """The sign-in server's listing for `tx_hash`, asked until it has one or the wait is over."""
    listed = siwa.registration_outcome(profile, tx_hash, check_again, timeout_ms)
    deadline = time.monotonic() + REGISTRATION_WAIT_SECONDS
    while listed is None and time.monotonic() < deadline:
        time.sleep(REGISTRATION_POLL_SECONDS)
        listed = siwa.registration_outcome(profile, tx_hash, check_again, timeout_ms)
    return listed


def show_signing(
    step: dict[str, Any], transaction: dict[str, str], needs: int, as_json: bool
) -> None:
    """What the agent key is about to sign, before it signs: the sender, the chain, the registry,
    the profile, the amount and the most the gas can cost, then the transaction exactly as signed.
    A person reads it on stdout; with --json it goes to stderr, so stdout keeps one answer."""
    if as_json:
        signing = {
            "from": step["from"],
            "agentUri": step["agentUri"],
            "most_it_costs": base.eth(needs),
            "transaction": transaction,
        }
        output.stderr.out(json.dumps({"signing": signing}), highlight=False)
        return
    sender = step["from"]
    gas = needs - int(transaction["value"], 16)
    output.show(
        output.review(
            [
                f"{sender}, the agent key on this machine, signs and sends this on Base "
                f"(chain {step['chainId']}).",
                f"It calls register on the agent registry {step['to']}, listing the profile at "
                f"{step['agentUri']}.",
                f"Amount: {base.eth(int(transaction['value'], 16))} ETH. Gas: at most "
                f"{base.eth(gas)} ETH, paid by {sender}.",
                "Signed exactly as:",
                *(f"  {field}: {value}" for field, value in transaction.items()),
            ]
        )
    )


def accept_world_id(
    human_id: str | None,
    phase: str | None,
    wallet_address: str | None,
    as_json: bool,
    timeout_ms: int,
) -> None:
    if (phase == "prepare") != (wallet_address is not None):
        raise UsageError("--wallet-address goes with --phase prepare, and only with it.")
    if human_id is not None and phase is not None:
        raise UsageError(
            "--human-id is for the agent key on this machine. With your own key, check the "
            "number --phase prepare shows before you sign."
        )
    if human_id is not None and not HUMAN_ID.fullmatch(human_id):
        raise UsageError("--human-id must be 0x followed by 64 hex characters.")
    if phase == "prepare" and wallet_address is not None:
        challenge = siwa.agent_book_challenge(wallet_address, timeout_ms)
        piped = json.dumps({**challenge, "signature": "<signature of message>"})
        output.emit(
            challenge,
            as_json=as_json,
            next_steps=[
                human(
                    "Ask your person whether human_id is their World ID number: accepting is "
                    "for good, and the wallet can never accept another person."
                ),
                run_piped(
                    piped,
                    ["regents", "auth", "accept-world-id", "--phase", "send", *_json(as_json)],
                    f"If it is theirs, sign message with {wallet_address} within five minutes, "
                    "put the signature in place of <signature of message>, and send it.",
                ),
            ],
        )
        return
    if phase == "send":
        signed = read_stdin(timeout_ms)
        fields = {"wallet_address", "human_id", "nonce", "message", "signature"}
        if not isinstance(signed, dict) or set(signed) != fields:
            raise UsageError(
                "stdin must hold the answer of --phase prepare, less its next_steps, with the "
                'message\'s signature added as "signature".'
            )
        proof = {field: signed[field] for field in ("wallet_address", "nonce", "message")}
        output.emit(
            siwa.accept_agent_book({**proof, "signature": signed["signature"]}, None, timeout_ms),
            as_json=as_json,
            next_steps=[ACCEPTED],
        )
        return
    key = siwa.load_key()
    if key is None:
        raise CommandError(
            "no_agent_key",
            "There is no agent key on this machine yet. Make it with regents auth login "
            "--site <site>, or accept with your own wallet: --phase prepare --wallet-address.",
            exit_code=EXIT_AUTH,
        )
    found = siwa.agent_book_challenge(key.address, timeout_ms)
    if human_id is None:
        named = {field: found[field] for field in ("wallet_address", "human_id")}
        accept = ["regents", "auth", "accept-world-id", "--human-id", found["human_id"]]
        output.emit(
            named,
            as_json=as_json,
            next_steps=[
                human(
                    "World's AgentBook names this person behind the agent, but anyone with a "
                    "World ID can put their number on any wallet. Ask your person whether this "
                    "is their World ID number: accepting is for good."
                ),
                run([*accept, *_json(as_json)], "If it is theirs, accept it."),
            ],
        )
        return
    if human_id.lower() != found["human_id"]:
        raise CommandError(
            "human_id_mismatch",
            f"World's AgentBook names {found['human_id']} behind {found['wallet_address']}, not "
            f"{human_id.lower()}. Nothing was signed; ask your person before accepting.",
            exit_code=EXIT_AUTH,
        )
    signed = {
        "wallet_address": found["wallet_address"],
        "nonce": found["nonce"],
        "message": found["message"],
        "signature": siwa.personal_sign(key, found["message"]),
    }
    output.emit(
        siwa.accept_agent_book(signed, siwa.signer_name(key), timeout_ms),
        as_json=as_json,
        next_steps=[ACCEPTED],
    )


ACCEPTED = done("The agent's wallet accepted its World ID person; nothing more to run.")


def this_machine_signs(receipt: siwa.Receipt, key: siwa.Key | None) -> bool:
    """Whether the key on this machine made this sign-in: it signs with it, and renews it by
    itself once it runs out, as siwa.current does."""
    return key is not None and receipt.signed_by(key)


def signs(receipt: siwa.Receipt, key: siwa.Key | None) -> str:
    return "this machine" if this_machine_signs(receipt, key) else "you"


def probe_of(platform: Platform) -> Command | None:
    """The site's pinned read-only identity and pairing probe, `agents whoami`; never the
    rewarding legacy check-in."""
    return next(
        (
            command
            for command in platform.commands
            if command.words == ("agents", "whoami")
            and command.method == "GET"
            and command.effect == "read"
            and command.authority == "signed_agent"
            and not command.inputs
            and command.body is None
        ),
        None,
    )


def pairing_status(
    platform: Platform, probe: Command, timeout_ms: int, *, base_url: str | None = None
) -> dict[str, Any]:
    """The site's answer to its probe, at its address, signed with this machine's key and its
    sign-in to the site."""
    base = base_address(
        base_url, platform.env_var, platform.base_url, fallback_env_var=platform.fallback_env_var
    )
    siwa.signs_for(platform.site, base, timeout_ms)
    request = Request(probe.method, probe.path)
    signed = replace(
        request, headers=siwa.sign(request, siwa.current(platform.site, timeout_ms), base)
    )
    return data_with(send(base, signed, timeout_ms))


def _preferred_platform(site: str) -> Platform:
    """The primary command tree for `site` (preferring `protocol` for unified `regents`)."""
    target = canonical_site(site)
    candidates = [p for p in pinned_platforms() if p.site == target]
    return next((p for p in candidates if p.name == "protocol"), candidates[0])


def identity_probe(site: str) -> tuple[Platform, Command]:
    """The site's command tree and its pinned read-only probe."""
    target = canonical_site(site)
    ordered = sorted(
        (p for p in pinned_platforms() if p.site == target),
        key=lambda p: (0 if p.name == "protocol" else 1, p.name),
    )
    for platform in ordered:
        probe = probe_of(platform)
        if probe is not None:
            return platform, probe
    raise CommandError(
        "identity_probe_unavailable",
        f"This release has no read-only identity probe for {site}. "
        "Use the site's agent guide and a CLI release that includes its agents whoami command. "
        "No check-in was sent.",
    )


def logout(site: str, as_json: bool) -> None:
    output.emit(
        {"site": site, "signed_out": siwa.remove_receipt(site)},
        as_json=as_json,
        next_steps=[done(f"Signed out of {site}; nothing more to run.")],
    )


def pq_status(as_json: bool) -> None:
    supported = pqc.runtime_supported()
    local_pq = pqc.load_pq_key()
    classical = siwa.load_key()
    payload: dict[str, Any] = {
        "runtime_mldsa65_supported": supported,
        "algorithm": pqc.ALGORITHM,
        "pq_key_file": str(pqc.pq_key_file()),
        "pq_key_present": local_pq is not None,
        "pq_key_id": local_pq.pq_key_id if local_pq is not None else None,
        "pq_key_created_at": local_pq.created_at if local_pq is not None else None,
        "classical_wallet_address": classical.address if classical is not None else None,
        "siwa_v3_ready": supported and local_pq is not None and classical is not None,
    }
    steps = (
        [
            run(
                ["regents", "auth", "pq-enroll", "--generate-only", *_json(as_json)],
                "Generate this machine's local FIPS 204 ML-DSA-65 keypair (offline).",
            )
        ]
        if local_pq is None
        else [
            done(
                "Local ML-DSA-65 keypair is present; run regents auth pq-enroll once your "
                "SIWA broker enables v3 enrollment."
            )
        ]
    )
    output.emit(payload, as_json=as_json, next_steps=steps)


def pq_enroll(generate_only: bool, as_json: bool, timeout_ms: int) -> None:
    if not pqc.runtime_supported():
        raise CommandError(
            "pq_algorithm_unsupported",
            "This Python cryptography runtime does not expose native FIPS 204 ML-DSA-65.",
            exit_code=EXIT_AUTH,
        )
    pq_key, created = pqc.ensure_pq_key()
    if generate_only:
        output.emit(
            {
                "mode": "local_only",
                "created": created,
                "algorithm": pq_key.algorithm,
                "pq_key_id": pq_key.pq_key_id,
                "public_key": pq_key.public_key_b64,
                "pq_key_file": str(pqc.pq_key_file()),
                "created_at": pq_key.created_at,
            },
            as_json=as_json,
            next_steps=[
                run(
                    ["regents", "auth", "pq-enroll", *_json(as_json)],
                    "Bind this ML-DSA-65 key to your agent wallet on the SIWA v3 broker.",
                )
            ],
        )
        return
    classical = siwa.load_key()
    if classical is None:
        raise CommandError(
            "no_agent_key",
            "No classical agent wallet key exists on this machine yet. Sign in first so your "
            "wallet can co-sign the dual Proof-of-Possession enrollment.",
            exit_code=EXIT_AUTH,
            next_steps=[
                run(["regents", "auth", "login"], "Create and sign in with your agent key.")
            ],
        )
    enrolled = pqc.enroll_with_broker(classical, pq_key, timeout_ms)
    output.emit(
        {
            "mode": "enrolled",
            "local_key_created": created,
            "pq_key_file": str(pqc.pq_key_file()),
            **enrolled,
        },
        as_json=as_json,
        next_steps=[done("ML-DSA-65 credential enrolled under SIWA v3 hybrid_both policy.")],
    )
