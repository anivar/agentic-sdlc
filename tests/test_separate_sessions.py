"""REVIEW-13: the session that opened a pull request does not merge it unreviewed."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from agentic_sdlc import config as config_mod
from agentic_sdlc import guard, record
from tests.conftest import git

HOOK = Path(__file__).resolve().parent.parent / "src" / "agentic_sdlc" / "hook.py"
ON = {"secrets": {"scanner": "none"}, "review": {"separate_sessions": True}}


@pytest.fixture
def agent_repo(repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("AGENTIC_SDLC_MODE", "agent")
    (repo / ".agentic-sdlc.json").write_text(json.dumps(ON), encoding="utf-8")
    git(repo, "checkout", "-q", "-b", "feature")
    return repo


def cfg() -> config_mod.Config:
    return config_mod.from_dict(ON)


def merge(repo: Path, command: str, session: str) -> guard.Decision:
    return guard.decide(command, repo, cfg(), session=session)


def test_the_author_cannot_merge_unreviewed(agent_repo: Path):
    record.append_act(agent_repo, "open", 12, "feature", "author")
    decision = merge(agent_repo, "gh pr merge 12 --squash", "author")
    assert decision.permission == "deny" and "REVIEW-13" in decision.rules


def test_a_self_review_does_not_count(agent_repo: Path):
    record.append_act(agent_repo, "open", 12, "feature", "author")
    record.append_act(agent_repo, "review", 12, "", "author")
    assert merge(agent_repo, "gh pr merge 12", "other").permission == "deny"


def test_a_review_from_another_session_lets_the_author_merge(agent_repo: Path):
    record.append_act(agent_repo, "open", 12, "feature", "author")
    record.append_act(agent_repo, "review", 12, "", "reviewer")
    decision = merge(agent_repo, "gh pr merge 12 --squash", "author")
    assert decision.permission == "allow", decision.reason


def test_a_review_by_branch_counts(agent_repo: Path):
    record.append_act(agent_repo, "open", 12, "feature", "author")
    record.append_act(agent_repo, "review", None, "feature", "reviewer")
    assert merge(agent_repo, "gh pr merge --squash", "author").permission == "allow"


def test_a_request_nobody_here_opened_needs_another_session(agent_repo: Path):
    assert merge(agent_repo, "gh pr merge 7", "merger").permission == "deny"
    record.append_act(agent_repo, "review", 7, "", "merger")
    assert merge(agent_repo, "gh pr merge 7", "merger").permission == "deny"
    record.append_act(agent_repo, "review", 7, "", "someone")
    assert merge(agent_repo, "gh pr merge 7", "merger").permission == "allow"


def test_no_session_id_is_refused(agent_repo: Path):
    decision = merge(agent_repo, "gh pr merge 12", "")
    assert decision.permission == "deny" and "no session id" in decision.reason


def test_an_unknown_branch_is_refused(agent_repo: Path):
    decision = merge(agent_repo, "gh pr merge other-branch", "s")
    assert decision.permission == "deny" and "by number" in decision.reason


def test_off_by_default_and_in_confirm_mode(repo: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGENTIC_SDLC_MODE", "agent")
    plain = config_mod.from_dict({"secrets": {"scanner": "none"}})
    assert guard.decide("gh pr merge 12", repo, plain, session="s").permission == "allow"
    monkeypatch.setenv("AGENTIC_SDLC_MODE", "confirm")
    assert guard.decide("gh pr merge 12", repo, cfg(), session="s").permission == "ask"


def test_an_mcp_merge_is_checked(agent_repo: Path):
    record.append_act(agent_repo, "open", 5, "feature", "author")
    tool = "mcp__github__merge_pull_request"
    denied = guard.decide_mcp(tool, {"pullNumber": 5}, agent_repo, cfg(), session="author")
    assert denied.permission == "deny" and "REVIEW-13" in denied.rules
    record.append_act(agent_repo, "review", 5, "", "reviewer")
    allowed = guard.decide_mcp(tool, {"pullNumber": 5}, agent_repo, cfg(), session="author")
    assert allowed.permission == "allow"


def hook(event: dict, *argv: str) -> tuple[int, str, str]:
    result = subprocess.run(
        [sys.executable, str(HOOK), *argv],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode, result.stdout, result.stderr


def bash(command: str, cwd: Path, session: str, response: object = None) -> dict:
    return {
        "session_id": session,
        "tool_use_id": f"{session}-{command[:20]}",
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "tool_response": response,
        "cwd": str(cwd),
        "permission_mode": "default",
    }


def test_the_hook_records_who_opened_and_reviewed(agent_repo: Path):
    opened = bash(
        "gh pr create --title t --body b",
        agent_repo,
        "author",
        {"stdout": "https://github.com/o/r/pull/31\n"},
    )
    assert hook(opened)[0] == 0
    assert hook(opened, "--post")[0] == 0
    code, out, _ = hook(bash("gh pr merge 31 --squash", agent_repo, "author"))
    assert code == 0 and json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"
    review = bash("gh pr review 31 --comment -b looks-right", agent_repo, "reviewer")
    hook(review)
    hook(review, "--post")
    code, out, _ = hook(bash("gh pr merge 31 --squash", agent_repo, "author"))
    assert code == 0 and out == ""
    acts = record.read_acts(agent_repo)
    assert [(a["act"], a["pr"], a["session"]) for a in acts] == [
        ("open", 31, "author"),
        ("review", 31, "reviewer"),
    ]
