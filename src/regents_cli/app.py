"""The `regents` 2.0 executable: zero static command specs, live MCP discovery, and plugin hooks."""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from importlib.metadata import entry_points, version
from typing import cast
from urllib.parse import urlsplit

import click
import httpx
from rich_click import RichCommand

from regents_cli import account_cmds, browser, mcp_client, next_steps, output, siwa
from regents_cli.agent_hosts import browser_command, mcp_command
from regents_cli.auth import auth_group
from regents_cli.defend import defend_group
from regents_cli.doctor import doctor_command
from regents_cli.errors import (
    EXIT_CANCELLED,
    EXIT_CODES,
    EXIT_OK,
    CommandError,
    UsageError,
)
from regents_cli.feed import feed_command
from regents_cli.fix import fix_command
from regents_cli.http import same_origin, unreadable_address
from regents_cli.overview import overview_command
from regents_cli.site import BASE_URL_ENV, DEFAULT_ORIGIN, SITE
from regents_cli.yukon import yukon_group

HELP = """Every Regents Labs product from one lean command line (`https://regents.sh`).

Zero static REST command files: `regents tools` and `regents call` discover and invoke every
hosted MCP tool live from regents.sh, while local identity, signing, transactions, live SSE feeds,
security defense, and MCP/WebMCP bridges run locally on this machine.

Start here:

Discover live tools (public scopes need no sign-in):
    regents tools --scope docs
    regents tools --scope autolaunch
    regents tools --scope keyfleet

Call any live tool directly:
    regents call regents_docs_search -a query=pairing --scope docs

Sign in once for every Regents product (asks Touch ID on Mac):
    regents auth login

Pair with your person's account and check status:
    regents whoami
    regents pair

Read your person's unified account overview or daily return brief:
    regents overview
    regents brief

Bridge hosted MCP or sandboxed WebMCP to Claude Code, Codex, Cursor, or Antigravity:
    regents mcp
    regents mcp --scope autolaunch
    regents browser

Check this machine and live regents.sh health:
    regents doctor

Find, preview, apply, and verify a local security or PQC fix:
    regents fix --target .

Run a Yukon benchmark behind editablePaths checks and Keyfleet dead-end logging:
    regents yukon status
    regents yukon run --fleet <fleet_id> --task task#2

Add --help to any command to see what it does."""

EPILOG = "Add --json to any command for machine output.\n\nExit codes:\n\n" + "\n\n".join(
    f"{code:<3}  {meaning}" for code, meaning in EXIT_CODES.items()
)

PLUGIN_GROUP = "regents_cli.plugins"


def _load_plugins(group: click.Group) -> set[str]:
    """Attach optional third-party/first-party plugins registered under `regents_cli.plugins`."""
    loaded: set[str] = set()
    for ep in sorted(entry_points(group=PLUGIN_GROUP), key=lambda e: e.name):
        try:
            factory = ep.load()
            command = factory() if callable(factory) else factory
            if isinstance(command, click.Command):
                group.add_command(command, name=ep.name)
                loaded.add(ep.name)
        except Exception as exc:
            output.stderr.print(
                f"warning: failed to load regents plugin {ep.name!r}: {exc}", markup=False
            )
    return loaded


def _techtree_stub() -> click.Command:
    @click.command(
        "techtree",
        context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
        help="Optional local Techtree runner plugin (Climbs, Forge, Uplift, offline formal "
        "proofs). Hosted Techtree tools work directly via `regents tools --scope techtree`.",
    )
    @click.option("--json", "as_json", is_flag=True, help="Print machine-readable JSON.")
    @click.pass_context
    def stub(ctx: click.Context, as_json: bool) -> None:
        _ = as_json
        raise CommandError(
            "plugin_not_installed",
            "Local `regents techtree` workflows moved to the optional `regents-techtree` plugin "
            "in regents-cli 2.0.0.",
            next_steps=[
                next_steps.run(
                    ("regents", "tools", "--scope", "techtree"),
                    "Use all hosted Techtree MCP tools right now without installing a plugin.",
                ),
                next_steps.human(
                    "To run local Climbs, Forge, Uplift, offline formal signing, or intake "
                    "archive packing, install the plugin: uv tool install 'regents-cli[techtree]'."
                ),
            ],
            requested_args=ctx.args,
        )

    return stub


def root() -> click.Group:
    group = click.Group(
        "regents",
        help=HELP,
        epilog=EPILOG,
        no_args_is_help=True,
        params=[
            click.Option(
                ["--version"],
                is_flag=True,
                expose_value=False,
                is_eager=True,
                callback=_print_version,
                help="Print the version.",
            ),
            browser.OPEN_BROWSER,
        ],
    )
    group.add_command(auth_group())
    group.add_command(account_cmds.pair_command())
    group.add_command(account_cmds.whoami_command())
    group.add_command(doctor_command())
    group.add_command(mcp_client.tools_command())
    group.add_command(mcp_client.call_command())
    group.add_command(overview_command())
    group.add_command(account_cmds.brief_command())
    group.add_command(feed_command())
    group.add_command(account_cmds.tx_group())
    group.add_command(mcp_command())
    group.add_command(browser_command())
    group.add_command(defend_group())
    group.add_command(fix_command())
    group.add_command(yukon_group())

    loaded = _load_plugins(group)
    if "techtree" not in loaded:
        group.add_command(_techtree_stub())
    return group


