"""The one way this package reads from git.

The guard runs git in whatever repository the agent happens to be in, before anyone has decided
to trust it, and a repository's own configuration can name programs that git then runs: an
fsmonitor, a hook, a signature checker, a textconv, a transport for a missing object. Every read
goes through ``run``, which switches those off, so looking at a repository executes nothing in it
and sends nothing over the network.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

# safe.bareRepository=explicit: a folder committed inside a clone can look like a bare repository
# and carry its own config; git then refuses it instead of reading that config.
HARDENING = (
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "log.showSignature=false",
    "-c",
    "log.showRoot=true",
    "-c",
    "safe.bareRepository=explicit",
)
ENVIRONMENT = {
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_ALLOW_PROTOCOL": "none",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_NO_REPLACE_OBJECTS": "1",
}
# What a command that prints a diff needs as well. --text also keeps a "-diff" or "binary"
# attribute from hiding the content, and --no-relative the rest of the repository when the command
# runs in a subdirectory.
DIFF_FLAGS = ("--no-color", "--no-ext-diff", "--no-textconv", "--no-relative", "--text", "-U0")
FAILED = -1


def argv(cwd: Path | str | None, *args: str) -> list[str]:
    """The hardened command line for one git call."""
    where = ["-C", str(cwd)] if cwd is not None else []
    return ["git", *HARDENING, *where, *args]


def run(cwd: Path | str | None, *args: str, timeout: float = 5, stdin: str = "") -> tuple[int, str]:
    """Run one read-only git command and return its exit code and output. The code is -1 when
    git could not be run or timed out, so a caller can tell a failure from empty output. Bytes
    that are not UTF-8 are replaced, never raised. core.hooksPath is overridden here, so this is
    not the call that finds the hooks directory."""
    try:
        result = subprocess.run(
            argv(cwd, *args),
            input=stdin.encode("utf-8", errors="replace"),
            capture_output=True,
            timeout=timeout,
            check=False,
            env={**os.environ, **ENVIRONMENT},
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return FAILED, ""
    return result.returncode, result.stdout.decode("utf-8", errors="replace")


def head(cwd: Path, *args: str, limit: int = 65536) -> str:
    """The first ``limit`` bytes of a git command's output, without waiting for the rest."""
    try:
        with subprocess.Popen(
            argv(cwd, *args),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={**os.environ, **ENVIRONMENT},
        ) as process:
            start = process.stdout.read(limit) if process.stdout else b""
            process.kill()
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    return start.decode("utf-8", errors="replace")
