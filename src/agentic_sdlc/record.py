"""The decision record: one JSON line per hook decision, when a repository turns it on. A
decision the agent makes in place of a person (AGENT-1) or a start of an unattended run (RUN-4)
is kept whatever the repository says.

The record is the witness for a rollout: with ``record.shadow`` a team sees what the hook
would have decided before it refuses anything. It never stores the command text, only its
hash, and a reason that quotes a part of it is redacted (text.redact), so a key typed into a
command does not end up in the record.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config as config_mod
from . import text

RECORD_NAME = "decisions.jsonl"
ALWAYS_RECORDED = frozenset({"AGENT-1", "RUN-4"})
PRE_HEAD_NAME = "pre-head.json"
NOTES_NAME = "pending-notes.json"
NOTES_KEPT = 50


def _write(path: Path, content: str, *, append: bool = False) -> None:
    """Write a state file only its owner can read. A path or a branch name that is not valid
    UTF-8 is written escaped. A state file that is a symbolic link is not followed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else os.O_TRUNC)
    descriptor = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with open(descriptor, "w", encoding="utf-8", errors="backslashreplace") as handle:
        handle.write(content)


def _state_dir(cwd: Path) -> Path | None:
    common = config_mod.git_common_dir(cwd)
    return None if common is None else common / "agentic-sdlc"


def write_pre_head(cwd: Path, sha: str | None) -> None:
    """Remember HEAD before a commit command runs (None for an unborn HEAD), so the check
    after the command can tell whether the commit landed. A failure to write never fails
    the hook."""
    folder = _state_dir(cwd)
    if folder is None:
        return
    try:
        _write(folder / PRE_HEAD_NAME, json.dumps({"sha": sha}) + "\n")
    except (OSError, ValueError):
        return


def read_pre_head(cwd: Path) -> tuple[bool, str | None]:
    """The stored pre-command HEAD: ``(False, None)`` when nothing is stored, otherwise
    ``(True, sha)`` with a None sha for an unborn HEAD."""
    folder = _state_dir(cwd)
    if folder is None:
        return False, None
    try:
        data = json.loads((folder / PRE_HEAD_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, None
    sha = data.get("sha") if isinstance(data, dict) else None
    return True, sha if isinstance(sha, str) and sha else None


def drop_pre_head(cwd: Path) -> None:
    """Forget the stored pre-command HEAD once it was used, so a stale one cannot misfire on
    a later, unrelated command."""
    folder = _state_dir(cwd)
    if folder is None:
        return
    try:
        (folder / PRE_HEAD_NAME).unlink(missing_ok=True)
    except (OSError, ValueError):
        return


def must_record(rules: list[str]) -> bool:
    """The agent decided in place of a person, or started an unattended run: kept even with
    the record off, so no agent decision goes unseen."""
    return not ALWAYS_RECORDED.isdisjoint(rules)


def record_path(cfg: config_mod.Config, cwd: Path | None) -> Path | None:
    """Where this repository's decisions go: record.path when it stays inside the repository
    (config.contained_record_path), otherwise the default under the git directory."""
    if cwd is None:
        return None
    if cfg.record_path:
        path = config_mod.contained_record_path(cfg.record_path, cwd)
        if path is not None:
            return path
    common = config_mod.git_common_dir(cwd)
    return None if common is None else common / "agentic-sdlc" / RECORD_NAME


def command_digest(command: str) -> str:
    return hashlib.sha256(command.encode("utf-8", errors="replace")).hexdigest()[:16]


def entry(
    *,
    event: str,
    tool: str,
    decision: str,
    rules: list[str],
    reasons: list[str],
    mode: str,
    command: str,
    kinds: list[str],
    ms: float,
    shadow: bool,
) -> dict[str, Any]:
    return {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "event": event,
        "tool": tool,
        "mode": mode,
        "decision": decision,
        "rules": rules,
        "reasons": [text.redact(reason) for reason in reasons],
        "command_sha256": command_digest(command),
        "kinds": kinds,
        "ms": round(ms, 2),
        "shadow": shadow,
    }


def append(cfg: config_mod.Config, cwd: Path | None, line: dict[str, Any]) -> None:
    """Append one entry; a failure to write never fails the hook."""
    path = record_path(cfg, cwd)
    if path is None:
        return
    try:
        _write(path, json.dumps(line, ensure_ascii=False) + "\n", append=True)
    except (OSError, ValueError):
        return


def read(path: Path, last: int = 20) -> list[dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for line in lines[-last:] if last > 0 else lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _read_notes(folder: Path) -> dict[str, list[str]]:
    try:
        data = json.loads((folder / NOTES_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_note(cwd: Path, key: str, rules: list[str]) -> None:
    """Remember that the agent decided this call in place of a person, so the hook after the
    call can tell the agent which rule the record kept. Keyed by the tool call's id, or the
    command's hash; never the command text. A failure to write never fails the hook."""
    folder = _state_dir(cwd)
    if folder is None or not key:
        return
    try:
        notes = _read_notes(folder)
        notes[key] = rules
        kept = dict(list(notes.items())[-NOTES_KEPT:])
        _write(folder / NOTES_NAME, json.dumps(kept) + "\n")
    except (OSError, ValueError):
        return


def pop_note(cwd: Path, key: str) -> list[str]:
    """The rules remembered for this call, removed from the store; empty when there are none."""
    folder = _state_dir(cwd)
    if folder is None or not key:
        return []
    notes = _read_notes(folder)
    rules = notes.pop(key, None)
    if rules is None:
        return []
    with contextlib.suppress(OSError):
        _write(folder / NOTES_NAME, json.dumps(notes) + "\n")
    return [r for r in rules if isinstance(r, str)] if isinstance(rules, list) else []


# The pull requests this repository's sessions opened and reviewed, for REVIEW-13. Kept apart
# from the decision record so its counts stay counts of decisions. An entry holds the act, the
# request number or branch, the session id and the time; never a title, a body or a command.
ACTS_NAME = "reviews.jsonl"
ACTS_READ = 5000


def append_act(cwd: Path, act: str, pr: int | None, branch: str, session: str) -> None:
    folder = _state_dir(cwd)
    if folder is None or not session or (pr is None and not branch):
        return
    line = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "act": act,
        "pr": pr,
        "branch": branch,
        "session": session,
    }
    try:
        _write(folder / ACTS_NAME, json.dumps(line) + "\n", append=True)
    except (OSError, ValueError):
        return


def read_acts(cwd: Path) -> list[dict[str, Any]]:
    folder = _state_dir(cwd)
    if folder is None:
        return []
    return [e for e in read(folder / ACTS_NAME, ACTS_READ) if isinstance(e, dict)]
