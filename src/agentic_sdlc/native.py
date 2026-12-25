"""The registry's refusals in each agent's own policy format, as a second layer under the hook.

The hook is the mechanism; a user who sets ``disableAllHooks``, a hook that times out under
Codex, or a broken install leaves the agent's own permission system as the only check. This
module renders the refusals that hold in every mode (STAGE-1, GUARD-1, PUSH-1) as Claude Code
``permissions.deny`` rules and Codex ``prefix_rule`` entries, and, for Claude Code, the file
rules (SECRET-3 reads, GUARD-2 edits) as ``deny`` in agent mode or ``ask`` in confirm mode.
It decides nothing: every command it names is one the guard already refuses, which the tests
check against ``guard.decide``.

A native rule matches the command's text from its start, not its meaning, so it is narrower
than the hook: ``git push origin main --force`` is not caught by ``git push --force origin
main``. That is why it is a second layer and not a replacement.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from . import config as config_mod
from . import registry


@dataclass(frozen=True)
class CommandRule:
    rule: str
    tokens: tuple[str, ...]
    # True when the hook refuses the command with any arguments after these; False when only the
    # exact command is refused (git add -A src/ passes, git add -A does not).
    open_ended: bool = True

    @property
    def example(self) -> str:
        """A whole command this rule matches, which the guard refuses too."""
        text = " ".join(self.tokens)
        if self.tokens[:2] != ("git", "commit"):
            return text
        return text + (" x" if self.tokens[-1] == "-am" else " -m x")


def command_rules(cfg: config_mod.Config) -> list[CommandRule]:
    rules = [
        CommandRule("STAGE-1", ("git", "add", "-A"), open_ended=False),
        CommandRule("STAGE-1", ("git", "add", "--all"), open_ended=False),
        CommandRule("STAGE-1", ("git", "add", "."), open_ended=False),
        CommandRule("STAGE-1", ("git", "add", "-u"), open_ended=False),
        CommandRule("STAGE-1", ("git", "commit", "-a")),
        CommandRule("STAGE-1", ("git", "commit", "-am")),
        CommandRule("STAGE-1", ("git", "commit", "--all")),
        CommandRule("GUARD-1", ("git", "commit", "--no-verify")),
        CommandRule("GUARD-1", ("git", "commit", "-n")),
        CommandRule("GUARD-1", ("git", "push", "--no-verify")),
    ]
    for branch in cfg.protected_branches:
        for force in ("--force", "-f", "--force-with-lease"):
            rules.append(CommandRule("PUSH-1", ("git", "push", force, "origin", branch)))
        rules.append(CommandRule("PUSH-1", ("git", "push", "origin", "+" + branch)))
        rules.append(CommandRule("PUSH-1", ("git", "push", "origin", ":" + branch)))
        rules.append(CommandRule("PUSH-1", ("git", "push", "--delete", "origin", branch)))
        rules.append(CommandRule("PUSH-1", ("git", "push", "origin", "--delete", branch)))
    return rules


# Files whose read SECRET-3 guards and whose edit GUARD-2 guards, in Claude Code's gitignore-style
# path rules. A bare name matches at any depth under the working directories only; a read is also
# rendered with //** in front, which matches it anywhere on the disk, the home directory included.
# Example and template files stay readable.
SECRET_READS = (
    ".env",
    ".env.local",
    ".env.*.local",
    ".env.production",
    ".env.prod",
    ".env.staging",
    ".env.development",
    ".env.dev",
    ".env.test",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    "id_rsa",
    "id_ecdsa",
    "id_ed25519",
    "credentials.json",
    ".credentials.json",
    ".aws/credentials",
    ".codex/auth.json",
    ".config/gh/hosts.yml",
    ".config/glab-cli/config.yml",
    ".docker/config.json",
    ".kube/config",
    ".pgpass",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "*.kdbx",
)
GUARD_EDITS = (
    ".agentic-sdlc.json",
    ".pre-commit-config.yaml",
    ".claude/settings.json",
    ".claude/settings.local.json",
    ".mcp.json",
    ".codex/config.toml",
    ".codex/hooks.json",
    ".codex/rules/**",
    ".git/config",
    ".git/config.worktree",
    ".git/hooks/**",
    ".git/agentic-sdlc/**",
    "~/.claude/settings.json",
    "~/.codex/config.toml",
    "~/.codex/hooks.json",
    "~/.codex/rules/**",
    "~/.gitconfig",
    "~/.config/git/config",
)


def claude_settings(cfg: config_mod.Config) -> dict:
    """A settings fragment to merge into .claude/settings.json or managed settings."""
    deny = []
    for rule in command_rules(cfg):
        text = " ".join(rule.tokens)
        deny.append(f"Bash({text} *)" if rule.open_ended else f"Bash({text})")
    files = [f"Read({where}{p})" for p in SECRET_READS for where in ("", "//**/")]
    files += [f"Edit({p})" for p in GUARD_EDITS]
    permissions: dict[str, list[str]] = {"deny": deny + files if cfg.agent_decides else deny}
    if not cfg.agent_decides:
        permissions["ask"] = files
    return {"permissions": permissions}


def _starlark(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def codex_rules(cfg: config_mod.Config) -> str:
    """A Codex .rules file. Codex matches a prefix of the command's arguments, so a command the
    hook refuses only in its exact form (git add -A, which passes with a path) is left out."""
    titles = registry.titles()
    fixes = registry.fixes()
    out = [
        "# Written by `agentic-sdlc export --target codex`; regenerate it after a registry or",
        "# configuration change. A second layer under the agentic-sdlc hook, not a replacement.",
        "",
    ]
    for rule in command_rules(cfg):
        if not rule.open_ended:
            continue
        why = f"{rule.rule}: {titles.get(rule.rule, rule.rule)}. {fixes.get(rule.rule, '')}".strip()
        out += [
            "prefix_rule(",
            f"    pattern = {_starlark(list(rule.tokens))},",
            '    decision = "forbidden",',
            f"    justification = {_starlark(why)},",
            f"    match = {_starlark([rule.example])},",
            ")",
            "",
        ]
    return "\n".join(out)


def render(target: str, cfg: config_mod.Config) -> str:
    if target == "claude":
        return json.dumps(claude_settings(cfg), indent=2) + "\n"
    if target == "codex":
        return codex_rules(cfg)
    raise ValueError(f"unknown target {target!r}")
