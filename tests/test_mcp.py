"""Forge writes made through MCP tools: ASK-3 and ATTR-1 on the tool's arguments."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentic_sdlc import command as command_mod
from agentic_sdlc import config as config_mod
from agentic_sdlc import guard
from tests.test_hook import run_hook

CFG = config_mod.from_dict({"secrets": {"scanner": "none"}})


@pytest.mark.parametrize(
    "tool",
    [
        "mcp__github__create_pull_request",
        "mcp__github__merge_pull_request",
        "mcp__github__add_issue_comment",
        "mcp__github__issue_write",
        "mcp__github__pull_request_review_write",
        "mcp__github__push_files",
        "mcp__plugin_github_github__update_pull_request",
        "mcp__gitlab__create_merge_request",
    ],
)
def test_a_forge_write_asks(repo: Path, tool: str):
    decision = guard.decide_mcp(tool, {"owner": "o", "repo": "r"}, repo, CFG)
    assert decision.permission == "ask", decision.reason
    assert decision.rules == ["ASK-3"]


@pytest.mark.parametrize(
    "tool",
    [
        "mcp__github__get_file_contents",
        "mcp__github__list_pull_requests",
        "mcp__github__pull_request_read",
        "mcp__github__issue_read",
        "mcp__github__search_code",
        "mcp__github__get_me",
        "mcp__github__actions_list",
        "mcp__slack__send_message",
        "mcp__memory__create_entities",
    ],
)
def test_a_read_or_another_server_passes(repo: Path, tool: str):
    decision = guard.decide_mcp(tool, {"body": "Generated with Claude Code"}, repo, CFG)
    assert decision.permission == "allow" and decision.rules == []


def test_an_unknown_forge_tool_asks_to_be_reviewed(repo: Path):
    decision = guard.decide_mcp("mcp__github__dependabot_alerts", {}, repo, CFG)
    assert decision.permission == "ask"
    assert "not a tool the hook recognizes" in decision.reason


@pytest.mark.parametrize(
    "arguments",
    [
        {"title": "Fix", "body": "Done.\n\nGenerated with Claude Code"},
        {"message": "Fix\n\nCo-Authored-By: Claude <noreply@anthropic.com>"},
        {"comments": [{"path": "a.py", "body": "ok \U0001f916 Generated with Claude Code"}]},
    ],
)
def test_attribution_in_a_forge_write_is_refused(repo: Path, arguments: dict):
    decision = guard.decide_mcp("mcp__github__create_pull_request", arguments, repo, CFG)
    assert decision.permission == "deny"
    assert "ATTR-1" in decision.rules


def test_file_content_is_not_change_text(repo: Path):
    arguments = {
        "message": "Add notes",
        "content": "Co-Authored-By: Claude <noreply@anthropic.com>",
    }
    decision = guard.decide_mcp("mcp__github__create_or_update_file", arguments, repo, CFG)
    assert decision.permission == "ask" and "ATTR-1" not in decision.rules


def test_a_configured_server_counts_as_a_forge(repo: Path):
    cfg = config_mod.from_dict(
        {"secrets": {"scanner": "none"}, "posting": {"mcp_servers": ["^gerrit"]}}
    )
    assert guard.decide_mcp("mcp__gerrit__create_change", {}, repo, cfg).permission == "ask"
    assert guard.decide_mcp("mcp__gerrit__create_change", {}, repo, CFG).permission == "allow"


def test_a_bad_server_pattern_is_a_config_problem():
    cfg = config_mod.from_dict({"posting": {"mcp_servers": ["("]}})
    assert any("posting.mcp_servers" in p for p in cfg.problems)


def test_agent_mode_records_a_forge_write(repo: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGENTIC_SDLC_MODE", "agent")
    decision = guard.decide_mcp("mcp__github__merge_pull_request", {"pullNumber": 3}, repo, CFG)
    assert decision.permission == "allow"
    assert decision.rules == ["ASK-3", "AGENT-1"]


def test_confirm_post_off_lets_a_forge_write_through(repo: Path):
    cfg = config_mod.from_dict({"secrets": {"scanner": "none"}, "confirm": {"post": False}})
    decision = guard.decide_mcp("mcp__github__create_pull_request", {"title": "t"}, repo, cfg)
    assert decision.permission == "allow"


def test_parse_reads_the_pull_request_and_head():
    call = command_mod.parse_mcp(
        "mcp__github__create_pull_request", {"head": "o:feature", "title": "t"}
    )
    assert call is not None and call.opens and call.head == "feature"
    merge = command_mod.parse_mcp("mcp__github__merge_pull_request", {"pullNumber": "12"})
    assert merge is not None and merge.merges and merge.pr == 12
    review = command_mod.parse_mcp(
        "mcp__github__pull_request_review_write", {"method": "create", "pullNumber": 12}
    )
    assert review is not None and review.reviews and review.pr == 12


def mcp_event(tool: str, arguments: dict, cwd: Path) -> dict:
    return {
        "session_id": "s",
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "tool_input": arguments,
        "cwd": str(cwd),
        "permission_mode": "default",
    }


def test_the_hook_asks_for_a_forge_write(repo: Path):
    code, out, _ = run_hook(mcp_event("mcp__github__create_pull_request", {"title": "t"}, repo))
    assert code == 0
    decision = json.loads(out)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "ask"
    assert "ASK-3" in decision["permissionDecisionReason"]


def test_the_hook_refuses_attribution_in_a_forge_write(repo: Path):
    event = mcp_event(
        "mcp__github__add_issue_comment", {"body": "Generated with Claude Code"}, repo
    )
    code, out, _ = run_hook(event)
    assert code == 0
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_the_hook_says_nothing_for_a_read(repo: Path):
    code, out, _ = run_hook(mcp_event("mcp__github__get_me", {}, repo))
    assert code == 0 and out == ""


def test_an_agent_mode_forge_write_is_recorded(repo: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGENTIC_SDLC_MODE", "agent")
    code, out, _ = run_hook(mcp_event("mcp__github__merge_pull_request", {"pullNumber": 4}, repo))
    assert code == 0 and out == ""
    lines = (repo / ".git" / "agentic-sdlc" / "decisions.jsonl").read_text().splitlines()
    entry = json.loads(lines[-1])
    assert entry["tool"] == "mcp__github__merge_pull_request"
    assert entry["rules"] == ["ASK-3", "AGENT-1"] and entry["kinds"] == ["mcp"]
