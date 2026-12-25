"""What the secret and attribution scans read: current token formats, content that used to hide
from the scan, commits no hook saw, and a scan that could not run."""

from __future__ import annotations

import io
import json
import time
from pathlib import Path

import pytest

from agentic_sdlc import cli, gitcall, guard, text
from agentic_sdlc import config as config_mod
from tests.conftest import git

NO_SCANNER = config_mod.from_dict({"secrets": {"scanner": "none"}})
TOKEN = "ghp_" + "a1B2" * 9
TRAILER = "Co-Authored-By: " + "Claude <noreply@anthropic.com>"
ZERO = "0" * 40


def names(content: str) -> list[str]:
    return [finding.name for finding in text.secret_findings(content)]


@pytest.mark.parametrize(
    ("name", "token"),
    [
        (
            "GitHub App token",
            "ghs_" + "123456_eyJ" + "hbGciOi" * 5 + ".eyJ" + "x" * 80 + "." + "y" * 40,
        ),
        ("GitHub App token", "ghs_" + "123456_eyJ" + "hbGciOi" * 5),
        ("GitHub token", "ghs_" + "a1B2" * 9),
        ("GitLab token", "gldt-" + "a1B2" * 6),
        ("Slack app token", "xapp-" + "1-A0123456789-1234567890123-" + "ab12" * 16),
        ("Vault token", "hvs." + "aB1_" * 24),
        ("AWS Bedrock key", "ABSK" + "aB1/" * 28),
        ("Cloudflare token", "cfut_" + "aB12" * 10 + "0a1b2c3d"),
        ("Databricks token", "dapi" + "0a1b" * 8),
        ("Docker token", "dckr_" + "pat_" + "aB1-" * 7),
        ("Supabase token", "sbp_" + "0a1b" * 10),
    ],
)
def test_current_token_formats_are_found(name: str, token: str):
    assert names(f"value: {token}") == [name]


@pytest.mark.parametrize(
    "line",
    [
        "the ghs_ prefix marks an installation token",
        "glob-pattern-for-the-files-in-this-folder",
        "cfg_" + "a" * 60,
        "class dapiClient: pass",
        "see hvs.md for the setup",
    ],
)
def test_ordinary_text_is_not_a_token(line: str):
    assert names(line) == []


def test_a_json_web_token_is_found_wherever_it_starts():
    token = ".".join(("eyJ" + "a" * 20, "eyJ" + "b" * 20, "c" * 20))
    for line in (token, f"Bearer {token}", f"t={token}", f'"{token}"', f"/{token}"):
        assert names(line) == ["JSON web token"], line


def test_a_long_line_of_token_starts_is_scanned_in_linear_time():
    started = time.perf_counter()
    text.secret_findings("eyJ-" * 250_000)
    assert time.perf_counter() - started < 10


def test_combining_marks_do_not_slow_the_attribution_scan():
    """CVE-2026-3276: normalizing a long run of marks is quadratic in unfixed interpreters."""
    body = "a" + "\u0301\u0323" * 60_000 + "\n" + TRAILER
    started = time.perf_counter()
    assert [f.rule for f in text.attribution_findings(body)] == ["ATTR-1"]
    assert time.perf_counter() - started < 5


def test_look_alike_letters_are_still_normalized():
    assert text.attribution_findings("Co-Authored-By: \u0421laude <a@example.invalid>")


HIDDEN = {
    "marked -diff": (b"KEY\n", b"*.txt -diff\n"),
    "marked binary": (b"KEY\n", b"*.txt binary\n"),
    "a NUL in the file": (b"a text file of some length\0\nKEY\n", b""),
    "a line that starts with ++": (b"++ KEY\n", b""),
    "after a carriage return": (b"ok\rKEY\n", b""),
    "after a form feed": (b"ok\x0cKEY\n", b""),
    "UTF-16": ("note KEY\n".encode("utf-16"), b""),
    "beside Latin-1 text": (b"caf\xe9\nKEY\n", b""),
}


def write_hidden(repo: Path, case: str) -> None:
    content, attributes = HIDDEN[case]
    key = TOKEN.encode("utf-16-le") if case == "UTF-16" else TOKEN.encode()
    mark = "KEY".encode("utf-16-le") if case == "UTF-16" else b"KEY"
    (repo / "k.txt").write_bytes(content.replace(mark, key))
    if attributes:
        (repo / ".gitattributes").write_bytes(attributes)
        git(repo, "add", ".gitattributes")
    git(repo, "add", "k.txt")


@pytest.mark.parametrize("case", HIDDEN)
def test_a_staged_key_cannot_hide(repo: Path, case: str):
    write_hidden(repo, case)
    assert [f.name for f in guard.staged_secret_findings(repo, NO_SCANNER)] == ["GitHub token"]


