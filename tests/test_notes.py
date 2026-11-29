"""The note after an agent-mode decision: the agent hears which rule the record kept."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parent.parent / "src" / "agentic_sdlc" / "hook.py"


def hook(event: dict, *argv: str) -> tuple[int, str]:
    result = subprocess.run(
        [sys.executable, str(HOOK), *argv],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode, result.stdout


def event(tool: str, tool_input: dict, cwd: Path, **extra: object) -> dict:
    return {
        "session_id": "s",
        "tool_use_id": "toolu_1",
        "tool_name": tool,
        "tool_input": tool_input,
        "cwd": str(cwd),
        "permission_mode": "default",
        **extra,
    }


@pytest.fixture
def agent_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTIC_SDLC_MODE", "agent")


def test_the_agent_hears_which_rule_was_recorded(repo: Path, agent_mode: None):
    call = event("mcp__github__create_pull_request", {"title": "t", "body": "b"}, repo)
    assert hook(call) == (0, "")
    code, out = hook(call, "--post")
    assert code == 0
    context = json.loads(out)["hookSpecificOutput"]
    assert context["hookEventName"] == "PostToolUse"
    assert "ASK-3" in context["additionalContext"] and "AGENT-1" in context["additionalContext"]
    assert hook(call, "--post") == (0, ""), "the note is said once"


def test_a_shell_post_gets_the_note(repo: Path, agent_mode: None):
    call = event("Bash", {"command": "gh issue comment 1 --body hi"}, repo)
    assert hook(call) == (0, "")
    _, out = hook(call, "--post")
    assert "ASK-3" in json.loads(out)["hookSpecificOutput"]["additionalContext"]


def test_a_plain_call_gets_no_note(repo: Path, agent_mode: None):
    call = event("Bash", {"command": "git status"}, repo)
    assert hook(call) == (0, "")
    assert hook(call, "--post") == (0, "")


def test_confirm_mode_gets_no_note(repo: Path):
    call = event("mcp__github__create_pull_request", {"title": "t"}, repo)
    hook(call)
    assert hook(call, "--post") == (0, "")


def test_codex_gets_no_note(repo: Path, agent_mode: None):
    call = event("Bash", {"command": "gh issue comment 1 --body hi"}, repo, turn_id="t1")
    assert hook(call) == (0, "")
    assert hook(call, "--post") == (0, "")
