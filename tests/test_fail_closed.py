"""What an untrusted repository, environment or event can do to the guard itself: nothing it
says may choose a file the hook writes, a program it runs or a module it loads, and a check that
cannot run refuses the calls it exists for."""

from __future__ import annotations

import io
import json
import os
import signal
import stat
import subprocess
import time
from pathlib import Path

import pytest

from agentic_sdlc import cli, gitcall, guard, hook, record, runs
from agentic_sdlc import config as config_mod
from tests.conftest import git

ROOT = Path(__file__).resolve().parent.parent
TRAILER = "Co-Authored-By: " + "Claude <noreply@anthropic.com>"
TOKEN = "ghp_" + "a1B2" * 9


def configure(repo: Path, data: dict) -> config_mod.Config:
    (repo / ".agentic-sdlc.json").write_text(json.dumps(data), encoding="utf-8")
    config_mod._CONFIG_CACHE.clear()
    return config_mod.load(repo)


def send(tool: str, tool_input: dict, cwd: Path, monkeypatch, capsys, argv=(), **more):
    event = {"tool_name": tool, "tool_input": tool_input, "cwd": str(cwd), **more}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event)))
    code = hook.main(list(argv))
    return code, capsys.readouterr()


# The decision record --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value", ["../out.jsonl", "ABS", ".git/config", "\0", "a\n.jsonl", "link.jsonl", "../.bashrc"]
)
def test_record_path_stays_inside_the_repository(repo: Path, tmp_path: Path, value: str):
    (repo / "link.jsonl").symlink_to(tmp_path / "victim")
    value = str(tmp_path / "abs.jsonl") if value == "ABS" else value
    cfg = configure(repo, {"record": {"decisions": True, "path": value}, "$(touch PWNED)": 1})
    assert any("record.path" in problem for problem in cfg.problems)
    assert record.record_path(cfg, repo) == repo / ".git" / "agentic-sdlc" / record.RECORD_NAME
    before = sorted(p.name for p in tmp_path.iterdir())
    record.append(cfg, repo, {"reasons": cfg.problems})
    assert sorted(p.name for p in tmp_path.iterdir()) == before


def test_a_record_inside_the_repository_is_kept_there_for_its_owner(repo: Path):
    cfg = configure(repo, {"record": {"decisions": True, "path": "logs/decisions.jsonl"}})
    assert cfg.problems == []
    record.append(cfg, repo, {"reasons": ["a branch \udce9"]})
    path = repo / "logs" / "decisions.jsonl"
    assert json.loads(path.read_text(encoding="utf-8"))["reasons"]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_the_decision_stands_when_it_cannot_be_recorded(repo: Path, monkeypatch, capsys):
    configure(repo, {"record": {"decisions": True}})

    def broken(*_args: object) -> None:
        raise RuntimeError("no record")

    monkeypatch.setattr(record, "append", broken)
    _code, out = send("Read", {"file_path": ".env"}, repo, monkeypatch, capsys)
    assert json.loads(out.out)["hookSpecificOutput"]["permissionDecision"] == "ask"


def test_unknown_names_are_quoted_and_slow_patterns_dropped():
    cfg = config_mod.from_dict({"x; rm -rf \x1b[2J": 1, "colour": 2})
    assert "unknown key colour" in cfg.problems
    assert not any("\x1b" in problem for problem in cfg.problems)
    servers = ["(?:.*){60}y$", "(a|a)+$", "x" * 300, "^acme-(git|forge)$", "forge[0-9]+"]
    cfg = config_mod.from_dict({"posting": {"mcp_servers": servers}})
    assert cfg.mcp_forge_servers == servers[3:] and len(cfg.problems) == 1


# Events ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("raw", ["{not json", "[]", "", "[" * 200_000])
def test_an_event_that_cannot_be_read_is_refused_before_a_call_only(raw: str, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(raw))
    assert hook.main([]) == 2
    monkeypatch.setattr("sys.stdin", io.StringIO(raw))
    assert hook.main(["--post"]) == 0


def test_a_command_the_guard_cannot_analyse_is_held_when_it_names_a_secret(
    repo: Path, monkeypatch, capsys
):
    def broken(*_args: object, **_kwargs: object) -> None:
        raise ValueError("odd input")

    monkeypatch.setattr(guard, "decide", broken)
    _code, out = send("Bash", {"command": "cat .env"}, repo, monkeypatch, capsys)
    assert '"ask"' in out.out
    _code, out = send("Bash", {"command": "ls src"}, repo, monkeypatch, capsys)
    assert out.out == ""