@pytest.mark.parametrize("case", HIDDEN)
def test_a_committed_key_cannot_hide(repo: Path, case: str):
    write_hidden(repo, case)
    git(repo, "commit", "-q", "-m", "Add k")
    lines = guard.commit_findings(repo, [git(repo, "rev-parse", "HEAD")], NO_SCANNER)
    assert len(lines) == 1 and "GitHub token" in lines[0]


def test_compiled_data_and_removed_or_context_lines_are_not_scanned(repo: Path):
    header = ("-----BEGIN RSA " + "PRIVATE KEY-----").encode()
    (repo / "lib.so").write_bytes(b"\x7fELF" + bytes(range(256)) * 20 + header + bytes(range(256)))
    (repo / "old.txt").write_text(f"++ {TOKEN}\nkeep\n", encoding="utf-8")
    git(repo, "add", "lib.so")
    assert guard.staged_secret_findings(repo, NO_SCANNER) == []
    git(repo, "add", "old.txt")
    git(repo, "commit", "-q", "-m", "Add old")
    (repo / "old.txt").write_text("keep\n", encoding="utf-8")
    git(repo, "add", "old.txt")
    assert guard.staged_secret_findings(repo, NO_SCANNER) == []


def test_a_merge_is_read_as_the_lines_no_parent_has(repo: Path):
    git(repo, "checkout", "-q", "-b", "side")
    (repo / "README.md").write_text("# side\n", encoding="utf-8")
    git(repo, "commit", "-q", "-am", "Side")
    git(repo, "checkout", "-q", "main")
    (repo / "README.md").write_text("# main\n", encoding="utf-8")
    git(repo, "commit", "-q", "-am", "Main")
    git(repo, "merge", "-q", "--no-commit", "-s", "ours", "side")
    (repo / "README.md").write_text("# both\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-q", "-m", "Merge side")
    assert guard.commit_findings(repo, [git(repo, "rev-parse", "HEAD")], NO_SCANNER) == []
    (repo / "README.md").write_text(f"# both\n{TOKEN}\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-q", "--amend", "-m", "Merge side")
    lines = guard.commit_findings(repo, [git(repo, "rev-parse", "HEAD")], NO_SCANNER)
    assert len(lines) == 1 and "SECRET-1" in lines[0]


def test_a_staged_change_that_cannot_be_read_is_refused(
    repo: Path, monkeypatch: pytest.MonkeyPatch
):
    real = gitcall.run

    def slow(cwd: Path, *args: str, timeout: float = 5) -> tuple[int, str]:
        return (gitcall.FAILED, "") if args[0] == "diff" else real(cwd, *args, timeout=timeout)

    monkeypatch.setattr(gitcall, "run", slow)
    decision = guard.decide('git commit -m "Fix"', repo, NO_SCANNER)
    assert decision.permission == "deny" and "could not be read" in decision.reason
    monkeypatch.undo()
    monkeypatch.setenv("AGENTIC_SDLC_MODE", "agent")
    assert guard.decide('git commit -m "Fix"', repo, NO_SCANNER).permission == "allow"


def test_a_key_staged_by_the_same_command_is_found(repo: Path):
    (repo / "k.py").write_text(f'k = "{TOKEN}"\n', encoding="utf-8")
    decision = guard.decide("git add k.py && git commit -m 'Add k'", repo, NO_SCANNER)
    assert decision.permission == "deny" and "SECRET-1" in decision.rules
    git(repo, "add", "k.py")
    git(repo, "commit", "-q", "-m", "Add k")
    (repo / "k.py").write_text(f'k = "{TOKEN}"\nn = 1\n', encoding="utf-8")
    decision = guard.decide("git add k.py && git commit -m 'Add n'", repo, NO_SCANNER)
    assert "SECRET-1" not in decision.rules  # the key is not new in this commit


# Commits no commit-time hook saw -------------------------------------------------------------


def landed(repo: Path, new: str, monkeypatch: pytest.MonkeyPatch, old: str = ZERO) -> int:
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{old} {new} refs/heads/work\n"))
    return cli.main(["check-landed", "--config-dir", str(repo)])


