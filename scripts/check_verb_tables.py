#!/usr/bin/env python3
"""Flag write-shaped gh/glab verbs that the tables in ``command.py`` do not know.

Runs each CLI's ``--help`` locally (no network). A verb whose first hyphen segment is
write-shaped (create, delete, set, ...) and that appears in neither the WRITE nor the READ
table means a CLI release added or renamed a write the hook would only catch through the
unrecognized-verb ask. A noun under a noun (``repo deploy-key add``) is followed down, and the
aliases a CLI's help lists must be decided like the command they stand for. Nouns in ``LOCAL_NOUNS`` change only local state (aliases, CLI
configuration, extensions); the hook deliberately leaves them to that ask and they are
skipped here. A CLI absent from PATH is skipped, so the check runs anywhere.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from agentic_sdlc import command as command_mod  # noqa: E402

WRITE_SHAPED = {
    "create",
    "edit",
    "delete",
    "close",
    "reopen",
    "merge",
    "comment",
    "review",
    "upload",
    "enable",
    "disable",
    "set",
    "add",
    "remove",
    "archive",
    "rename",
    "transfer",
    "unlock",
    "lock",
    "pin",
    "unpin",
}

# Nouns whose write-shaped verbs touch only local state, so they stay out of the tables
# on purpose.
LOCAL_NOUNS = {
    "gh": {"auth", "alias", "config", "completion", "copilot", "extension", "licenses", "preview"},
    "glab": {"alias", "config", "repo remote"},
}


def _run(*args: str) -> str:
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout


def _gh_entries(text: str) -> list[str]:
    """Names listed under any ``... COMMANDS`` section, as ``name: description``."""
    out: list[str] = []
    in_section = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.endswith("COMMANDS") and stripped.upper() == stripped:
            in_section = True
            continue
        if in_section and stripped and not line.startswith("  "):
            in_section = False
            continue
        if in_section:
            match = re.match(r"^  ([a-z][a-z0-9-]*):", line)
            if match:
                out.append(match.group(1))
    return out


def _glab_entries(text: str) -> list[str]:
    """Names listed under the ``COMMANDS`` section, indented four spaces."""
    out: list[str] = []
    in_section = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "COMMANDS":
            in_section = True
            continue
        if in_section and stripped and not line.startswith("    "):
            in_section = False
            continue
        if in_section:
            match = re.match(r"^    ([a-z][a-z0-9-]*)[\s\[]", line)
            if match:
                out.append(match.group(1))
    return out


def _aliases(text: str) -> list[str]:
    """The commands an ``ALIASES`` section lists. gh prints one; glab does not."""
    match = re.search(r"^ALIASES\n((?:  .*\n?)+)", text, re.MULTILINE)
    return [a.strip() for a in match.group(1).split(",") if a.strip()] if match else []


def _decided(line: str) -> tuple[bool, bool]:
    facts = command_mod.parse(line).commands[0]
    return facts.post, facts.unrecognized_verb


def check(cli: command_mod.ForgeCli, entries) -> list[str]:
    """Write-shaped verbs the tables do not know, as ``cli noun verb`` strings, and aliases the
    hook decides in another way than their command."""
    missing: list[str] = []

    def walk(path: list[str], text: str) -> None:
        for verb in entries(text):
            words = [*path, verb]
            if verb in path or len(words) > 4 or " ".join(words) in LOCAL_NOUNS[cli.name]:
                continue
            below = _run(cli.name, *words, "--help")
            line = " ".join([cli.name, *words])
            missing.extend(
                f"{alias} (alias of {line})"
                for alias in _aliases(below)
                if _decided(alias) != _decided(line)
            )
            known = verb in cli.write.get(" ".join(path), ()) or verb in cli.read
            if verb.split("-", 1)[0] in WRITE_SHAPED and not known:
                missing.append(line)
            walk(words, below)

    for noun in entries(_run(cli.name, "--help")):
        if noun not in LOCAL_NOUNS[cli.name] and noun not in cli.read_nouns:
            walk([noun], _run(cli.name, noun, "--help"))
    return missing


def main() -> int:
    missing: list[str] = []
    for cli, entries in ((command_mod.GH, _gh_entries), (command_mod.GLAB, _glab_entries)):
        if shutil.which(cli.name) is None:
            print(f"SKIP: {cli.name} is not on PATH")
            continue
        missing.extend(check(cli, entries))
    if missing:
        print("write-shaped verbs missing from the tables in src/agentic_sdlc/command.py:")
        for name in missing:
            print(f"  {name}")
        return 1
    print("verb tables: up to date")
    return 0


if __name__ == "__main__":
    sys.exit(main())