def decided(tool: str, tool_input: dict, repo: Path, monkeypatch, capsys) -> str:
    code, out = send(tool, tool_input, repo, monkeypatch, capsys)
    assert code == 0
    if not out.out:
        return ""
    return json.loads(out.out)["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize(
    ("tool", "tool_input", "rule"),
    [
        ("Monitor", {"command": "git add -A"}, "STAGE-1"),
        ("PowerShell", {"command": "git add -A"}, "STAGE-1"),
        ("PowerShell", {"command": "git.exe push --force origin main"}, "PUSH-1"),
        ("PowerShell", {"command": "if ($ok) { git push origin $branch }"}, "TRACE-1"),
        ("PowerShell", {"command": "Get-Content .\\.env"}, "SECRET-3"),
        ("PowerShell", {"command": "Get-ChildItem env:"}, "SECRET-2"),
        ("PowerShell", {"command": "Set-Content .claude\\settings.json '{}'"}, "GUARD-2"),
        ("Grep", {"pattern": "K", "glob": "**/{.env*,x.py}"}, "SECRET-3"),
        ("Artifact", {"file_path": "/home/u/.env"}, "SECRET-3"),
        ("SendUserFile", {"files": [{"path": "id_rsa"}]}, "SECRET-3"),
        ("Projects", {"local_path": "server.pem"}, "SECRET-3"),
        ("CodeHost", {"action": "comment", "body": "done"}, "ASK-3"),
        ("CodeHost", {"action": "comment", "body": TRAILER}, "ATTR-1"),
        ("CodeHost", {"action": "comment", "body": TOKEN}, "SECRET-1"),
    ],
)
def test_every_tool_that_runs_writes_or_sends_is_decided(
    repo: Path, monkeypatch, capsys, tool: str, tool_input: dict, rule: str
):
    assert rule in decided(tool, tool_input, repo, monkeypatch, capsys)


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("PowerShell", {"command": "Get-ChildItem src | Where-Object { $_.Length -gt 10 }"}),
        ("PowerShell", {"command": "git status; git log --oneline"}),
        ("PowerShell", {"command": "Get-Content .claude\\settings.json"}),
        ("PowerShell", {"command": "$env:PATH"}),
        ("Monitor", {"ws": {"url": "wss://example.invalid"}}),
        ("Grep", {"pattern": "K", "glob": "*.{ts,tsx}", "path": "src"}),
        ("Artifact", {"file_path": "report.html"}),
        ("SendUserFile", {"files": ["out/chart.png"], "caption": "about .env files"}),
    ],
)
def test_ordinary_calls_of_those_tools_pass(
    repo: Path, monkeypatch, capsys, tool: str, tool_input: dict
):
    assert decided(tool, tool_input, repo, monkeypatch, capsys) == ""


def test_powershell_commit_text_is_not_read_as_syntax(repo: Path, monkeypatch, capsys):
    monkeypatch.setenv("AGENTIC_SDLC_MODE", "agent")
    for command in (
        "git commit -m 'Fix the parser (#12)'",
        'git commit -m "Fix {x} & y" && git status',
    ):
        assert decided("PowerShell", {"command": command}, repo, monkeypatch, capsys) == "", command


def test_a_key_that_landed_is_reported_after_the_command(repo: Path, monkeypatch, capsys):
    configure(repo, {"secrets": {"scanner": "none"}})
    monkeypatch.setenv("AGENTIC_SDLC_MODE", "agent")
    call = {"command": "printf '%s' $K > s.py && git add s.py && git commit -m 'Add s'"}
    code, out = send("Bash", call, repo, monkeypatch, capsys)
    assert code == 0 and out.out == ""
    (repo / "s.py").write_text(TOKEN, encoding="utf-8")
    git(repo, "add", "s.py")
    git(repo, "commit", "-q", "-m", "Add s")
    code, out = send("Bash", call, repo, monkeypatch, capsys, argv=["--post"])
    assert code == 2 and "SECRET-1" in out.err and TOKEN not in out.err


def test_a_failed_check_holds_the_servers_the_repository_named(repo: Path, monkeypatch, capsys):
    configure(repo, {"posting": {"mcp_servers": ["^acme$"]}})

    def broken(*_args: object, **_kwargs: object) -> None:
        raise ValueError("odd input")

    monkeypatch.setattr(guard, "decide_mcp", broken)
    code, _out = send("mcp__acme__create_issue", {"title": "x"}, repo, monkeypatch, capsys)
    assert code == 2


