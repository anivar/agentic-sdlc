"""The workflows' pins: what a comment, an input or a second file repeats must agree with the pin."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = sorted((ROOT / ".github/workflows").glob("*.yml"))
CONVENTIONS = (ROOT / ".github/workflows/conventions.yml").read_text(encoding="utf-8")
GITLAB = (ROOT / "skills/setup-conventions/assets/gitlab-ci.yml").read_text(encoding="utf-8")


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_every_action_is_pinned_by_commit_sha(path: Path):
    uses = re.findall(r"^\s*(?:- )?uses: (.+)$", path.read_text(encoding="utf-8"), re.M)
    for line in uses:
        assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+", line), (path.name, line)


def test_the_scanner_version_is_the_action_version_in_both_forges():
    # The action only starts the image named by its version input: raising the sha alone, as an
    # update bot does, leaves the old scanner running.
    action = re.search(r"trufflesecurity/trufflehog@[0-9a-f]{40} # v(\S+)", CONVENTIONS)
    image = re.search(r"^\s+version: (\S+)@(sha256:[0-9a-f]{64})$", CONVENTIONS, re.M)
    gitlab = re.search(r"trufflesecurity/trufflehog:(\S+)@(sha256:[0-9a-f]{64})", GITLAB)
    assert action and image and gitlab
    assert action.group(1) == image.group(1)
    assert image.groups() == gitlab.groups()


def test_the_checks_run_at_the_commit_of_the_workflow_unless_the_caller_says_otherwise():
    assert "ref: ${{ inputs.ref || job.workflow_sha }}" in CONVENTIONS
    assert "default: main" not in CONVENTIONS


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_python_ignores_the_checkout_and_the_environment(path: Path):
    # -I: neither a module in the checked-out change nor PYTHONPATH can replace the checks.
    text = path.read_text(encoding="utf-8")
    assert not re.search(r"python3 (?!-I )\S*src/agentic_sdlc/", text)
    assert not re.search(r'python3 "\$TOOL', text)


def test_the_ruleset_requires_the_gate_jobs_from_github_actions():
    ruleset = json.loads((ROOT / "rulesets/main-protected.json").read_text(encoding="utf-8"))
    checks = next(r for r in ruleset["rules"] if r["type"] == "required_status_checks")
    required = checks["parameters"]["required_status_checks"]
    assert {c["integration_id"] for c in required} == {15368}
    gate = (ROOT / ".github/workflows/gate.yml").read_text(encoding="utf-8")
    names = set(re.findall(r"^    name: (.+)$", gate, re.M)) - {"tests ${{ matrix.python }}"}
    assert names | {"tests 3.9", "tests 3.14"} <= {c["context"] for c in required}