def _print_version(ctx: click.Context, _param: click.Parameter, value: bool) -> None:
    if value and not ctx.resilient_parsing:
        click.echo(f"regents {version('regents-cli')}")
        ctx.exit()


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cli = root()
    try:
        result = super(RichCommand, cast(RichCommand, cli)).main(
            args, prog_name="regents", standalone_mode=False
        )
        if isinstance(result, int) and not isinstance(result, bool):
            return result
    except click.exceptions.NoArgsIsHelpError as shown:
        click.echo(shown.ctx.get_help() if shown.ctx else "")
    except click.exceptions.Exit as done:
        return done.exit_code
    except (click.Abort, KeyboardInterrupt):
        return _failed(
            CommandError("cancelled", "The command was interrupted.", exit_code=EXIT_CANCELLED),
            cli,
            args,
        )
    except click.UsageError as error:
        return _failed(UsageError(error.format_message()), cli, args, unread=True)
    except CommandError as error:
        return _failed(error, cli, args)
    except httpx.InvalidURL as error:
        return _failed(unreadable_address(error), cli, args)
    except ImportError as error:
        missing = error.__context__
        if not isinstance(missing, ModuleNotFoundError) or missing.name != "socksio":
            raise
        return _failed(
            CommandError(
                "installation_incomplete",
                "SOCKS proxy support is missing from this CLI installation.",
                next_steps=[
                    next_steps.human(
                        "Repair this CLI environment by installing HTTPX with its SOCKS extra "
                        "using its package manager. Keep the proxy settings; "
                        "do not bypass the proxy."
                    )
                ],
            ),
            cli,
            args,
        )
    except click.ClickException as error:
        return _failed(CommandError("command_error", error.format_message()), cli, args)
    return EXIT_OK


def _failed(error: CommandError, cli: click.Group, args: list[str], *, unread: bool = False) -> int:
    words, given, typed = _read(cli, args)
    called = _invocation(words, given, typed, args)
    as_json = given.get("as_json") is True or (unread and "--json" in args)
    steps = next_steps.for_failure(error, called)
    output.emit_error(error, steps, as_json=as_json)
    return error.exit_code


def invocation(cli: click.Group, args: list[str]) -> next_steps.Invocation:
    words, given, typed = _read(cli, args)
    return _invocation(words, given, typed, args)


def _invocation(
    words: list[str], given: dict[str, object], typed: set[str], args: list[str]
) -> next_steps.Invocation:
    host = urlsplit(DEFAULT_ORIGIN).netloc
    takes_stdin = words[:1] in (["pair"], ["tx"]) or given.get("phase") == "send"
    return next_steps.Invocation(
        args=tuple(args),
        words=tuple(words),
        site=SITE,
        host=host,
        takes_stdin=takes_stdin,
        elsewhere=_elsewhere(words, given),
        signed=words[:1] != ["defend"],
        named=bool(typed - SETTINGS),
    )


SETTINGS = frozenset({"base_url", "timeout_ms", "phase", "wake", "scope"})


def _read(cli: click.Group, args: list[str]) -> tuple[list[str], dict[str, object], set[str]]:
    words: list[str] = []
    try:
        context = cli.make_context("regents", list(args), resilient_parsing=True)
        rest = context._protected_args + context.args
        while isinstance(context.command, click.Group) and rest:
            name, command, rest = context.command.resolve_command(context, rest)
            if name is None or command is None:
                break
            words.append(name)
            context = command.make_context(name, rest, parent=context, resilient_parsing=True)
            rest = context._protected_args + context.args
    except click.ClickException:
        return words, {}, set()
    typed = {
        p.name
        for p in context.command.params
        if p.name is not None
        and not (isinstance(p, click.Option) and p.is_flag)
        and context.get_parameter_source(p.name) is click.core.ParameterSource.COMMANDLINE
    }
    return words, dict(context.params), typed


def _elsewhere(words: list[str], given: dict[str, object]) -> str | None:
    addresses: list[tuple[str | None, str]] = []
    flag = given.get("base_url")
    custom = flag if isinstance(flag, str) and flag else os.environ.get(BASE_URL_ENV)
    addresses.append((custom, DEFAULT_ORIGIN))
    if words[:1] != ["defend"]:
        addresses.append((os.environ.get("SIWA_BROKER"), siwa.BROKER))
    return next(
        (named for named, usual in addresses if named and not same_origin(named, usual)), None
    )


def run() -> None:
    try:
        code = main()
        sys.stdout.flush()
    except BrokenPipeError:
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except BrokenPipeError:
                os.dup2(os.open(os.devnull, os.O_WRONLY), stream.fileno())
        code = 1
    sys.exit(code)
