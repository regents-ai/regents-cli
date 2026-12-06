"""The `regents techtree` group."""

from __future__ import annotations

import click

from regents_techtree.commands.account import ACCOUNT
from regents_techtree.commands.climb import CLIMB
from regents_techtree.commands.doctor import DOCTOR
from regents_techtree.commands.engine import ENGINE
from regents_techtree.commands.forge import FORGE
from regents_techtree.commands.formal import FORMAL
from regents_techtree.commands.internal import SUPERVISE, WORKER
from regents_techtree.commands.model import MODEL
from regents_techtree.commands.orders import ORDERS
from regents_techtree.commands.proof import PROOF
from regents_techtree.commands.publish import PUBLISH
from regents_techtree.commands.release import RELEASE
from regents_techtree.commands.run import RUN
from regents_techtree.commands.setup import SETUP
from regents_techtree.commands.skill import SKILL
from regents_techtree.commands.uplift import UPLIFT
from regents_techtree.commands.withdraw import WITHDRAW


def techtree_group() -> click.Group:
    group = click.Group(
        "techtree",
        help="Run Climbs, build and compare tasks from a Skill, and verify and publish proofs. "
        "State lives in ~/.regents/techtree.",
        no_args_is_help=True,
    )
    for command in (
        SETUP,
        DOCTOR,
        ENGINE,
        SKILL,
        CLIMB,
        MODEL,
        FORGE,
        UPLIFT,
        RUN,
        PROOF,
        FORMAL,
        PUBLISH,
        WITHDRAW,
        RELEASE,
        ACCOUNT,
        ORDERS,
        WORKER,
        SUPERVISE,
    ):
        group.add_command(command)
    return group
