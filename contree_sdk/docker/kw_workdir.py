"""`WORKDIR /path` - set the working directory for subsequent directives."""

from __future__ import annotations

import posixpath
from dataclasses import dataclass
from typing import ClassVar

from contree_client.models import InstanceResult

from contree_sdk.exceptions import DockerBuildError
from contree_sdk.session.base import or_none

from .context import AsyncBuildContext, BuildContext
from .keyword import DockerKeyword
from .kw_run import MaterializeKeyword, check_success


@dataclass(frozen=True, repr=False)
class WorkdirKeyword(DockerKeyword):
    NAME: ClassVar[str] = "WORKDIR"
    path: str = ""

    def __repr__(self) -> str:
        return f"WORKDIR {self.path}"

    @classmethod
    def parse(cls, args_text: str) -> WorkdirKeyword:
        raw = args_text.strip()
        if not raw:
            raise ValueError("WORKDIR requires a path")
        return cls(path=raw)

    def serialize(self) -> str:
        return f"WORKDIR {self.path}"

    def execute(self, ctx: BuildContext) -> None:
        target = ctx.substitute(self.path)
        if posixpath.isabs(target):
            ctx.workdir = posixpath.normpath(target)
        else:
            base = ctx.resolve_workdir()
            ctx.workdir = posixpath.normpath(posixpath.join(base, target))

        ctx.execute_directive(MaterializeKeyword())

    async def execute_async(self, ctx: AsyncBuildContext) -> None:
        target = ctx.substitute(self.path)
        if posixpath.isabs(target):
            ctx.workdir = posixpath.normpath(target)
        else:
            base = await ctx.resolve_workdir()
            ctx.workdir = posixpath.normpath(posixpath.join(base, target))
        await ctx.execute_directive(MaterializeKeyword())


def read_workdir_result(result: InstanceResult) -> str:
    check_success(result, ("pwd",), True)
    stdout = or_none(result.stdout)
    cwd = stdout.as_text().removesuffix("\n") if stdout is not None else ""
    if not cwd.startswith("/") or "\n" in cwd or "\x00" in cwd:
        raise DockerBuildError("image working directory probe returned no absolute path")
    return cwd
