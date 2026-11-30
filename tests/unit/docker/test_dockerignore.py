import pytest

from contree_sdk.docker.dockerignore import ignored_pattern, is_ignored, may_include_descendants, parse_dockerignore
from contree_sdk.docker.local_context import LocalContext


# -- ignored_pattern --


@pytest.mark.parametrize(
    ("pattern", "subject", "expected"),
    [
        ("foo", "foo", True),
        ("foo", "bar", False),
        ("foo", "foo/bar", False),  # bare pattern, no subpath match
        ("foo", "sub/foo", False),  # bare pattern is anchored to the context root, not any depth
        ("foo/", "foo/bar", True),
        ("foo/", "foo", True),  # trailing slash also matches the bare dir name
        ("*.log", "x.log", True),
        ("*.log", "sub/x.log", False),  # * does not cross /
        ("**/*.log", "x.log", True),
        ("**/*.log", "a/x.log", True),
        ("**/*.log", "a/b/x.log", True),
        ("src/**", "src/a/b.c", True),
        ("src/**", "src/a.txt", True),
        ("a/**/b", "a/b", True),
        ("a/**/b", "a/x/b", True),
        ("a/**/b", "a/x/y/b", True),
        ("a?b", "axb", True),
        ("a?b", "ab", False),
        ("file[12]", "file1", True),
        ("file[12]", "file3", False),
        ("sub/secret.txt", "sub/secret.txt", True),
        ("sub/secret.txt", "other/sub/secret.txt", False),  # a "/" in the pattern stays root-anchored
    ],
)
def test_ignored_pattern_matches(pattern, subject, expected):
    regex = ignored_pattern(pattern)
    assert bool(regex.fullmatch(subject)) is expected


# -- parse_dockerignore --


def test_missing_file_returns_empty(tmp_path):
    assert parse_dockerignore(tmp_path) == ()


def test_comments_and_blank_lines_skipped(tmp_path):
    (tmp_path / ".dockerignore").write_text("# header\n\nfoo\n  # indented comment kept as literal? no\n!bar\n")
    rules = parse_dockerignore(tmp_path)
    # "  # indented" is not a comment in Docker; we follow a simple lstrip-then-startswith("#")
    # check, so after strip it becomes "# indented comment..." which IS treated as a comment.
    assert len(rules) == 2
    assert rules[0].raw.strip() == "foo"
    assert rules[1].negate is True


def test_negation_then_match(tmp_path):
    (tmp_path / ".dockerignore").write_text("*.log\n!keep.log\n")
    rules = parse_dockerignore(tmp_path)
    assert is_ignored("x.log", rules) is True
    assert is_ignored("keep.log", rules) is False


def test_match_order_last_wins(tmp_path):
    (tmp_path / ".dockerignore").write_text("!keep.log\n*.log\n")
    rules = parse_dockerignore(tmp_path)
    # *.log comes after !keep.log so keep.log gets re-ignored
    assert is_ignored("keep.log", rules) is True


# LocalContext walk + .dockerignore integration


def test_dockerignore_filters_dir_walk(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("ok")
    (tmp_path / "src" / "ignore.log").write_text("nope")
    (tmp_path / ".dockerignore").write_text("**/*.log\n")

    local = LocalContext.from_dir(tmp_path)
    mapped = local.collect(("src",), "/app", uid=0, gid=0, mode_override=None)
    paths = sorted(m.instance_path for m in mapped)
    assert paths == ["/app/app.py"]


def test_dockerignore_bare_pattern_is_root_anchored(tmp_path):
    # a bare pattern with no "/" only excludes the name at the context root, matching
    # Docker's documented .dockerignore behavior - "**/secret.txt" is required for any depth
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "secret.txt").write_text("classified")
    (tmp_path / "sub" / "app.py").write_text("ok")
    (tmp_path / ".dockerignore").write_text("secret.txt\n")

    local = LocalContext.from_dir(tmp_path)
    mapped = local.collect(("sub",), "/app", uid=0, gid=0, mode_override=None)
    paths = sorted(m.instance_path for m in mapped)
    assert paths == ["/app/app.py", "/app/secret.txt"]


def test_dockerignore_double_star_pattern_excludes_nested_file(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "secret.txt").write_text("classified")
    (tmp_path / "sub" / "app.py").write_text("ok")
    (tmp_path / ".dockerignore").write_text("**/secret.txt\n")

    local = LocalContext.from_dir(tmp_path)
    mapped = local.collect(("sub",), "/app", uid=0, gid=0, mode_override=None)
    paths = sorted(m.instance_path for m in mapped)
    assert paths == ["/app/app.py"]


def test_dockerignore_blocks_file_source(tmp_path):
    (tmp_path / "secret.env").write_text("token=hi")
    (tmp_path / ".dockerignore").write_text("*.env\n")

    local = LocalContext.from_dir(tmp_path)
    mapped = local.collect(("secret.env",), "/app.env", uid=0, gid=0, mode_override=None)
    assert mapped == []


