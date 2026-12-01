import contextvars
import logging
import sys
from collections.abc import Callable
from contextlib import ExitStack, suppress
from dataclasses import replace
from pathlib import Path

from contree_client.exceptions import ContreeError

import contree_sdk.cli.config as config_mod
from contree_sdk.cli import CLIENT, FORMATTER, PROFILE, SESSION_STORE, ArgumentsProtocol
from contree_sdk.cli.arguments import parser
from contree_sdk.cli.client import client_from_profile
from contree_sdk.cli.config import SETTINGS, Config
from contree_sdk.cli.log import setup_logging
from contree_sdk.cli.output import FORMATTERS
from contree_sdk.cli.session import SessionStore, get_session_key
from contree_sdk.cli.update_check import UpdateChecker


log = logging.getLogger(__name__)


def main(*, session_store_factory: Callable[[Path, str], SessionStore] = SessionStore) -> None:
    """Run the CLI with a per-command session store. See README, Use the command line."""
    contextvars.copy_context().run(run_cli, session_store_factory)


def run_cli(session_store_factory: Callable[[Path, str], SessionStore]) -> None:
    if len(sys.argv) == 1:
        parser.print_help()
        sys.exit(0)

    if SETTINGS.has_section("cli"):
        parser.set_defaults(**SETTINGS["cli"])

    args = parser.parse_args()
    setup_logging(level=getattr(logging, args.log_level.upper(), logging.INFO))

    # Update check runs only after argparse so it skips --help / --version
    # / no-command paths and so the warning respects --log-level. refresh()
    # is best-effort; check() is a pure predicate.
    checker = UpdateChecker()
    with suppress(Exception):
        checker.refresh()
    if not checker.is_latest():
        log.warning(
            "A new version of contree-sdk is available: %s (installed: %s)."
            " Upgrade with `uv tool install -U contree-sdk` or"
            " `pip install -U contree-sdk`.",
            checker.state.latest_version,
            checker.current_version,
        )

    config_mod.CONFIG_FILE = args.config_path
    config_mod.CONFIG_DIR = args.config_path.parent

    cfg = Config(args.config_path)
    profile = cfg.resolve(profile_override=args.profile)

    # CLI flags override resolved profile fields
    if args.token:
        profile = replace(profile, token=args.token)
    if args.url:
        profile = replace(profile, url=args.url)
    if args.project:
        profile = replace(profile, project=args.project)

    # Local-only commands don't need a client or a configured profile:
    # auth bootstraps its own; agent/man/skill operate purely on local files.
    LOCAL_COMMANDS = ("auth", "agent", "man", "skill")
    needs_client = args.command not in LOCAL_COMMANDS

    if needs_client and profile.name not in cfg:
        log.error(
            "Profile %r does not exist. Run `contree auth` first.",
            profile.name,
        )
        sys.exit(1)

    # One stack owns every resource the command needs; entries are
    # added as they come to life and unwound together on the way out.
    with ExitStack() as stack:
        if needs_client:
            try:
                client = client_from_profile(profile)
            except ValueError as exc:
                log.error("%s", exc)
                sys.exit(1)
            CLIENT.set(stack.enter_context(client))

        formatter = FORMATTERS[args.output_format]()

        def close_formatter() -> None:
            # Closing the formatter can flush to a pipe the reader has already closed.
            with suppress(BrokenPipeError):
                formatter.close()

        stack.callback(close_formatter)

        PROFILE.set(profile)
        FORMATTER.set(formatter)
        if needs_client:
            session_key = get_session_key(profile.name, override=args.session_key)
            db_path = config_mod.session_db_path(profile.name)
            SESSION_STORE.set(stack.enter_context(session_store_factory(db_path, session_key)))

        loader: type[ArgumentsProtocol] = args.load_args
        handler: Callable[[ArgumentsProtocol], int | None] = args.handler

        try:
            exit_code = handler(loader.from_args(args))
        except BrokenPipeError:
            sys.exit(141)
        except (ContreeError, ValueError, OSError) as exc:
            log.error("%s", exc)
            sys.exit(1)
        except KeyboardInterrupt:
            log.error("User interrupted")
            sys.exit(1)

    sys.exit(exit_code or 0)


if __name__ == "__main__":
    main()