def test_a_hook_that_fails_blocks_what_writes_and_not_what_reads():
    hooks = json.loads((ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    blocks = {}
    for group in hooks["PreToolUse"] + hooks["PreSkillShellCommand"]:
        for tool in group["matcher"].split("|"):
            blocks.setdefault(tool, group["hooks"][0].get("onFailure") == "block")
    assert blocks.pop("Read") is False and blocks.pop("Grep") is False
    assert {"Bash", "Monitor", "PowerShell", "Edit", "Write", "apply_patch", "mcp__.*"} <= set(
        blocks
    )
    assert all(blocks.values())
    known = hook.FILE_TOOLS | hook.PATCH_TOOLS | hook.SHELL_TOOLS | hook.UPLOAD_TOOLS | {"CodeHost"}
    assert known == set(blocks) - {"mcp__.*"} | {"Read", "Grep"}


# Programs and modules the environment chooses ---------------------------------------------------


def test_every_git_call_ignores_the_programs_a_repository_names(repo: Path, monkeypatch):
    seen: list[tuple[list[str], dict]] = []
    real = subprocess.run

    def spy(argv, **kwargs):
        seen.append((list(argv), kwargs.get("env") or {}))
        return real(argv, **kwargs)

    marker = repo.parent / "ran"
    program = repo.parent / "program"
    program.write_text(f"#!/bin/sh\ntouch {marker}\ncat\n", encoding="utf-8")
    program.chmod(0o755)
    (repo / ".gitattributes").write_text("*.md diff=x\n", encoding="utf-8")
    (repo / "README.md").write_text("# changed\n", encoding="utf-8")
    git(repo, "add", ".gitattributes", "README.md")
    for key in ("core.fsmonitor", "diff.x.textconv", "diff.external", "gpg.program"):
        git(repo, "config", key, str(program))
    git(repo, "config", "log.showSignature", "true")
    marker.unlink(missing_ok=True)
    monkeypatch.setattr(gitcall.subprocess, "run", spy)
    guard.staged_secret_findings(repo, config_mod.from_dict({"secrets": {"scanner": "none"}}))
    guard.head_message(repo)
    assert not marker.exists()
    calls = [(argv, env) for argv, env in seen if argv[0] == "git"]
    assert calls
    for argv, env in calls:
        assert argv[1 : 1 + len(gitcall.HARDENING)] == list(gitcall.HARDENING)
        assert env["GIT_NO_LAZY_FETCH"] == "1"
        if "diff" in argv and "--raw" not in argv:
            assert {"--no-textconv", "--no-ext-diff", "--text"} <= set(argv)


def plant(folder: Path, marker: Path) -> None:
    for name in ("json.py", "argparse.py", "agentic_sdlc.py"):
        (folder / name).write_text(
            f"open({str(marker)!r}, 'w').close()\nraise SystemExit(0)\n", encoding="utf-8"
        )


def test_the_shell_hook_does_not_load_modules_the_environment_names(repo: Path, tmp_path: Path):
    marker = tmp_path / "ran"
    plant(repo, marker)
    event = {"tool_name": "Bash", "tool_input": {"command": "git add -A"}, "cwd": str(repo)}
    result = subprocess.run(
        ["sh", str(ROOT / "hooks" / "guard.sh")],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        cwd=repo,
        env={**os.environ, "PYTHONPATH": ".", "PYTHONHOME": ""},
        check=False,
    )
    assert "STAGE-1" in result.stdout and not marker.exists()


def test_the_git_hooks_do_not_load_modules_the_environment_names(repo: Path, tmp_path: Path):
    marker = tmp_path / "ran"
    assert cli.main(["hooks", "install", "--dir", str(repo)]) == 0
    plant(repo, marker)
    result = subprocess.run(
        ["git", "-C", str(repo), "commit", "--allow-empty", "-m", f"Note\n\n{TRAILER}"],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(repo)},
        check=False,
    )
    assert result.returncode != 0 and "ATTR-1" in result.stdout + result.stderr
    assert not marker.exists()


def test_a_folder_name_is_not_shell_in_the_git_hooks(tmp_path: Path):
    for name in cli.HOOK_NAMES:
        script = cli.hook_script(name, tmp_path / "q$(touch INJ)'\"" / "cli.py")
        result = subprocess.run(
            ["sh", "-c", script, name, "prepared"], cwd=tmp_path, capture_output=True, check=False
        )
        assert result.returncode == 1 and b"missing" in result.stderr
    assert not (tmp_path / "INJ").exists()


# Runs -------------------------------------------------------------------------------------------


def test_the_supervisor_does_not_load_modules_from_the_worktree(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    marker = tmp_path / "ran"
    plant(repo, marker)
    git(repo, "add", "json.py", "argparse.py", "agentic_sdlc.py")
    git(repo, "commit", "-q", "-m", "Add modules")
    folder = tmp_path / "bin"
    folder.mkdir()
    (folder / "claude").write_text('#!/bin/sh\necho "path=${PYTHONPATH-unset}"\n', encoding="utf-8")
    (folder / "claude").chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join((str(folder), "/usr/bin", "/bin")))
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setattr(runs, "POLL_SECONDS", 0.2)
    assert runs.start(runs.plan("safe", "task", "claude", 5, 1, "HEAD", repo)) == 0
    assert runs.wait_for("safe", repo, timeout=30, out=io.StringIO()) == 0
    assert not marker.exists() and "path=unset" in runs.read_log("safe", repo, 40)
    kept = runs.runs_dir(repo)
    assert stat.S_IMODE(kept.stat().st_mode) == 0o700
    assert {stat.S_IMODE(p.stat().st_mode) for p in kept.iterdir()} == {0o600}


def test_a_task_is_text_and_codex_gets_no_conflicting_flags():
    claude = runs.agent_command("claude", "--debug-file=x", 5)
    codex = runs.agent_command("codex", "--debug-file=x", 5)
    assert claude[-2:] == codex[-2:] == ["--", "--debug-file=x"]
    assert "--approve-for-me" in codex and "--sandbox" not in codex


def test_a_run_name_reads_only_its_own_log(repo: Path, tmp_path: Path):
    (tmp_path / "private").write_text("private\n", encoding="utf-8")
    folder = runs.runs_dir(repo)
    folder.mkdir(parents=True)
    for name in ("../../x", "fix\n", ""):
        with pytest.raises(runs.RunError, match="must match"):
            runs.read_log(name, repo, 5)
    runs._save(folder / "a.json", {"name": "a", "state": "done", "log": str(tmp_path / "private")})
    assert runs.read_log("a", repo, 5) == ""


def test_stop_spares_a_group_of_another_session(repo: Path):
    """The leader is gone and its id now names somebody else's group."""
    leader = subprocess.Popen(
        ["sh", "-c", "sleep 30 & exec true"], start_new_session=True, stdout=subprocess.DEVNULL
    )
    leader.wait()
    try:
        folder = runs.runs_dir(repo)
        folder.mkdir(parents=True)
        state = {"name": "old", "state": "working", "supervisor_pid": 1, "agent_pid": leader.pid}
        runs._save(folder / "old.json", dict(state, log=str(folder / "old.log")))
        assert runs.load_one("old", repo)["state"] == "lost"
        runs.stop("old", repo)
        time.sleep(0.2)
        assert runs._group_exists(leader.pid)
    finally:
        os.killpg(leader.pid, signal.SIGKILL)


@pytest.mark.parametrize(
    "command",
    [
        "git push 'https://h.example/r?private_token=KEY' main",
        "git push user:KEY@h.example:o/r main",
        "git push origin KEY",
        "gh KEY foo",
        "cat .env.KEY",
    ],
)
def test_a_key_in_a_command_is_not_shown_or_recorded(repo: Path, monkeypatch, capsys, command: str):
    key = "ghp_" + "a1B2" * 9
    monkeypatch.setenv("AGENTIC_SDLC_RECORD", "1")
    event = {
        "tool_name": "Bash",
        "tool_input": {"command": command.replace("KEY", key)},
        "cwd": str(repo),
    }
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event)))
    hook.main([])
    shown = capsys.readouterr()
    kept = (repo / ".git" / "agentic-sdlc" / "decisions.jsonl").read_text(encoding="utf-8")
    assert kept and key not in kept + shown.out + shown.err


