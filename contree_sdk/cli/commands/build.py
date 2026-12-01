"""Build an image from a Dockerfile.

Reads the Dockerfile at the given path (default ``<CONTEXT>/Dockerfile``)
and applies each directive against an isolated build session keyed by
the absolute context path and connection scope. Repeated builds can reuse
matching layers from the SDK build history.

Supported directives (MVP): FROM (multistage via ``FROM ... AS name``),
RUN, COPY (including ``--from=<alias|index|image>``), ADD (local
files/dirs and http(s) URLs; no tar auto-extraction, no ``--from``),
WORKDIR, ENV, ARG, USER. Other Dockerfile directives parse cleanly but
are skipped with a warning (CMD, ENTRYPOINT, LABEL, EXPOSE, VOLUME,
STOPSIGNAL, MAINTAINER, HEALTHCHECK, ONBUILD, SHELL).

Multistage COPY transfers archives through the API without a guest shell.
Ownership changes and special mode bits require guest chown/chmod executables.
ARG values use one global namespace across stages. ENV and WORKDIR are saved
in image metadata, including directives after the final RUN.
"""

from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import dataclass, field
from pathlib import Path

from contree_sdk.cli import CLIENT, FORMATTER, SESSION_STORE, ArgumentsProtocol, SetupResult
from contree_sdk.cli.output import DefaultFormatter
from contree_sdk.cli.types import FLAGS
from contree_sdk.docker import BuildEvent
from contree_sdk.docker.context import BUILD_TIMEOUT_DEFAULT
from contree_sdk.docker.parser import make_session_key
from contree_sdk.images import sync_build_image
from contree_sdk.scope import StoreScope


logger = logging.getLogger(__name__)

EPILOG = """\
examples:
  contree build .
  contree build . --tag myimage:latest
  contree build --dockerfile ./Dockerfile.test ./app
  contree build --build-arg VERSION=1.2 .
  contree build --no-cache .

for coding agents:
  mutating command, may create operations against the API
  build history is scoped by context path, endpoint, project and credential
  use --no-cache to bypass cached layers and rebuild from scratch
  multistage supported: FROM ... AS name + COPY --from=<name|index|image>
  COPY transfers directories through the API without a guest shell
  non-default ownership and special mode bits need guest chown/chmod
"""


@dataclass(frozen=True)
class BuildArgs(ArgumentsProtocol):
    context: str = "."
    dockerfile: str = ""
    tag: str = ""
    build_args: tuple[str, ...] = field(default_factory=tuple)
    no_cache: bool = False
    timeout: int = BUILD_TIMEOUT_DEFAULT

    @classmethod
    def from_args(cls, ns: argparse.Namespace) -> BuildArgs:
        return cls(
            context=ns.context or ".",
            dockerfile=ns.dockerfile or "",
            tag=ns.tag or "",
            build_args=tuple(ns.build_arg or ()),
            no_cache=bool(ns.no_cache),
            timeout=ns.timeout,
        )


def setup_parser(p: argparse.ArgumentParser) -> SetupResult:
    p.add_argument(
        "context",
        nargs="?",
        default=".",
        help="Build context directory",
    )
    p.add_argument(
        *FLAGS["dockerfile"],
        default="",
        metavar="PATH",
        help="Dockerfile path (default: <context>/Dockerfile)",
    )
    p.add_argument(
        *FLAGS["tag_name"],
        default="",
        metavar="NAME[:TAG]",
        help="Tag the final image",
    )
    p.add_argument(
        *FLAGS["build_arg"],
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Build-time variable (repeatable)",
    )
    p.add_argument(
        *FLAGS["no_cache"],
        action="store_true",
        help="Ignore cached layers and rebuild",
    )
    p.add_argument(
        *FLAGS["timeout"],
        type=int,
        default=BUILD_TIMEOUT_DEFAULT,
        help="Timeout in seconds for each build instance",
    )
    return cmd_build, BuildArgs


def cmd_build(args: BuildArgs) -> int | None:
    context_dir = Path(args.context).expanduser().resolve()
    client = CLIENT.get()
    formatter = FORMATTER.get()
    session_id = f"{make_session_key(context_dir)}:{StoreScope.from_client(client).digest}"

    def show_event(event: BuildEvent) -> None:
        if event.type == "step_started":
            logger.info("%s", event.step.keyword)
        elif event.type == "cache_hit":
            logger.info("Cached %s as %s", event.step.keyword, event.image_after)
        elif event.type == "operation_started":
            logger.info("Started operation %s", event.operation_uuid)
        elif event.type in {"stdout", "stderr"}:
            stream = sys.stdout if event.type == "stdout" and isinstance(formatter, DefaultFormatter) else sys.stderr
            stream.buffer.write(event.data)
            stream.buffer.flush()

    try:
        image = sync_build_image(
            context_dir,
            dockerfile=Path(args.dockerfile).expanduser() if args.dockerfile else None,
            tag=args.tag or None,
            build_args=parse_build_args(args.build_args),
            no_cache=args.no_cache,
            timeout=args.timeout,
            session_id=session_id,
            store=SESSION_STORE.get().backend,
            client=client,
            on_event=show_event,
        )
    except Exception as exc:
        logger.error("build failed: %s", exc)
        return 1
    formatter(image=image, tag=args.tag, session=session_id)
    formatter.flush()
    return None


def parse_build_args(items: tuple[str, ...]) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise ValueError(f"--build-arg expected KEY=VALUE, got {item!r}")
        k, _, v = item.partition("=")
        out[k] = v
    return out
