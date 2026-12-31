"""One green main-push run of ci.yml authorizes a release, so ci.yml must hold every check."""
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
REQUIRED_JOBS = {"lite", "public-privacy", "web", "container-real-docker", "team-proxy", "codeql", "test"}


def load(name):
    # PyYAML reads the bare key `on` as True.
    config = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    config["on"] = config.pop(True, config.get("on"))
    return config


def test_every_release_check_runs_on_every_main_push_and_pull_request():
    config = load("ci.yml")
    assert REQUIRED_JOBS <= config["jobs"].keys()
    assert set(config["on"]) == {"push", "pull_request"}
    for event in ("push", "pull_request"):
        assert "main" in config["on"][event]["branches"]
        assert set(config["on"][event]) == {"branches"}, "a path filter would skip release checks"


@pytest.mark.parametrize("name", sorted(REQUIRED_JOBS))
def test_a_failure_cannot_be_ignored_or_skipped(name):
    job = load("ci.yml")["jobs"][name]
    assert "if" not in job and "continue-on-error" not in job
    assert job["timeout-minutes"] <= 150
    for step in job["steps"]:
        assert "if" not in step and "continue-on-error" not in step


def test_platforms_languages_and_real_docker_are_covered():
    jobs = load("ci.yml")["jobs"]
    assert set(jobs["lite"]["strategy"]["matrix"]["os"]) == {"ubuntu-latest", "windows-latest"}
    assert set(jobs["codeql"]["strategy"]["matrix"]["language"]) == {"python", "javascript-typescript"}
    assert any(step.get("env", {}).get("BRAIN_TEST_REQUIRE_DOCKER") == "1"
               for step in jobs["container-real-docker"]["steps"])
    assert any("bash scripts/ci/test.sh" in step.get("run", "") for step in jobs["test"]["steps"])


def test_main_runs_are_never_cancelled_and_the_token_is_read_only():
    config = load("ci.yml")
    assert config["concurrency"]["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    assert config["permissions"] == {"contents": "read"}
    writers = {name for name, job in config["jobs"].items() if "write" in job.get("permissions", {}).values()}
    assert writers == {"codeql"}


def test_deploy_accepts_only_main_push_runs():
    script = (ROOT / "deploy" / "server_up.sh").read_text(encoding="utf-8")
    assert 'run.get("event") == "push" and run.get("head_branch") == "main"' in script