def test_commits_made_on_a_detached_head_or_a_tag_are_checked(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    """A rebase commits on a detached HEAD and moves the branch at the end."""
    git(repo, "checkout", "-q", "--detach")
    git(repo, "commit", "-q", "--allow-empty", "-m", f"Note\n\n{TRAILER}")
    detached = git(repo, "rev-parse", "HEAD")
    assert landed(repo, detached, monkeypatch) == 1
    git(repo, "tag", "t")
    git(repo, "checkout", "-q", "main")
    assert landed(repo, detached, monkeypatch) == 1
    assert landed(repo, git(repo, "rev-parse", "main"), monkeypatch) == 0
    git(repo, "update-ref", "refs/remotes/origin/x", detached)
    assert landed(repo, detached, monkeypatch) == 0  # a remote branch already holds it


def test_a_commit_git_cannot_read_is_refused(repo: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    assert landed(repo, "1" * 40, monkeypatch) == 1
    assert "not scanned" in capsys.readouterr().err


def push(repo: Path, line: str, monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr("sys.stdin", io.StringIO(line + "\n"))
    return cli.main(["check-push", "origin", "url", "--config-dir", str(repo)])


def test_the_push_check_reads_the_commits_no_hook_saw(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    """GitPython, and the MCP git server built on it, commits without running a hook."""
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "commit", "-q", "--allow-empty", "-m", f"Note\n\n{TRAILER}")
    bad = git(repo, "rev-parse", "HEAD")
    assert push(repo, f"refs/heads/w {bad} refs/heads/w {base}", monkeypatch) == 1
    assert "ATTR-1" in capsys.readouterr().out
    assert push(repo, f"refs/heads/w {bad} refs/heads/w {ZERO}", monkeypatch) == 1
    git(repo, "commit", "-q", "--allow-empty", "-m", "Clean")
    clean = git(repo, "rev-parse", "HEAD")
    assert push(repo, f"refs/heads/w {clean} refs/heads/w {bad}", monkeypatch) == 0
    assert push(repo, f"(delete) {ZERO} refs/heads/w {bad}", monkeypatch) == 0


def test_a_first_push_in_a_sha256_repository_is_not_a_rewrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = tmp_path / "wide"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main", "--object-format=sha256")
    git(repo, "-c", "user.name=T", "-c", "user.email=t@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "init")  # fmt: skip
    head = git(repo, "rev-parse", "HEAD")
    assert push(repo, f"refs/heads/main {head} refs/heads/main {'0' * 64}", monkeypatch) == 0
    assert push(repo, f"(delete) {'0' * 64} refs/heads/main {head}", monkeypatch) == 1


# Pull and merge request checks ----------------------------------------------------------------


def check_pr(tmp_path: Path, monkeypatch, commits, expected: int | None) -> int:
    pull = {"number": 1, "title": "Fix", "body": "", "commits": expected}
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": pull, "repository": {"full_name": "o/r"}}))
    monkeypatch.setattr(cli, "fetch_pr_commits", lambda repo, number: commits)
    return cli.main(["check-pr", "--event", str(event), "--config-dir", str(tmp_path)])


def test_a_pull_request_with_unread_commits_fails(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    some = [(f"commit {i}", "Fix") for i in range(250)]
    assert check_pr(tmp_path, monkeypatch, None, 2) == 1
    assert check_pr(tmp_path, monkeypatch, some[:1], 2) == 1
    assert check_pr(tmp_path, monkeypatch, some, 251) == 1
    assert "split the pull request" in capsys.readouterr().out
    assert check_pr(tmp_path, monkeypatch, some, 250) == 0
    assert check_pr(tmp_path, monkeypatch, some[:2], 2) == 0
    assert check_pr(tmp_path, monkeypatch, some[:2], 1) == 0  # one was pushed meanwhile


def test_a_failed_listing_is_not_an_empty_one(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    stub = tmp_path / "gh"
    stub.write_text("#!/bin/sh\necho denied >&2\nexit 1\n", encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + ":/usr/bin:/bin")
    assert cli.fetch_pr_commits("o/r", 1) is None


def test_a_merge_request_that_was_not_read_in_full_fails(repo: Path, monkeypatch, capsys):
    base = git(repo, "rev-parse", "HEAD")
    monkeypatch.setenv("CI_MERGE_REQUEST_TITLE", "Fix")
    monkeypatch.delenv("CI_MERGE_REQUEST_DIFF_BASE_SHA", raising=False)

    def check() -> int:
        return cli.main(["check-mr", "--config-dir", str(repo)])

    assert check() == 1  # no base: nothing was read
    monkeypatch.setenv("CI_MERGE_REQUEST_DIFF_BASE_SHA", "1" * 40)
    assert check() == 1  # a base the clone does not hold
    monkeypatch.setenv("CI_MERGE_REQUEST_DIFF_BASE_SHA", base)
    git(repo, "commit", "-q", "--allow-empty", "-m", "Fix the parser")
    assert check() == 0
    monkeypatch.setenv("CI_MERGE_REQUEST_DESCRIPTION_IS_TRUNCATED", "true")
    assert check() == 1
    monkeypatch.delenv("CI_MERGE_REQUEST_DESCRIPTION_IS_TRUNCATED")
    git(repo, "commit", "-q", "--allow-empty", "-m", f"Note \x1e and more\n\n{TRAILER}")
    capsys.readouterr()
    assert check() == 1
    assert "ATTR-1" in capsys.readouterr().out


def test_text_from_a_pull_request_cannot_write_workflow_commands(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    cli.annotate("error", "ATTR-1", "a\n::error::b \x1b[2J ##[error]c 100%")
    out = capsys.readouterr().out
    assert out.count("\n") == 1 and "\x1b" not in out and "##[" not in out and "100%25" in out
    assert not text.printable("::error::x").startswith("::")
    assert text.printable("docs/a\n::error::x.md:1").count("\n") == 0
    assert text.printable("naïve café, 100% ok") == "naïve café, 100% ok"