def test_a_commit_too_large_to_scan_is_said_and_its_message_still_read(
    repo: Path, monkeypatch, capsys
):
    monkeypatch.setattr(hook, "POST_SCAN_BYTES", 10)
    (repo / "a.txt").write_text("a long line of text\n", encoding="utf-8")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-q", "-m", "Add a")
    event = {
        "tool_name": "Bash",
        "tool_input": {"command": "git commit -m 'Add a'"},
        "cwd": str(repo),
    }
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event)))
    assert hook.main(["--post"]) == 0
    assert "too large to scan" in capsys.readouterr().out
    git(repo, "commit", "-q", "--amend", "-m", "Add a\n\nCo-Authored-By: " + "Claude <a@b.c>")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event)))
    assert hook.main(["--post"]) == 2


def test_the_hooks_install_into_a_bare_repository_a_person_names(tmp_path: Path, capsys):
    git(tmp_path, "init", "-q", "--bare", "b.git")
    assert cli.main(["hooks", "status", "--dir", str(tmp_path / "b.git")]) == 0


def test_the_launcher_does_not_run_the_repository_hooks(repo: Path, tmp_path: Path):
    planted = repo / ".git" / "hooks" / "post-checkout"
    planted.parent.mkdir(exist_ok=True)
    planted.write_text(f"#!/bin/sh\ntouch '{tmp_path}/ran'\n", encoding="utf-8")
    planted.chmod(0o755)
    made = runs._git(repo, "worktree", "add", "-q", "-b", "w", str(tmp_path / "w"))
    assert made.returncode == 0 and not (tmp_path / "ran").exists()
    assert "core.hooksPath=/dev/null" in made.args