def test_default_excludes_still_apply(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("x")
    (tmp_path / "app.py").write_text("ok")

    local = LocalContext.from_dir(tmp_path)
    mapped = local.collect((".",), "/app/", uid=0, gid=0, mode_override=None)
    paths = sorted(m.instance_path for m in mapped)
    # .git filtered out by DEFAULT_EXCLUDES
    assert all(".git" not in p for p in paths)
    assert "/app/app.py" in paths


def test_negation_reincludes(tmp_path):
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "keep.log").write_text("k")
    (tmp_path / "logs" / "junk.log").write_text("j")
    (tmp_path / ".dockerignore").write_text("logs/*.log\n!logs/keep.log\n")

    local = LocalContext.from_dir(tmp_path)
    mapped = local.collect(("logs",), "/dest", uid=0, gid=0, mode_override=None)
    paths = sorted(m.instance_path for m in mapped)
    assert paths == ["/dest/keep.log"]


def test_source_escaping_context_raises(tmp_path):
    local = LocalContext.from_dir(tmp_path)
    with pytest.raises(ValueError, match="escapes context"):
        local.collect(("../outside",), "/dst", uid=0, gid=0, mode_override=None)


def test_source_escaping_context_via_sibling_prefix_raises(tmp_path):
    # tmp_path.name + "-evil" shares tmp_path's string prefix but is NOT a subdirectory -
    # a naive `str(host_path).startswith(str(root))` check would wrongly accept this.
    sibling = tmp_path.parent / f"{tmp_path.name}-evil"
    sibling.mkdir()
    (sibling / "secret.txt").write_text("classified")

    local = LocalContext.from_dir(tmp_path)
    with pytest.raises(ValueError, match="escapes context"):
        local.collect((f"../{tmp_path.name}-evil/secret.txt",), "/dst", uid=0, gid=0, mode_override=None)


def test_symlink_escaping_context_is_skipped(tmp_path):
    outside = tmp_path.parent / f"{tmp_path.name}-outside-target.txt"
    outside.write_text("outside content")

    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "safe.txt").write_text("safe")
    (src_dir / "evil_link").symlink_to(outside)

    local = LocalContext.from_dir(tmp_path)
    mapped = local.collect(("src",), "/dst", uid=0, gid=0, mode_override=None)
    paths = sorted(m.instance_path for m in mapped)
    assert paths == ["/dst/safe.txt"]


def test_missing_source_raises(tmp_path):
    local = LocalContext.from_dir(tmp_path)
    with pytest.raises(FileNotFoundError, match="not found"):
        local.collect(("nope.txt",), "/dst", uid=0, gid=0, mode_override=None)


def test_mode_override_applies_to_file(tmp_path):
    (tmp_path / "a.sh").write_text("echo hi")
    local = LocalContext.from_dir(tmp_path)
    mapped = local.collect(("a.sh",), "/a.sh", uid=0, gid=0, mode_override=0o755)
    assert mapped[0].mode == 0o755


@pytest.mark.parametrize("parent_pattern", ["assets", "assets/"])
def test_later_exception_overrides_ignored_parent(tmp_path, parent_pattern):
    (tmp_path / ".dockerignore").write_text(f"{parent_pattern}\n!assets/keep.txt\n")
    rules = parse_dockerignore(tmp_path)
    assert not is_ignored("assets/keep.txt", rules)
    assert is_ignored("assets/drop.txt", rules)
    assert is_ignored("assets", rules)


def test_later_parent_rule_overrides_file_exception(tmp_path):
    (tmp_path / ".dockerignore").write_text("!assets/keep.txt\nassets\n")
    rules = parse_dockerignore(tmp_path)
    assert is_ignored("assets/keep.txt", rules)
    assert not may_include_descendants("assets", rules)


def test_reincluded_parent_applies_to_descendants(tmp_path):
    (tmp_path / ".dockerignore").write_text("assets\n!assets/public\n")
    rules = parse_dockerignore(tmp_path)
    assert not is_ignored("assets/public/keep.txt", rules)
    assert is_ignored("assets/private/drop.txt", rules)


@pytest.mark.parametrize(
    ("exception", "expected"),
    [
        ("tree/keep.log", False),
        ("tree/cache*/keep.txt", False),
        ("tree/volume-data/keep.txt", True),
        ("tree/*-data/keep.txt", True),
        ("tree/vol?me-data/keep.txt", True),
        ("tree/[cv]olume-data/keep.txt", True),
        ("tree/[cx]olume-data/keep.txt", False),
        ("tree/**/keep.txt", True),
        ("**/keep.txt", True),
    ],
)
def test_descendant_exception_must_reach_the_ignored_directory(tmp_path, exception, expected):
    (tmp_path / ".dockerignore").write_text(f"tree/volume-data/\n!{exception}\n")
    assert may_include_descendants("tree/volume-data", parse_dockerignore(tmp_path)) is expected


def test_character_class_crossing_separator_is_not_pruned(tmp_path):
    (tmp_path / ".dockerignore").write_text("tree/a/\n!tree/[a][b/c]keep.txt\n")
    rules = parse_dockerignore(tmp_path)
    assert not is_ignored("tree/a/keep.txt", rules)
    assert may_include_descendants("tree/a", rules)
