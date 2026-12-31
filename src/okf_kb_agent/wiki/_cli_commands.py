"""Subcommand dispatch table for ``okf_kb_agent.wiki.cli``."""
from __future__ import annotations

import argparse
from collections.abc import Callable

from ._cli_commands_core import CORE_HANDLERS, _backend_from_args
from ._cli_commands_maint import MAINT_HANDLERS
from ._cli_commands_ops import OPS_HANDLERS

__all__ = ["COMMAND_HANDLERS", "_backend_from_args", "dispatch"]

COMMAND_HANDLERS: dict[str, Callable[[argparse.Namespace], int]] = {
    **CORE_HANDLERS,
    **OPS_HANDLERS,
    **MAINT_HANDLERS,
}


def dispatch(args: argparse.Namespace) -> int:
    handler = COMMAND_HANDLERS.get(args.command)
    if handler is None:
        return 2
    return handler(args)
