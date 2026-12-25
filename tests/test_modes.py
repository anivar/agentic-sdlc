"""AGENT-1: the agent decides by default. A call a rule would ask about runs, and the decision
record keeps the rule that would have asked; a rule that refuses still refuses. Confirm mode,
from the file or the environment, puts a person in front of every ask."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agentic_sdlc import config as config_mod
from agentic_sdlc import guard, hook, registry
from tests.conftest import git

SRC = Path(__file__).resolve().parent.parent / "src"
HOOK = SRC / "agentic_sdlc" / "hook.py"
NO_SCANNER = {"secrets": {"scanner": "none"}}


@pytest.fixture
def agent_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTIC_SDLC_MODE", raising=False)


def cfg(**extra: object) -> config_mod.Config:
    return config_mod.from_dict({**NO_SCANNER, **extra})


@pytest.mark.parametrize(
    "command,rule",
    [
        ('git commit -m "Add the parser"', "ASK-1"),
        ("git push origin main", "ASK-2"),
        ('gh pr create --title "Add it" --body "Adds it."', "ASK-3"),
    ],
)
def test_an_ask_runs_and_records_the_rule_that_would_have_asked(
    repo: Path, agent_mode: None, command: str, rule: str
):
    decision = guard.decide(command, repo, cfg())
    assert decision.permission == "allow", decision.reason
    assert {rule, "AGENT-1"} <= set(decision.rules)


@pytest.mark.parametrize(
    "command,rule",
    [
        ("git add -A", "STAGE-1"),
        ('git commit --no-verify -m "x"', "GUARD-1"),
        ("git push --force origin main", "PUSH-1"),
    ],
)
def test_a_refusal_still_refuses(repo: Path, agent_mode: None, command: str, rule: str):
    decision = guard.decide(command, repo, cfg())
    assert decision.permission == "deny" and rule in decision.rules, decision.reason
    assert "AGENT-1" not in decision.rules


def kept_asks(repo: Path) -> list[guard.Decision]:
    """A read or print of a secret, a production write, and changes that could switch the
    refusals off: protected branches emptied, the secret scan or the hook removed."""
    return [
        guard.decide("cat .env", repo, cfg()),
        guard.decide("printenv GITLAB_TOKEN", repo, cfg()),
        guard.decide("psql \"$PROD_URL\" -c 'delete from orders'", repo, cfg()),
        guard.decide("echo '{}' > .agentic-sdlc.json", repo, cfg()),
        guard.decide_file("Read", str(repo / ".env"), repo, cfg()),
        guard.decide_file("Edit", str(repo / ".agentic-sdlc.json"), repo, cfg()),
        guard.decide_file("Write", str(repo / ".claude" / "settings.json"), repo, cfg()),
    ]


def test_a_kept_ask_is_refused_in_agent_mode(repo: Path, agent_mode: None):
    """Agent mode never waits on a person; the asks it keeps are refused and recorded."""
    kept = {"SECRET-2", "SECRET-3", "GUARD-2", "PROD-1"}
    for decision in kept_asks(repo):
        assert decision.permission == "deny", decision.reason
        assert kept & set(decision.rules) and "AGENT-1" in decision.rules
        assert "AGENTIC_SDLC_MODE=confirm" in decision.reason


def test_a_kept_ask_is_refused_in_an_unattended_agent_mode_run(
    repo: Path, agent_mode: None, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("AGENTIC_SDLC_UNATTENDED", "1")
    for decision in kept_asks(repo):
        assert decision.permission == "deny" and "RUN-1" in decision.rules, decision.reason


def test_a_kept_ask_beside_an_agent_decision_refuses_the_whole_command(
    repo: Path, agent_mode: None
):
    decision = guard.decide('cat .env && git commit -m "x"', repo, cfg())
    assert decision.permission == "deny" and "SECRET-3" in decision.rules, decision.reason


def ask_examples():
    """Every command the registry says asks in confirm mode."""
    for rule in registry.rules():
        for key in ("examples", "examples_unattended"):
            for command in (rule.get(key) or {}).get("ask", []):
                yield pytest.param(command, id=f"{rule['id']}:{key}:{command[:40]}")


@pytest.mark.parametrize("command", list(ask_examples()))
def test_agent_mode_never_asks(repo: Path, agent_mode: None, command: str):
    """No call stops at a prompt in agent mode: what confirm mode asks about either runs and is
    recorded, or is refused with a reason the agent acts on."""
    git(repo, "remote", "add", "origin", "https://github.com/o/r.git")  # PUSH-3 compares hosts
    decision = guard.decide(command, repo, cfg())
    assert decision.permission in ("allow", "deny"), (command, decision.reason)
    assert "AGENT-1" in decision.rules or decision.permission == "deny", (command, decision.rules)


def test_a_command_the_guard_cannot_analyse_is_refused_in_agent_mode(
    repo: Path, agent_mode: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    def broken(*_args, **_kwargs):
        raise RuntimeError("parser fell over")

    monkeypatch.setattr(guard, "decide", broken)
    call = hook.Call({"tool_name": "Bash", "tool_input": {"command": "git push"}, "cwd": str(repo)})
    assert hook.before_bash(call) == 0
    out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and "AGENT-1" in out["permissionDecisionReason"]


def test_confirm_mode_from_the_file_asks(repo: Path, agent_mode: None):
    decision = guard.decide('git commit -m "x"', repo, cfg(mode="confirm"))
    assert decision.permission == "ask" and "AGENT-1" not in decision.rules


def test_confirm_mode_from_the_environment_overrides_the_file(
    repo: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("AGENTIC_SDLC_MODE", "confirm")
    decision = guard.decide('git commit -m "x"', repo, cfg(mode="agent"))
    assert decision.permission == "ask"


def test_agent_mode_from_the_environment_overrides_the_file(
    repo: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("AGENTIC_SDLC_MODE", "agent")
    decision = guard.decide('git commit -m "x"', repo, cfg(mode="confirm"))
    assert decision.permission == "allow"


def test_an_unknown_mode_in_the_environment_means_confirm(
    repo: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("AGENTIC_SDLC_MODE", "yolo")
    decision = guard.decide('git commit -m "x"', repo, cfg())
    assert decision.permission == "ask"


def test_an_unknown_mode_in_the_file_is_a_problem():
    assert "mode must be agent or confirm" in cfg(mode="yolo").problems


@pytest.mark.parametrize("value", ["yolo", "Agent", "", 1, None])
def test_an_unknown_mode_in_the_file_means_confirm(repo: Path, agent_mode: None, value: object):
    decision = guard.decide('git commit -m "x"', repo, cfg(mode=value))
    assert decision.permission == "ask" and "AGENT-1" not in decision.rules, decision.reason


@pytest.mark.parametrize("body", ['{"mode": "confirm",', "[]"])
def test_a_config_file_the_guard_cannot_read_means_confirm(repo: Path, agent_mode: None, body: str):
    (repo / ".agentic-sdlc.json").write_text(body, encoding="utf-8")
    loaded = config_mod.load(repo)
    assert loaded.problems and loaded.effective_mode == "confirm"
    assert guard.decide('git commit -m "x"', repo, loaded).permission == "ask"


def test_the_unattended_signal_changes_nothing_in_agent_mode(
    repo: Path, agent_mode: None, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("AGENTIC_SDLC_UNATTENDED", "1")
    decision = guard.decide('git commit -m "x"', repo, cfg())
    assert decision.permission == "allow" and "RUN-1" not in decision.rules, decision.reason


def hook_env() -> dict[str, str]:
    drop = (
        "AGENTIC_SDLC_MODE",
        "AGENTIC_SDLC_UNATTENDED",
        "AGENTIC_SDLC_RECORD",
        "AGENTIC_SDLC_SHADOW",
    )
    return {k: v for k, v in os.environ.items() if k not in drop}


def run_hook(repo: Path, tool: str, tool_input: dict[str, str]) -> subprocess.CompletedProcess:
    event = {
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "cwd": str(repo),
        "permission_mode": "default",
        "tool_input": tool_input,
    }
    return subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        env=hook_env(),
    )


def decision_log(repo: Path) -> str:
    # The stock-interpreter lane runs without the project installed, so the CLI subprocess
    # imports the package from the source tree.
    env = hook_env()
    env["PYTHONPATH"] = str(SRC)
    result = subprocess.run(
        [sys.executable, "-m", "agentic_sdlc", "log"],
        cwd=repo,
        capture_output=True,
        text=True,
        env=env,
    )
    return result.stdout + result.stderr


@pytest.mark.parametrize(
    "command,rules",
    [
        ('git commit --allow-empty -m "x"', "ASK-1, AGENT-1"),
        ("AGENTIC_SDLC_UNATTENDED=1 claude -p x", "RUN-4"),
    ],
)
def test_an_agent_decision_is_recorded_with_no_record_setting(repo: Path, command: str, rules: str):
    """The record is off by default, and a decision the agent makes in place of a person is
    kept anyway: an agent decision nobody can see afterwards is the failure ADR 0008 names."""
    (repo / ".agentic-sdlc.json").write_text(json.dumps(NO_SCANNER))
    result = run_hook(repo, "Bash", {"command": command})
    assert result.returncode == 0 and result.stdout.strip() == "", result.stdout + result.stderr
    assert rules in decision_log(repo)
    git(repo, "status")


def test_a_guard_config_edit_is_refused_through_the_hook_in_agent_mode(repo: Path):
    (repo / ".agentic-sdlc.json").write_text(json.dumps(NO_SCANNER))
    result = run_hook(repo, "Edit", {"file_path": str(repo / ".agentic-sdlc.json")})
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and "GUARD-2" in out["permissionDecisionReason"]
    assert "GUARD-2, AGENT-1" in decision_log(repo)


def test_a_plain_allow_is_not_recorded_by_default(repo: Path):
    (repo / ".agentic-sdlc.json").write_text(json.dumps(NO_SCANNER))
    assert run_hook(repo, "Bash", {"command": "git status"}).returncode == 0
    assert "no decisions recorded here" in decision_log(repo)


def codex_call(repo: Path, command: str) -> hook.Call:
    """A PreToolUse event shaped as Codex sends it: the shell tool as Bash, plus a turn id."""
    return hook.Call(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "cwd": str(repo),
            "permission_mode": "default",
            "turn_id": "turn-1",
        }
    )


def test_an_ask_is_refused_for_an_agent_that_cannot_prompt(
    repo: Path, capsys: pytest.CaptureFixture
):
    """Codex accepts only deny from a PreToolUse hook, so a confirm-mode ask is refused there,
    never dropped."""
    (repo / ".agentic-sdlc.json").write_text(json.dumps(NO_SCANNER))
    assert hook.before_bash(codex_call(repo, 'git commit --allow-empty -m "x"')) == 0
    out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and "ASK-1" in out["permissionDecisionReason"]
    assert "cannot show a prompt" in out["permissionDecisionReason"]


def test_agent_mode_under_codex_runs_the_commit_and_refuses_the_secret_read(
    repo: Path, agent_mode: None, capsys: pytest.CaptureFixture
):
    (repo / ".agentic-sdlc.json").write_text(json.dumps(NO_SCANNER))
    assert hook.before_bash(codex_call(repo, "git status")) == 0
    assert capsys.readouterr().out == ""
    assert hook.before_bash(codex_call(repo, "cat .env")) == 0
    out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and "SECRET-3" in out["permissionDecisionReason"]


def test_the_hook_commands_need_no_args_field():
    """Codex's command hook has no args field, so each hook is one string command: the shell
    guard through its wrapper, the others straight to the hook."""
    hooks = json.loads((Path(__file__).parent.parent / "hooks" / "hooks.json").read_text())
    for groups in hooks["hooks"].values():
        for group in groups:
            for entry in group["hooks"]:
                assert "args" not in entry, entry
                assert entry["command"].startswith(
                    (
                        'python3 -I "${CLAUDE_PLUGIN_ROOT}/',
                        'sh "${CLAUDE_PLUGIN_ROOT}/hooks/guard.sh"',
                    )
                ), entry
