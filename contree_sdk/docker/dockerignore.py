"""Parse and match `.dockerignore` rules against build-context paths.

Rules are matched in order against POSIX-style paths relative to the context
root. The last matching rule wins (`!` re-includes a previously ignored
path). Globs: `*` matches anything except `/`, `**` matches zero or more
path components, `?` matches one character, `[...]` is a character class.
Rules also match parent paths. A later exception can re-include a child
below an excluded directory.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class DockerignoreRule:
    """One compiled `.dockerignore` line."""

    negate: bool
    regex: re.Pattern[str]
    raw: str


def parse_dockerignore(context_dir: Path) -> tuple[DockerignoreRule, ...]:
    path = context_dir / ".dockerignore"
    if not path.is_file():
        return ()
    rules: list[DockerignoreRule] = []
    for raw_line in path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        negate = line.startswith("!")
        if negate:
            line = line[1:].strip()
        rules.append(DockerignoreRule(negate=negate, regex=ignored_pattern(line), raw=raw_line))
    return tuple(rules)


def is_ignored(rel_path: str, rules: tuple[DockerignoreRule, ...]) -> bool:
    """Apply ordered rules to the path and its parents; the last match wins.

    Returns:
        Whether the last matching rule excludes this path.

    """
    parts = rel_path.split("/")
    candidates = ["/".join(parts[:index]) for index in range(1, len(parts) + 1)]
    ignored = False
    for rule in rules:
        if any(rule.regex.fullmatch(candidate) for candidate in candidates):
            ignored = not rule.negate
    return ignored


def may_include_descendants(rel_path: str, rules: tuple[DockerignoreRule, ...]) -> bool:
    """Check whether a later exception can reach inside an ignored directory.

    Returns:
        Whether traversal can find an included descendant.

    """
    parts = rel_path.split("/")
    candidates = ["/".join(parts[:index]) for index in range(1, len(parts) + 1)]
    last_match = -1
    for index, rule in enumerate(rules):
        if any(rule.regex.fullmatch(candidate) for candidate in candidates):
            last_match = index
    if last_match < 0 or rules[last_match].negate:
        return True
    return any(
        rule.negate and pattern_may_match_descendant(rule.raw.strip()[1:].strip(), rel_path)
        for rule in rules[last_match + 1 :]
    )


def pattern_may_match_descendant(pattern: str, rel_path: str) -> bool:
    """Compare fixed components; retain ambiguous patterns that can cross '/'.

    Returns:
        Whether the pattern can match a descendant of the path.

    """
    components = pattern.strip("/").split("/")
    for pattern_part, path_part in zip(components, rel_path.split("/"), strict=False):
        unfinished_class = any("]" not in suffix for suffix in pattern_part.split("[")[1:])
        if "**" in pattern_part or unfinished_class:
            return True
        if ignored_pattern(pattern_part).fullmatch(path_part) is None:
            return False
    return True


def ignored_pattern(line: str) -> re.Pattern[str]:
    # trailing / = dir+contents, ** = any path depth, * = one segment, ? = one char, [...] = class
    is_dir = line.endswith("/")
    if is_dir:
        line = line.rstrip("/")
    line = line.lstrip("/")

    out: list[str] = []
    i = 0
    while i < len(line):
        match line[i : i + 3], line[i : i + 2], line[i]:
            case ("**/", _, _):
                out.append("(?:.*/)?")
                i += 3
            case (_, "**", _):
                out.append(".*")
                i += 2
            case (_, _, "*"):
                out.append("[^/]*")
                i += 1
            case (_, _, "?"):
                out.append("[^/]")
                i += 1
            case (_, _, "["):
                end = line.find("]", i + 1)
                if end == -1:
                    out.append(re.escape("["))
                    i += 1
                else:
                    out.append(line[i : end + 1])
                    i = end + 1
            case (_, _, "/"):
                out.append("/")
                i += 1
            case (_, _, ch):
                out.append(re.escape(ch))
                i += 1

    regex = "".join(out)
    if is_dir:
        regex += "(?:/.*)?"
    return re.compile(regex)
