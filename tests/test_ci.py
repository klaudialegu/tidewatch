"""The CI workflow keeps running every check on pull requests and on main."""

from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"


def load() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())


def test_ci_runs_on_pull_requests_and_main():
    doc = load()
    triggers = doc.get("on", doc.get(True))  # YAML 1.1 reads a bare `on` key as True
    assert "pull_request" in triggers
    assert triggers["push"]["branches"] == ["main"]
    assert doc["permissions"] == {"contents": "read"}


def test_ci_runs_tests_lint_and_secrets_scan():
    steps = load()["jobs"]["checks"]["steps"]
    commands = "\n".join(step.get("run", "") for step in steps)
    for needed in (
        "uv sync --locked",
        "uv run pytest",
        "uv run ruff check .",
        "uv run ruff format --check .",
        "sha256sum -c",
        "./gitleaks git",
    ):
        assert needed in commands, needed
    lab = [s for s in steps if s.get("working-directory") == "lab/agent"]
    assert lab and "uv run pytest" in lab[0]["run"]
    checkout = next(s for s in steps if s.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["fetch-depth"] == 0  # full history for the secrets scan
