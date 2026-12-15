from collections.abc import Callable
from pathlib import Path

import pytest
from harbor.models.trial.config import AgentConfig, EnvironmentConfig, TaskConfig, TrialConfig
from harbor.trial.trial import Trial


async def run_oracle_trial(name: str, tmp_path: Path, record_property: Callable[[str, str], None]) -> None:
    config = TrialConfig(
        task=TaskConfig(path=Path(__file__).with_name("tasks") / name),
        agent=AgentConfig(name="oracle"),
        environment=EnvironmentConfig(import_path="contree_sdk.harbor:ConTreeEnvironment"),
        trials_dir=tmp_path / "trials",
        trial_name=name,
    )
    artifacts = config.trials_dir / name
    record_property("harbor_artifacts", str(artifacts))
    trial = await Trial.create(config)
    result = await trial.run()
    if result.exception_info is not None:
        pytest.fail(f"{result.exception_info}\nArtifacts: {artifacts}")
    if result.verifier_result is None or result.verifier_result.rewards != {"reward": 1.0}:
        pytest.fail(f"Unexpected verifier result: {result.verifier_result}\nArtifacts: {artifacts}")
