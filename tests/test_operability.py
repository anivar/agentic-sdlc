"""The registry's own examples, the hook-bypass and secret-file rules, the decision record,
shadow mode, the no-prompt modes and the check after a commit."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agentic_sdlc import cli, guard, record, registry
from agentic_sdlc import config as config_mod
from tests.conftest import git

HOOK = Path(__file__).resolve().parent.parent / "src" / "agentic_sdlc" / "hook.py"
NO_SCANNER = config_mod.from_dict({"secrets": {"scanner": "none"}})


def example_cases():
    for rule in registry.rules():
        for expected, commands in (rule.get("examples") or {}).items():
            for command in commands:
                yield pytest.param(
                    rule["id"],
                    rule.get("decision"),
                    expected,
                    command,
                    id=f"{rule['id']}:{expected}:{command[:40]}",
                )


@pytest.mark.parametrize("rule_id,own,expected,command", list(example_cases()))
def test_registry_examples_decide_as_written(
    repo: Path, rule_id: str, own: str, expected: str, command: str
):
    """Every example in the registry decides as its key says; when the key is the rule's own
    decision, the rule itself is among the reasons. The repository has an origin, because PUSH-3
    compares a new destination with the hosts already in use."""
    git(repo, "remote", "add", "origin", "https://github.com/o/r.git")
    decision = guard.decide(command, repo, NO_SCANNER)
    assert decision.permission == expected, (rule_id, command, decision.reason)
    if expected == own:
        assert rule_id in decision.rules, (rule_id, command, decision.rules)


UNATTENDED_CFG = config_mod.from_dict(
    {"secrets": {"scanner": "none"}, "unattended": {"push_branches": ["agent/*"]}}
)


def unattended_example_cases():
    for rule in registry.rules():
        for expected, commands in (rule.get("examples_unattended") or {}).items():
            for command in commands:
                yield pytest.param(
                    rule["id"],
                    rule.get("decision"),
                    expected,
                    command,
                    id=f"{rule['id']}:unattended:{expected}:{command[:40]}",
                )


@pytest.mark.parametrize("rule_id,own,expected,command", list(unattended_example_cases()))
def test_registry_unattended_examples_decide_as_written(
    repo: Path, monkeypatch: pytest.MonkeyPatch, rule_id: str, own: str, expected: str, command: str
):
    """The unattended examples decide as their key says, on a working branch with the launcher's
    signal set and agent/* listed for pushes (the registry schema states these conditions)."""
    git(repo, "checkout", "-q", "-b", "agent/work")
    monkeypatch.setenv("AGENTIC_SDLC_UNATTENDED", "1")
    decision = guard.decide(command, repo, UNATTENDED_CFG)
    assert decision.permission == expected, (rule_id, command, decision.reason)
    if expected == own:
        assert rule_id in decision.rules, (rule_id, command, decision.rules)


def agent_example_cases():
    for rule in registry.rules():
        for expected, commands in (rule.get("examples_agent") or {}).items():
            for command in commands:
                yield pytest.param(
                    rule["id"],
                    rule.get("decision"),
                    expected,
                    command,
                    id=f"{rule['id']}:agent:{expected}:{command[:40]}",
                )


@pytest.mark.parametrize("rule_id,own,expected,command", list(agent_example_cases()))
def test_registry_agent_examples_decide_as_written(
    repo: Path, monkeypatch: pytest.MonkeyPatch, rule_id: str, own: str, expected: str, command: str
):
    """The agent-mode examples decide as their key says with no mode set; a record rule is among
    the reasons of every call it lets through."""
    monkeypatch.delenv("AGENTIC_SDLC_MODE", raising=False)
    decision = guard.decide(command, repo, NO_SCANNER)
    assert decision.permission == expected, (rule_id, command, decision.reason)
    if own == "record" and expected == "allow":
        assert rule_id in decision.rules, (rule_id, command, decision.reason)


def test_every_hook_rule_has_a_fix_line_and_examples():
    for rule in registry.rules():
        if "hook" in rule["mechanisms"]:
            assert rule.get("fix"), rule["id"]
            if rule["id"] not in ("ATTR-2", "SECRET-1", "GUARD-2", "REVIEW-13"):
                keys = ("examples", "examples_unattended", "examples_agent")
                assert any(rule.get(key) for key in keys), rule["id"]


def test_refusals_carry_the_fix_line(repo: Path):
    decision = guard.decide("git add -A", repo, NO_SCANNER)
    assert "Fix: Stage the files by name" in decision.reason


def test_hook_bypass_flags_are_refused(repo: Path):
    for raw in (
        'git commit --no-verify -m "x"',
        'git commit -n -m "x"',
        "git push --no-verify",
        'git -c core.hooksPath=/dev/null commit -m "x"',
        "git -c include.path=/tmp/x commit -m x",
    ):
        decision = guard.decide(raw, repo, NO_SCANNER)
        assert decision.permission == "deny" and "GUARD-1" in decision.rules, raw
    assert guard.decide('git commit --dry-run -m "x"', repo, NO_SCANNER).permission == "allow"
    for raw in (
        "git config core.hooksPath /tmp/x",
        "git config --global core.hookspath /tmp/x",
        "git config include.path ~/x",
    ):
        decision = guard.decide(raw, repo, NO_SCANNER)
        assert decision.permission == "deny" and decision.rules == ["GUARD-1"], raw
    for raw in (
        "git config --get core.hooksPath",
        "git config --unset core.hooksPath",
        "git config user.name Someone",
    ):
        assert guard.decide(raw, repo, NO_SCANNER).permission == "allow", raw


def test_secret_file_reads_ask_and_ordinary_reads_do_not(repo: Path):
    for raw in (
        "cat .env",
        "cat .env.production",
        "head -c 40 ~/.ssh/id_ed25519",
        "cp .env /tmp/x",
        "base64 certs/server.key",
    ):
        decision = guard.decide(raw, repo, NO_SCANNER)
        assert decision.permission == "ask" and "SECRET-3" in decision.rules, raw
    for raw in (
        "cat README.md",
        "head -n 5 src/main.py",
        "cat .envrc.example.md",
        "cp .env.example .env",
    ):
        assert guard.decide(raw, repo, NO_SCANNER).permission == "allow", raw


def test_message_file_written_in_the_same_command_is_scanned_from_the_raw_text(repo: Path):
    raw = (
        "printf 'Note\\n\\nCo-Authored-By: Claude <noreply@anthropic.com>\\n' > msg.txt "
        "&& git commit --allow-empty -F msg.txt"
    )
    decision = guard.decide(raw, repo, NO_SCANNER)
    assert decision.permission == "deny" and "ATTR-1" in decision.rules, decision.reason
    missing = guard.decide("git commit -F missing.txt", repo, NO_SCANNER)
    assert missing.permission == "ask" and "does not exist yet" in missing.reason
    (repo / "m.txt").write_text("Plain message\n", encoding="utf-8")
    present = guard.decide("git commit -F m.txt", repo, NO_SCANNER)
    assert present.permission == "ask" and "does not exist" not in present.reason


def test_file_tool_decisions():
    assert guard.decide_file("Read", ".env").permission == "ask"
    assert guard.decide_file("Read", "/home/u/project/.env.local").rules == ["SECRET-3"]
    assert guard.decide_file("Grep", "secrets/id_rsa").permission == "ask"
    assert guard.decide_file("Read", "README.md").permission == "allow"
    assert guard.decide_file("Edit", "/repo/.agentic-sdlc.json").rules == ["GUARD-2"]
    assert guard.decide_file("Write", "/repo/.claude/settings.local.json").permission == "ask"
    assert guard.decide_file("Write", "/repo/.git/hooks/pre-commit").permission == "ask"
    assert guard.decide_file("Edit", "/repo/src/main.py").permission == "allow"
    assert guard.decide_file("Read", "/repo/.agentic-sdlc.json").permission == "allow"


def run_hook(event: dict, post: bool = False) -> tuple[int, str, str]:
    argv = [sys.executable, str(HOOK)] + (["--post"] if post else [])
    result = subprocess.run(
        argv, input=json.dumps(event), capture_output=True, text=True, check=False
    )
    return result.returncode, result.stdout, result.stderr


def bash_event(command: str, cwd: Path, mode: str = "default") -> dict:
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "cwd": str(cwd),
        "permission_mode": mode,
    }


def write_config(repo: Path, extra: dict) -> None:
    data = {"secrets": {"scanner": "none"}}
    data.update(extra)
    (repo / ".agentic-sdlc.json").write_text(json.dumps(data), encoding="utf-8")


def test_no_prompt_modes_turn_an_ask_into_a_block(repo: Path):
    write_config(repo, {})
    for mode in ("bypassPermissions", "dontAsk"):
        code, out, err = run_hook(bash_event('git commit -m "x"', repo, mode))
        assert code == 2 and out == "" and "ASK-1" in err and "cannot prompt" in err, mode
    code, out, _ = run_hook(bash_event('git commit -m "x"', repo, "auto"))
    assert code == 0 and json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "ask"


def test_shadow_mode_records_and_lets_through(repo: Path):
    write_config(repo, {"record": {"shadow": True}})
    code, out, _ = run_hook(bash_event("git add -A", repo))
    assert code == 0 and out == ""
    path = repo / ".git" / "agentic-sdlc" / "decisions.jsonl"
    entries = record.read(path)
    assert entries and entries[-1]["decision"] == "deny" and entries[-1]["shadow"] is True
    assert "STAGE-1" in entries[-1]["rules"]
    assert "command" not in entries[-1]
    assert entries[-1]["command_sha256"] == record.command_digest("git add -A")


def test_record_holds_a_hash_not_the_command(repo: Path):
    write_config(repo, {"record": {"decisions": True}})
    secretish = 'git commit -m "token hunter2hunter2hunter2hunter2"'
    code, out, _ = run_hook(bash_event(secretish, repo))
    assert code == 0 and json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "ask"
    body = (repo / ".git" / "agentic-sdlc" / "decisions.jsonl").read_text(encoding="utf-8")
    assert "hunter2" not in body and record.command_digest(secretish) in body
    assert cli.main(["log", "--dir", str(repo), "--last", "5"]) == 0


def test_file_tools_through_the_hook(repo: Path):
    write_config(repo, {})
    event = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Read",
        "tool_input": {"file_path": str(repo / ".env")},
        "cwd": str(repo),
        "permission_mode": "default",
    }
    code, out, _ = run_hook(event)
    assert code == 0 and json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "ask"
    event["tool_name"] = "Edit"
    event["tool_input"] = {"file_path": str(repo / ".agentic-sdlc.json")}
    code, out, _ = run_hook(event)
    assert json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"].startswith(
        "agentic-sdlc GUARD-2"
    )
    event["tool_input"] = {"file_path": str(repo / "README.md")}
    code, out, _ = run_hook(event)
    assert code == 0 and out == ""


def test_post_commit_check_catches_what_landed(repo: Path):
    """No recorded pre-command HEAD: the recency fallback still catches a fresh commit."""
    write_config(repo, {})
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-q", "-m", "Add a", "-m", "Co-Authored-By: Claude <noreply@anthropic.com>")
    code, out, err = run_hook(
        bash_event('git commit -m "Add a" -m "$(cat trailer.txt)"', repo), post=True
    )
    assert code == 2 and "ATTR-1" in err and "amend" in err
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    git(repo, "add", "b.txt")
    git(repo, "commit", "-q", "-m", "Add b")
    code, out, err = run_hook(bash_event('git commit -m "Add b"', repo), post=True)
    assert code == 0 and err == ""
    code, out, err = run_hook(bash_event("git status", repo), post=True)
    assert code == 0


def commit_backdated(repo: Path, *message: str) -> None:
    env = dict(
        os.environ,
        GIT_COMMITTER_DATE="2020-01-01T00:00:00Z",
        GIT_AUTHOR_DATE="2020-01-01T00:00:00Z",
    )
    subprocess.run(["git", "-C", str(repo), "commit", "-q", *message], check=True, env=env)


def test_post_commit_check_catches_a_backdated_commit(repo: Path):
    """The recorded pre-command HEAD replaces the timestamp guess: a commit backdated with
    GIT_COMMITTER_DATE is still checked, where the recency fallback would skip it."""
    write_config(repo, {})
    code, _, _ = run_hook(bash_event('git commit -m "Add a" -m "$(cat trailer.txt)"', repo))
    assert code == 0  # the ASK-1 ask; the user then lets the command run
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    git(repo, "add", "a.txt")
    commit_backdated(repo, "-m", "Add a", "-m", "Co-Authored-By: Claude <noreply@anthropic.com>")
    code, out, err = run_hook(
        bash_event('git commit -m "Add a" -m "$(cat trailer.txt)"', repo), post=True
    )
    assert code == 2 and "ATTR-1" in err and "amend" in err
    # The stored sha was consumed: a stale file cannot misfire on a later command.
    assert not (repo / ".git" / "agentic-sdlc" / "pre-head.json").exists()


def test_post_commit_check_returns_when_head_did_not_move(repo: Path):
    """HEAD equals the recorded sha, so the commit did not land; a fresh HEAD carrying
    attribution is not reported (the recency fallback would report it)."""
    write_config(repo, {})
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-q", "-m", "Add a", "-m", "Co-Authored-By: Claude <noreply@anthropic.com>")
    run_hook(bash_event('git commit -m "more"', repo))
    code, out, err = run_hook(bash_event('git commit -m "more"', repo), post=True)
    assert code == 0 and err == ""


def test_post_commit_check_covers_a_first_commit(tmp_path: Path):
    """An unborn HEAD is recorded as None; a first commit moves HEAD from nothing to
    something and is checked."""
    repo = tmp_path / "fresh"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "commit.gpgsign", "false")
    write_config(repo, {})
    run_hook(bash_event('git commit -m "init" -m "$(cat trailer.txt)"', repo))
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-q", "-m", "init", "-m", "Co-Authored-By: Claude <noreply@anthropic.com>")
    code, out, err = run_hook(
        bash_event('git commit -m "init" -m "$(cat trailer.txt)"', repo), post=True
    )
    assert code == 2 and "ATTR-1" in err


def test_post_commit_check_ignores_an_old_head(repo: Path):
    """The recency fallback (no recorded pre-command HEAD): a failed commit leaves HEAD where
    it was; an old HEAD with attribution is not reported."""
    write_config(repo, {})
    (repo / "old.txt").write_text("old\n", encoding="utf-8")
    git(repo, "add", "old.txt")
    commit_backdated(repo, "-m", "Old", "-m", "Co-Authored-By: Claude <noreply@anthropic.com>")
    code, out, err = run_hook(bash_event('git commit -m "Nothing staged"', repo), post=True)
    assert code == 0 and err == ""


def test_check_mr_offline(repo: Path, monkeypatch, capsys):
    base = git(repo, "rev-parse", "HEAD")
    (repo / "c.txt").write_text("c\n", encoding="utf-8")
    git(repo, "add", "c.txt")
    git(repo, "commit", "-q", "-m", "Add c", "-m", "Generated with Claude Code")
    monkeypatch.setenv("CI_MERGE_REQUEST_TITLE", "Add c")
    monkeypatch.setenv("CI_MERGE_REQUEST_DESCRIPTION", "plain")
    monkeypatch.setenv("CI_MERGE_REQUEST_DIFF_BASE_SHA", base)
    assert cli.main(["check-mr", "--config-dir", str(repo)]) == 1
    out = capsys.readouterr().out
    assert "ATTR-1" in out and "1 commit(s), 1 problem(s)" in out


def test_bench_runs(repo: Path, capsys):
    assert cli.main(["bench", "--iterations", "3", "--cwd", str(repo)]) == 0
    assert "ms median" in capsys.readouterr().out


@pytest.mark.skipif(os.name == "nt", reason="posix paths")
def test_config_schema_documents_record():
    schema = json.loads(
        (Path(__file__).resolve().parent.parent / "schemas" / "config.schema.json").read_text(
            encoding="utf-8"
        )
    )
    assert set(schema["properties"]["record"]["properties"]) == {"decisions", "shadow", "path"}


@pytest.mark.skipif(os.name == "nt", reason="posix paths")
def test_config_schema_documents_trace():
    schema = json.loads(
        (Path(__file__).resolve().parent.parent / "schemas" / "config.schema.json").read_text(
            encoding="utf-8"
        )
    )
    assert set(schema["properties"]["trace"]["properties"]) == {"untracked"}
    assert schema["properties"]["trace"]["properties"]["untracked"]["enum"] == [
        "allow",
        "ask",
        "deny",
    ]


@pytest.mark.skipif(os.name == "nt", reason="posix paths")
def test_config_schema_documents_confirm():
    schema = json.loads(
        (Path(__file__).resolve().parent.parent / "schemas" / "config.schema.json").read_text(
            encoding="utf-8"
        )
    )
    confirm = schema["properties"]["confirm"]["properties"]
    assert set(confirm) == {"commit", "push", "post", "scope", "quiet_rules"}
    assert confirm["scope"]["enum"] == ["each", "slice", "off"]
    item = confirm["quiet_rules"]["items"]
    assert item["required"] == ["rule", "until"]


def test_load_caches_git_lookups_and_revalidates_on_mtime(repo: Path, monkeypatch):
    write_config(repo, {"confirm": {"commit": True}})
    first = config_mod.load(repo)
    assert first.confirm_commit is True
    # The second load answers from the caches: any git subprocess is a failure.
    monkeypatch.setattr(
        config_mod,
        "_git_line",
        lambda *a: (_ for _ in ()).throw(AssertionError("git subprocess after first load")),
    )
    assert config_mod.load(repo).confirm_commit is True
    # A changed file (new mtime) is re-parsed, still without a git subprocess.
    write_config(repo, {"confirm": {"commit": False}})
    config_file = repo / ".agentic-sdlc.json"
    bumped = config_file.stat().st_mtime + 2
    os.utime(config_file, (bumped, bumped))
    reloaded = config_mod.load(repo)
    assert reloaded.confirm_commit is False


def test_load_without_a_config_file_runs_git_once(tmp_path: Path, monkeypatch):
    bare = tmp_path / "bare"
    bare.mkdir()
    assert config_mod.load(bare).problems == []
    monkeypatch.setattr(
        config_mod,
        "_git_line",
        lambda *a: (_ for _ in ()).throw(AssertionError("git subprocess after first load")),
    )
    assert config_mod.load(bare).problems == []
