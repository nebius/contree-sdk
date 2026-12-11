from uuid import uuid4

import pytest


pytest.importorskip("harbor")

from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths

from contree_sdk.harbor import ConTreeEnvironment


@pytest.mark.parametrize("target", ["/directory-upload", "/"], ids=["child", "root"])
async def test_upload_dir_preserves_tree_in_running_vm(tmp_path, record_property, target):
    environment_dir = tmp_path / "environment"
    environment_dir.mkdir()
    (environment_dir / "directory-upload-startup.txt").write_text("startup-ok\n", encoding="utf-8")
    source = tmp_path / "upload"
    source.mkdir()
    helper = source / "helper.sh"
    helper.write_text("#!/bin/sh\nprintf 'helper-ok\\n'\n", encoding="utf-8", newline="\n")
    helper.chmod(0o755)
    empty = source / "empty"
    empty.mkdir(mode=0o750)
    empty.chmod(0o750)
    (source / "relative-helper").symlink_to("helper.sh")
    nested = source / "existing"
    nested.mkdir()
    (nested / "alias").symlink_to("../helper.sh")

    environment = ConTreeEnvironment(
        environment_dir=environment_dir,
        environment_name="directory-upload",
        session_id=f"directory-upload-{uuid4().hex}",
        trial_paths=TrialPaths(trial_dir=tmp_path / "trial"),
        task_env_config=EnvironmentConfig(docker_image="ubuntu:24.04", workdir="/", cpus=1, memory_mb=512),
    )
    try:
        await environment.start(force_build=False)
        if target != "/":
            created = await environment.exec(f"mkdir -m 0711 {target}")
            assert created.return_code == 0, created.stderr
        setup = await environment.exec(
            'test "$(cat /directory-upload-startup.txt)" = startup-ok && '
            "printf 'keep me\\n' > unrelated.txt && touch helper.sh && mkdir existing && "
            "printf 'keep nested\\n' > existing/unrelated.txt && stat -c '%a' .",
            cwd=target,
        )
        assert setup.return_code == 0, setup.stderr
        assert setup.stdout is not None
        original_mode = setup.stdout.strip()
        assert original_mode.isdecimal()
        await environment.upload_dir(source, target)
        result = await environment.exec(
            f"""set -eu
test "$(stat -c '%a' .)" = {original_mode}
test "$(stat -c '%a' helper.sh)" = 755
test -d empty
test "$(stat -c '%a' empty)" = 750
test -z "$(ls -A empty)"
test -L relative-helper
test "$(readlink relative-helper)" = helper.sh
test "$(readlink existing/alias)" = ../helper.sh
printf 'keep me\\n' | cmp - unrelated.txt
printf 'keep nested\\n' | cmp - existing/unrelated.txt
./helper.sh
./relative-helper
./existing/alias
""",
            cwd=target,
        )
        record_property("guest_stdout", result.stdout)
        assert result.return_code == 0, result.stderr
        assert result.stdout == "helper-ok\n" * 3
    finally:
        await environment.stop()
