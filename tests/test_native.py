"""The export to each agent's own policy: it names only what the guard already refuses."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from agentic_sdlc import cli, guard, native
from agentic_sdlc import config as config_mod

CFG = config_mod.from_dict(
    {"secrets": {"scanner": "none"}, "protected_branches": ["main", "release"]}
)


@pytest.mark.parametrize("rule", native.command_rules(CFG), ids=lambda r: r.example)
def test_every_exported_command_is_one_the_guard_refuses(repo: Path, rule: native.CommandRule):
    decision = guard.decide(rule.example, repo, CFG)
    assert decision.permission == "deny", decision.reason
    assert rule.rule in decision.rules


def test_an_exact_rule_leaves_the_narrowed_form_alone(repo: Path):
    assert guard.decide("git add -A src/", repo, CFG).permission != "deny"
    assert "Bash(git add -A)" in native.claude_settings(CFG)["permissions"]["deny"]
    assert "Bash(git add -A *)" not in native.claude_settings(CFG)["permissions"]["deny"]


def test_claude_file_rules_follow_the_mode(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGENTIC_SDLC_MODE", "agent")
    agent = native.claude_settings(CFG)["permissions"]
    assert "Read(.env)" in agent["deny"] and "Edit(.agentic-sdlc.json)" in agent["deny"]
    assert "ask" not in agent
    monkeypatch.setenv("AGENTIC_SDLC_MODE", "confirm")
    confirm = native.claude_settings(CFG)["permissions"]
    assert "Read(.env)" in confirm["ask"] and "Read(.env)" not in confirm["deny"]


def test_example_files_stay_readable():
    for pattern in native.SECRET_READS:
        assert not re.fullmatch(pattern.replace(".", r"\.").replace("*", ".*"), ".env.example")


def test_a_secret_outside_the_project_is_covered():
    # A bare name matches only under the working directories, so ~/.ssh/id_rsa needs //**.
    deny = native.claude_settings(config_mod.from_dict({"mode": "agent"}))["permissions"]
    rules = deny["deny"] + deny.get("ask", [])
    for name in ("id_rsa", ".aws/credentials", ".codex/auth.json", ".config/gh/hosts.yml"):
        assert f"Read({name})" in rules and f"Read(//**/{name})" in rules, name


def test_the_guards_own_files_are_edit_rules():
    for path in (
        "~/.claude/settings.json",
        ".mcp.json",
        ".git/agentic-sdlc/**",
        ".git/config.worktree",
        ".codex/rules/**",
    ):
        assert path in native.GUARD_EDITS


def test_the_protected_branches_come_from_the_config():
    deny = native.claude_settings(CFG)["permissions"]["deny"]
    assert "Bash(git push --force origin release *)" in deny


def test_codex_rules_carry_the_rule_and_an_example():
    text = native.codex_rules(CFG)
    assert text.count("prefix_rule(") == sum(r.open_ended for r in native.command_rules(CFG))
    assert '"git", "push", "--force", "origin", "main"' in text
    assert "PUSH-1: No force push to a protected branch" in text
    assert '"git", "add", "-A"' not in text


@pytest.mark.skipif(shutil.which("codex") is None, reason="codex is not installed")
def test_codex_loads_the_rules(tmp_path: Path):
    rules = tmp_path / "agentic-sdlc.rules"
    rules.write_text(native.codex_rules(CFG), encoding="utf-8")
    result = subprocess.run(
        [
            "codex",
            "execpolicy",
            "check",
            "--rules",
            str(rules),
            "--",
            "git",
            "push",
            "-f",
            "origin",
            "main",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert "forbidden" in result.stdout + result.stderr, result.stdout + result.stderr


def test_the_cli_prints_the_export(repo: Path, capsys):
    assert cli.main(["export", "--target", "claude", "--dir", str(repo)]) == 0
    assert (
        "Bash(git push --force origin main *)"
        in json.loads(capsys.readouterr().out)["permissions"]["deny"]
    )
    assert cli.main(["export", "--target", "codex", "--dir", str(repo)]) == 0
    assert "prefix_rule(" in capsys.readouterr().out
