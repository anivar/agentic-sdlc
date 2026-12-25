"""The decision: given a command and a working directory, allow, ask or deny.

Precedence is deny over ask over allow. Every reason names the rule ids it rests on so the
agent and the user can look them up in ``rules/registry.json``, and carries the rule's fix
line when it has one.
"""

from __future__ import annotations

import fnmatch
import json
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import command as command_mod
from . import config as config_mod
from . import gitcall, record, registry, text

RULE_IDS = (
    "ATTR-1",
    "ATTR-2",
    "STAGE-1",
    "PUSH-1",
    "PUSH-2",
    "PUSH-3",
    "SECRET-1",
    "SECRET-2",
    "SECRET-3",
    "ASK-1",
    "ASK-2",
    "ASK-3",
    "TRACE-1",
    "TRACE-2",
    "GUARD-1",
    "GUARD-2",
    "RUN-1",
    "PROD-1",
    "REVIEW-13",
)

# The reason an unattended run gets in place of a prompt nobody would answer (RUN-1). It is read
# by the agent, so it says what to do next.
UNATTENDED_HELD = (
    "this run is unattended (whoever launched it set AGENTIC_SDLC_UNATTENDED), so nobody can give "
    "the go-ahead now and the call is refused. Nothing keeps it for later: do not retry it or work "
    "around it, carry on with the next step, and list it under held calls in the run report so a "
    "person can run it"
)

# The reason agent mode gives in place of a prompt (AGENT-1). Agent mode never waits on a person,
# so the asks it keeps (KEPT_ASKS) are refused, and the reason says who can do it.
AGENT_HELD = (
    "agent mode never waits on a person, so this call is refused instead of asked. Do not retry "
    "it or work around it: carry on with the next step and list it as a held call. A person can "
    "run it, or start a session with AGENTIC_SDLC_MODE=confirm to be asked"
)

TRUFFLEHOG_FOUND = 183  # TruffleHog's exit code for results with --fail

GATED_HINT_RE = re.compile(
    r"\bgit\s+(?:-C\s+\S+\s+)?(?:commit|push|tag)\b"
    r"|\bgit\s+(?:-C\s+\S+\s+)?add\s+(?:-A\b|--all\b|\.(?:\s|$))"
    r"|\bgh\s+(?:pr|issue|release|api|repo|label|workflow|run|gist|secret|variable|project)\b"
    r"|\bglab\s+(?:mr|issue|release|api|repo|label|ci|variable)\b"
    # Interpreter evasion: an inline script whose text runs git, with the verb spelled out or
    # split into separate arguments ("git", "push"). Scoped to a -c/-e flag so an interpreter
    # call that never names git stays out.
    r"|\b(?:python3?|node|ruby|perl)\b(?:\s+-[^\sce]*)*\s+-[^\sce]*[ce]\S*\s+[^\n]*\bgit\b[\s'\",]+(?:push|commit|add)\b",
    re.IGNORECASE,
)


# Programs an untraced command may be made of and still pass TRACE-2: they only read or print.
# Anything else the parser cannot trace is unknown, and unknown means suspicious.
UNTRACED_READ_ONLY = {
    "ls",
    "pwd",
    "echo",
    "cat",
    "head",
    "tail",
    "grep",
    "find",
    "wc",
    "sort",
    "uniq",
    "which",
    "env",
    "date",
    "uname",
    "true",
    "test",
    "printf",
}


# Programs that print or search their arguments and never run them. A gated command named in
# their arguments is text, not a call, so TRACE-1 does not ask about it: a search for "git push",
# or a held call written into a run report. Narrower than UNTRACED_READ_ONLY, which holds env and
# find, both of which can run another program.
QUOTING_ONLY = {"echo", "printf", "cat", "head", "tail", "grep", "rg", "wc", "ls"}


@dataclass
class Decision:
    permission: str = "allow"
    rules: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)

    def add(self, permission: str, rule: str, reason: str, fix: str = "") -> None:
        if rule not in self.rules:
            self.rules.append(rule)
        line = f"{rule}: {reason}"
        if fix:
            line += f". Fix: {fix}"
        self.reasons.append(line)
        rank = {"allow": 0, "ask": 1, "deny": 2}
        if rank[permission] > rank[self.permission]:
            self.permission = permission

    @property
    def reason(self) -> str:
        return " | ".join(self.reasons)


def looks_gated(command: str) -> bool:
    """A cheap textual pre-check: the command mentions a commit, push, bulk add or forge write.
    Used to fail closed when analysis crashes, and to ask when the parser could not trace one."""
    return GATED_HINT_RE.search(command) is not None


def _only_read_only(parsed: command_mod.Parsed) -> bool:
    """Every simple command is one of the read-only programs in ``UNTRACED_READ_ONLY``."""
    return bool(parsed.commands) and all(
        facts.program in UNTRACED_READ_ONLY for facts in parsed.commands
    )


@dataclass
class ShellText:
    """What the shell would run inside a command line, beyond its simple commands."""

    bodies: list[str] = field(default_factory=list)  # command and process substitutions
    heredocs: int = 0
    unreadable: bool = False  # an unclosed quote, substitution or here-string the scan cannot place


def _close_paren(text: str, open_at: int) -> int:
    """Index of the ``)`` that closes the ``(`` at ``open_at``, or -1."""
    depth, index = 0, open_at
    while index < len(text):
        ch = text[index]
        if ch == "\\":
            index += 2
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return -1


def _heredoc_substitutions(body: str, out: ShellText) -> None:
    """An unquoted heredoc body expands ``$( )`` and backticks; quotes in it are plain text."""
    index = 0
    while index < len(body):
        ch = body[index]
        if ch == "\\":
            index += 2
            continue
        if body.startswith("$(", index):
            close = _close_paren(body, index + 1)
            if close == -1:
                out.bodies.append(body[index + 2 :])
                out.unreadable = True
                return
            out.bodies.append(body[index + 2 : close])
            index = close + 1
            continue
        if ch == "`":
            close = body.find("`", index + 1)
            if close == -1:
                out.bodies.append(body[index + 1 :])
                out.unreadable = True
                return
            out.bodies.append(body[index + 1 : close])
            index = close + 1
            continue
        index += 1


def scan_shell(raw: str) -> ShellText:
    """Find what the shell would run inside ``raw``: the body of every command substitution
    (``$( )``, backticks) and process substitution (``<( )``, ``>( )``), including those in
    unquoted heredocs. Single-quoted text, quoted heredocs and ``#`` comments are skipped, as
    the shell skips them. Anything the scan cannot place marks the text unreadable."""
    out = ShellText()
    text, length = raw, len(raw)
    pending: list[tuple[str, bool, bool]] = []  # tag, quoted, strips tabs
    quote: str | None = None
    index = 0
    while index < length:
        ch = text[index]
        if quote == "'":
            if ch == "'":
                quote = None
            index += 1
            continue
        if ch == "\\":
            index += 2
            continue
        if quote is None and ch == "#" and (index == 0 or text[index - 1] in " \t\n;&|()"):
            newline = text.find("\n", index)
            index = length if newline == -1 else newline
            continue
        if ch == '"':
            quote = None if quote == '"' else '"'
            index += 1
            continue
        if quote is None and ch == "'":
            quote = "'"
            index += 1
            continue
        if quote is None and text.startswith("<<<", index):
            index += 3
            continue
        if quote is None and text.startswith("<<", index):
            match = command_mod.HEREDOC_RE.match(text, index)
            if match:
                pending.append(
                    (match.group("tag"), bool(match.group("q")), "<<-" in match.group(0))
                )
                index = match.end()
                continue
        if text.startswith("$(", index) or (quote is None and text.startswith(("<(", ">("), index)):
            close = _close_paren(text, index + 1)
            if close == -1:
                out.bodies.append(text[index + 2 :])
                out.unreadable = True
                return out
            out.bodies.append(text[index + 2 : close])
            index = close + 1
            continue
        if ch == "`":
            close = text.find("`", index + 1)
            if close == -1:
                out.bodies.append(text[index + 1 :])
                out.unreadable = True
                return out
            out.bodies.append(text[index + 1 : close])
            index = close + 1
            continue
        if ch == "\n" and quote is None and pending:
            index += 1
            for tag, quoted, strips_tabs in pending:
                out.heredocs += 1
                lines: list[str] = []
                while index < length:
                    newline = text.find("\n", index)
                    stop = length if newline == -1 else newline
                    line = text[index:stop]
                    index = length if newline == -1 else newline + 1
                    if (line.lstrip("\t") if strips_tabs else line) == tag:
                        break
                    lines.append(line)
                if not quoted:
                    _heredoc_substitutions("\n".join(lines), out)
            pending = []
            continue
        index += 1
    out.heredocs += len(pending)
    if quote is not None:
        out.unreadable = True
    return out


def _runs_gated(body: str) -> bool:
    """A substitution body that names a gated command and is not a traced read."""
    if not looks_gated(body):
        return False
    try:
        parsed = command_mod.parse(body)
    except Exception:  # noqa: BLE001 - a body the parser cannot read is confirmed, not trusted
        return True
    return parsed.gated or not parsed.traced


def _only_quoting(parsed: command_mod.Parsed, scan: ShellText) -> bool:
    """Every simple command only prints or searches its arguments, and the scan placed every
    quote and heredoc the way the parser did. ``rg --pre`` runs a program, so it does not count."""
    if scan.unreadable or scan.heredocs != len(parsed.heredocs):
        return False
    return bool(parsed.commands) and all(
        facts.program in QUOTING_ONLY
        and not (
            facts.program == "rg"
            and any(t == "--pre" or t.startswith("--pre=") for t in facts.tokens)
        )
        for facts in parsed.commands
    )


@command_mod.one_decision()
def decide(
    command: str,
    cwd: Path | None = None,
    cfg: config_mod.Config | None = None,
    session: str = "",
) -> Decision:
    cfg = cfg or config_mod.Config()
    titles = registry.titles()
    fixes = registry.fixes()
    decision = Decision()
    parsed = command_mod.parse(command, cwd, cfg.extra_posting_commands)
    today = datetime.now(timezone.utc).date()
    quiet = {q["rule"]: q["until"] for q in cfg.quiet_rules if q["until"] >= today}

    def quiet_note(rule: str) -> bool:
        """True when a quiet rule covers this ask; the suppression is noted for the record."""
        until = quiet.get(rule)
        if until is None:
            return False
        decision.reasons.append(f"{rule}: suppressed by confirm.quiet_rules until {until}")
        return True

    def add(permission: str, rule: str, reason: str) -> None:
        if permission == "ask" and quiet_note(rule):
            return
        decision.add(permission, rule, f"{titles.get(rule, rule)}: {reason}", fixes.get(rule, ""))

    for facts in parsed.commands:
        if facts.kind == "git-add" and facts.add_all and cfg.deny_add_all:
            add("deny", "STAGE-1", "stage named paths, then check git diff --cached --stat")
        if facts.is_commit and facts.commit_all and cfg.deny_commit_all:
            add(
                "deny",
                "STAGE-1",
                "git commit -a stages every tracked change; stage by path instead",
            )
        if facts.no_verify:
            add("deny", "GUARD-1", "--no-verify skips the repository's hooks")
        if facts.hooks_path_override:
            add(
                "deny",
                "GUARD-1",
                "an override of hooks, includes, aliases or forced pushes in git's configuration",
            )
        if facts.bypasses_guard:
            add("deny", "GUARD-1", facts.bypasses_guard)
        loaders = sorted(facts.sets_variables & command_mod.PYTHON_LOAD_ENV)
        if loaders and (facts.is_commit or facts.is_push):
            add(
                "deny",
                "GUARD-1",
                f"{', '.join(loaders)} decides which Python code the git hooks load",
            )
        moved = sorted(n for n in facts.sets_variables if command_mod.sets_git_config(n))
        if moved:
            add(
                "deny",
                "GUARD-1",
                f"{', '.join(moved)} sets git configuration through the environment, where a "
                "hooks path override cannot be read; set the key with git -c instead",
            )
        if config_mod.UNATTENDED_ENV in facts.sets_variables:
            # The agent's own decision: recorded, never asked about or refused.
            add(
                "allow",
                "RUN-4",
                f"the command sets {config_mod.UNATTENDED_ENV} and starts an unattended run",
            )
        if facts.starts_run:
            add("allow", "RUN-4", "agentic-sdlc run starts an unattended run")
        if facts.is_push and not facts.dry_run:
            protected = cfg.protected_branches
            hit = [
                t for t in facts.targets if any(command_mod.names_branch(t, b) for b in protected)
            ]
            if facts.force and hit:
                names = ", ".join(sorted(hit))
                add(
                    "deny",
                    "PUSH-1",
                    f"force push to {names}; a protected branch moves by merged pull request",
                )
            if facts.unread_target:
                what = "force push" if facts.force else "delete"
                add(
                    "deny",
                    "PUSH-1",
                    f"a {what} whose branch cannot be read from the command; name the branch",
                )
            deleted = [
                d for d in facts.deletes if any(command_mod.names_branch(d, b) for b in protected)
            ]
            if deleted:
                add("deny", "PUSH-1", f"deleting {', '.join(deleted)}")
            if facts.force_tags:
                add(
                    "ask",
                    "PUSH-2",
                    "every workflow triggered on tag pushes runs again at the moved tag, and release assets may be rebuilt",
                )

    for facts in parsed.commands:
        if facts.remote_urls and not facts.dry_run:
            host = new_host(facts, cwd)
            if host:
                add(
                    "ask",
                    "PUSH-3",
                    f"{host} is not a host any remote of this repository uses, so the code would "
                    "leave for a place nobody named before",
                )

    scan = scan_shell(command)
    checked = [(facts, command) for facts in parsed.commands]
    checked += [(f, command) for body in scan.bodies for f in command_mod.parse(body, cwd).commands]
    for facts in parsed.commands:
        if facts.script:  # a shell script with uncommitted changes, read one level deep
            bodies = [facts.script, *scan_shell(facts.script).bodies]
            checked += [
                (f, facts.script)
                for b in bodies
                for f in command_mod.parse(b, facts.workdir).commands
            ]
    for facts, source in checked:
        if facts.reads_secret_file:
            names = ", ".join(facts.reads_secret_file[:3])
            add("ask", "SECRET-3", f"{names} holds credentials by name")
        if facts.prints_secret:
            add("ask", "SECRET-2", facts.prints_secret)
        else:
            for name in facts.printed_variables:
                found = text.secret_findings(command_mod.environment_value(name))
                if found:
                    add(
                        "ask",
                        "SECRET-2",
                        f"{facts.program} ${name} prints a value shaped like a {found[0].name}",
                    )
                    break
        if facts.writes_guard_config:
            names = ", ".join(facts.writes_guard_config[:3])
            add(
                "ask",
                "GUARD-2",
                f"the command changes {names}, which changes what the guard does; a shell write "
                "counts as an edit",
            )
        why, statements = command_mod.database_write(facts.tokens, cfg.production_clients)
        if facts.disables_guard:
            add("ask", "GUARD-2", facts.disables_guard)
        where = production_target(source, facts.program, statements, cfg) if why else ""
        if where:
            add("ask", "PROD-1", f"{facts.program} reaches production ({where}) and {why}")

    leaked = command_mod.credential_print(command)
    if leaked:
        add("ask", "SECRET-2", leaked)

    carried = command_mod.carried_text(parsed, cwd)
    if carried:
        for finding in text.attribution_findings(carried, cfg):
            add("deny", finding.rule, f"{finding.name} ({finding.excerpt})")

    if cfg.scan_staged:
        scanned: set[Path] = set()
        for facts in parsed.commands:
            where = facts.workdir or cwd
            if not (facts.is_commit and not facts.dry_run) or where is None or where in scanned:
                continue
            scanned.add(where)
            for finding in staged_secret_findings(where, cfg, about_to_stage(parsed, where)):
                add("deny", "SECRET-1", f"{finding.name} at staged line {finding.line}")

    if any(_runs_gated(body) for body in scan.bodies):
        add(
            "ask",
            "TRACE-1",
            "the command runs a commit, push or forge write inside a substitution the parser does not trace; confirm it yourself",
        )
    elif (
        looks_gated(command)
        and not parsed.gated
        and not parsed.traced
        and not _only_quoting(parsed, scan)
    ):
        add(
            "ask",
            "TRACE-1",
            "the command mentions a commit, push or forge write that the parser could not trace; confirm it yourself",
        )

    if cfg.trace_untracked != "allow" and not parsed.traced and not _only_read_only(parsed):
        add(
            cfg.trace_untracked,
            "TRACE-2",
            "the parser could not trace this command to a git, gh or glab invocation; an untraced command is suspicious under trace.untracked",
        )

    for facts in parsed.commands:
        checkpoint = cfg.unattended and facts.is_commit
        if facts.carries_text and facts.text_by_substitution and not checkpoint:
            rule = "ASK-1" if facts.is_commit else "ASK-3"
            if not quiet_note(rule):
                decision.add(
                    "ask",
                    rule,
                    "message text built by a shell substitution is not scanned here; the check after the commit and the pull request check cover it",
                )
        if facts.carries_text and facts.text_file_missing and not checkpoint:
            rule = "ASK-1" if facts.is_commit else "ASK-3"
            if not quiet_note(rule):
                decision.add(
                    "ask",
                    rule,
                    "a message file the command names does not exist yet, so only the command text was scanned; the check after the commit covers the rest",
                )
        if facts.is_commit and not facts.dry_run and cfg.unattended:
            # An unattended run checkpoints with commits, but only on a working branch.
            branch = command_mod.current_branch(facts.workdir or cwd)
            if branch is None or branch in cfg.protected_branches:
                add(
                    "deny",
                    "RUN-1",
                    f"a commit in an unattended run would land on {branch or 'a detached HEAD'}; "
                    "commit on a working branch",
                )
        elif facts.is_commit and not facts.dry_run and cfg.confirm_commit:
            # slice scope: only the commit that would start the unpushed slice asks; the push
            # and the post are the slice boundary and ask unchanged.
            continuing = cfg.confirm_scope == "slice" and not first_unpushed(facts.workdir or cwd)
            if not continuing:
                what = "amend" if facts.amend else "commit"
                add("ask", "ASK-1", f"{what} needs your go-ahead")
        if (
            facts.is_push
            and not facts.dry_run
            and cfg.confirm_push
            and not (cfg.unattended and agent_branch_push(facts, cfg))
        ):
            where = (
                ", ".join(facts.targets)
                if facts.targets
                else ("tags" if facts.tags_pushed else "remote")
            )
            if facts.destination:
                where += f" on {shown_url(facts.destination)}"
            add("ask", "ASK-2", f"push to {where} needs your go-ahead")
        if facts.post and cfg.confirm_post:
            add("ask", "ASK-3", f"{facts.post_reason} publishes or changes something on the forge")
        if facts.unrecognized_verb:
            add(
                "ask",
                "ASK-3",
                f"{facts.post_reason} is not a subcommand the hook recognizes; review it yourself",
            )

    merges = []
    for facts in parsed.commands:
        if facts.pr_act == "merge":
            number = command_mod.pr_number(facts.pr_target)
            merges.append((number, "" if number else facts.pr_target))
    separate_sessions(decision, merges, session, cwd, cfg)
    apply_mode(decision, cfg, titles, fixes)
    if cfg.problems:
        decision.reasons.append("config: " + "; ".join(cfg.problems))
    return decision


def production_target(
    source: str, program: str, statements: list[str], cfg: config_mod.Config
) -> str:
    """Where a database client call shows a production marker (PROD-1), or an empty string.
    The command text counts without its statements, so a table named prod_orders is no target,
    and a host set by an earlier export in the same command counts. A variable the command
    uses, and the variables the client takes its host from, count by their value in the hook's
    environment; the reason names the variable, never its value."""
    markers = cfg.production_markers
    for statement in statements:
        source = source.replace(statement, " ")
    if any(pattern.search(source) for pattern in markers):
        return "the command names it"
    names = [m.group(1) for m in command_mod.VAR_REF_RE.finditer(source)]
    names += command_mod.CLIENT_TARGET_ENV.get(program, ())
    for name in dict.fromkeys(names):
        value = command_mod.environment_value(name)
        if value and any(pattern.search(value) for pattern in markers):
            return f"${name} points there"
    return ""


def new_host(facts: command_mod.Facts, cwd: Path | None) -> str:
    """The host a command pushes to or points a remote at, when no remote of the repository uses
    it (PUSH-3). A repository with no remote yet has no host to compare with, and passes."""
    hosts = [h for h in map(command_mod.url_host, facts.remote_urls) if h]
    known = command_mod.remote_hosts(facts.workdir or cwd) if hosts else None
    if known is None:
        return ""
    return next((shown_url(h) for h in hosts if not command_mod.known_host(h, known)), "")


def shown_url(url: str) -> str:
    """A remote as a reason may show it: without the credentials a URL can carry in its user part
    or its query."""
    url = re.sub(r"//[^/@]*@", "//", url)
    url = re.sub(r"^[^/@:\s]*:[^/@\s]*@", "", url)  # user:password@host:path
    return re.sub(r"[?#].*", "", url, flags=re.DOTALL)[:120]


def agent_branch_push(facts: command_mod.Facts, cfg: config_mod.Config) -> bool:
    """True when an unattended run may push this without a go-ahead (RUN-1): every target is a
    named branch that matches unattended.push_branches and is not protected, with no force, no
    tags, no deletion and no mirror."""
    if not cfg.unattended_push or not facts.targets:
        return False
    if facts.force or facts.tags_pushed or facts.deletes or facts.mirror:
        return False
    protected = set(cfg.protected_branches)
    for target in facts.targets:
        if target in protected or target in ("*", "HEAD"):
            return False
        if not any(fnmatch.fnmatchcase(target, pattern) for pattern in cfg.unattended_push):
            return False
    return True


# Asks a person answers in agent mode too. An edit to the guard's own configuration can switch
# every refusal off (empty the protected branches, drop the secret scan or the hook), a read of
# a secret-named file or a print of the environment puts a secret into the transcript, and a
# write to production is what PROD-1 exists to stop. A push to a new host cannot be taken back.
KEPT_ASKS = frozenset({"GUARD-2", "SECRET-2", "SECRET-3", "PROD-1", "PUSH-3"})


def apply_mode(
    decision: Decision, cfg: config_mod.Config, titles: dict[str, str], fixes: dict[str, str]
) -> None:
    """Settle who answers an ask. In agent mode, the default, nothing asks: the agent decides,
    so the call is allowed and AGENT-1 is recorded beside the rule that asked, except for
    KEPT_ASKS, which are refused (AGENT-1, or RUN-1 in an unattended run). In confirm mode a
    person answers every ask. In an unattended run nobody can, so an ask a person would answer
    is refused (RUN-1). A refusal stays a refusal."""
    if decision.permission != "ask":
        return
    if cfg.agent_decides and not KEPT_ASKS.isdisjoint(decision.rules):
        if config_mod.unattended_from_env():
            hold_for_unattended(decision, titles, fixes)
        else:
            hold_in_agent_mode(decision, titles)
    elif cfg.agent_decides:
        decision.permission = "allow"
        title = titles.get("AGENT-1", "AGENT-1")
        decision.add("allow", "AGENT-1", f"{title}: recorded, not asked")
    elif cfg.unattended:
        hold_for_unattended(decision, titles, fixes)


def hold_in_agent_mode(decision: Decision, titles: dict[str, str]) -> None:
    """Agent mode never waits on a person. A kept ask (a secret read or print, an edit of the
    guard's configuration, a production write) is refused, and AGENT-1 records it (AGENT-1)."""
    if decision.permission == "ask":
        title = titles.get("AGENT-1", "AGENT-1")
        decision.add("deny", "AGENT-1", f"{title}: {AGENT_HELD}")


def hold_for_unattended(decision: Decision, titles: dict[str, str], fixes: dict[str, str]) -> None:
    """Nobody can answer an ask in an unattended run, and an ask there would stop the run at a
    prompt. Turn it into a refusal the agent can act on (RUN-1)."""
    if decision.permission == "ask":
        title = titles.get("RUN-1", "RUN-1")
        decision.add("deny", "RUN-1", f"{title}: {UNATTENDED_HELD}", fixes.get("RUN-1", ""))


def decide_file(
    tool: str, path: str, cwd: Path | None = None, cfg: config_mod.Config | None = None
) -> Decision:
    """Decisions for the file tools: a secret file read (SECRET-3) and an edit of the guard's
    own configuration (GUARD-2) ask in confirm mode and are refused in agent mode; everything
    else is allowed."""
    return decide_files(tool, [path] if path else [], cwd, cfg)


def patch_paths(patch: str) -> list[str]:
    """The files a Codex patch adds, updates, deletes or moves to, in patch order."""
    return command_mod.patch_paths(patch)


def decide_patch(
    patch: str, cwd: Path | None = None, cfg: config_mod.Config | None = None
) -> Decision:
    """A Codex patch is an edit of every file it names, so GUARD-2 applies to each."""
    return decide_files("Edit", patch_paths(patch), cwd, cfg)


@command_mod.one_decision()
def decide_files(
    tool: str, paths: list[str], cwd: Path | None = None, cfg: config_mod.Config | None = None
) -> Decision:
    cfg = cfg or config_mod.Config()
    titles = registry.titles()
    fixes = registry.fixes()
    decision = Decision()
    reads = tool in ("Read", "Grep")
    writes = tool in ("Edit", "Write", "MultiEdit", "NotebookEdit")
    for path in paths:
        if reads and command_mod.is_secret_file(path, cwd):
            decision.add(
                "ask",
                "SECRET-3",
                f"{titles.get('SECRET-3', 'SECRET-3')}: {path} holds credentials by name",
                fixes.get("SECRET-3", ""),
            )
        if writes and command_mod.is_guard_config(path, cwd):
            decision.add(
                "ask",
                "GUARD-2",
                f"{titles.get('GUARD-2', 'GUARD-2')}: {path} changes what the guard does",
                fixes.get("GUARD-2", ""),
            )
    apply_mode(decision, cfg, titles, fixes)
    return decision


def decide_mcp(
    tool_name: str,
    arguments: object,
    cwd: Path | None = None,
    cfg: config_mod.Config | None = None,
    session: str = "",
) -> Decision:
    """An MCP tool call. A forge tool that writes asks like the gh or glab verb it stands for
    (ASK-3), one the hook cannot classify asks too, the title, body and message it carries are
    scanned for attribution (ATTR-1, ATTR-2) and every string for key shapes (SECRET-1), and
    deleting a protected branch (PUSH-1) or writing a guarded file (GUARD-2) is decided as in
    the shell. A tool of another server that runs a shell command, a git command or a file
    operation is decided like the Bash or file tool it stands for. Anything else is allowed with
    no rule."""
    cfg = cfg or config_mod.Config()
    titles = registry.titles()
    fixes = registry.fixes()
    decision = Decision()
    call = command_mod.parse_mcp(tool_name, arguments, cfg.mcp_forge_servers)
    if call is None:
        return decision
    if not call.forge:
        command = command_mod.mcp_command(call.tool, arguments)
        if command:
            return decide(command, cwd, cfg, session)
        reads, writes = command_mod.mcp_files(call.tool, arguments)
        read = decide_files("Read", reads, cwd, cfg)
        written = decide_files("Write", writes, cwd, cfg)
        return written if written.rules else read
    if not (call.write or call.unrecognized):
        return decision

    def add(permission: str, rule: str, reason: str) -> None:
        decision.add(permission, rule, f"{titles.get(rule, rule)}: {reason}", fixes.get(rule, ""))

    for finding in text.attribution_findings("\n".join(call.texts), cfg):
        add("deny", finding.rule, f"{finding.name} ({finding.excerpt})")
    if cfg.scan_staged:
        found = text.secret_findings("\n".join(call.strings), cfg.extra_secret_patterns)
        for name in dict.fromkeys(finding.name for finding in found):
            add("deny", "SECRET-1", f"{name} in the arguments of {call.name}")
    deleted = [b for b in call.deletes if b in cfg.protected_branches]
    if deleted:
        add("deny", "PUSH-1", f"deleting {', '.join(deleted)}")
    guarded = [p for p in call.files if command_mod.is_guard_config(p)]
    if guarded:
        add("ask", "GUARD-2", f"{', '.join(guarded[:3])} changes what the guard does")
    today = datetime.now(timezone.utc).date()
    quiet = {q["rule"]: q["until"] for q in cfg.quiet_rules if q["until"] >= today}
    if call.unrecognized:
        add("ask", "ASK-3", f"{call.name} is not a tool the hook recognizes; review it yourself")
    elif cfg.confirm_post:
        if "ASK-3" in quiet:
            decision.reasons.append(
                f"ASK-3: suppressed by confirm.quiet_rules until {quiet['ASK-3']}"
            )
        else:
            add("ask", "ASK-3", f"{call.name} publishes or changes something on the forge")
    if call.merges:
        # An MCP merge never means the checked-out branch, so one with no number is refused.
        branch = "" if call.pr else "(not named)"
        separate_sessions(decision, [(call.pr, branch)], session, cwd, cfg)
    apply_mode(decision, cfg, titles, fixes)
    if cfg.problems:
        decision.reasons.append("config: " + "; ".join(cfg.problems))
    return decision


# Well under the shell hook's 30 seconds, which also cover the scan.
STAGED_DIFF_SECONDS = 10
# What the files named by `git add` in the same command may hold and still be read before the call.
STAGE_FILES_LIMIT = 2000
STAGE_BYTES_LIMIT = 20 * 1024 * 1024
# How many of them are compared with the index whatever they hold, one git call each.
STAGE_COMPARED = 50
# A file above this is scanned only when it starts as text: git takes seconds to diff each 100 MB
# of an archive, and the scan would leave the result out anyway.
LARGE_BLOB = 5 * 1024 * 1024


@dataclass
class Change:
    """One file of a diff: its path, its content ids before (one per parent) and after."""

    path: str
    before: list[str]
    after: str


RAW_FLAGS = ("--raw", "-z", "--no-abbrev", "--no-renames", "--no-relative")


def _raw_changes(raw: str) -> dict[str, list[Change]]:
    """The files of a ``--raw -z`` listing, by the commit whose \x01 line stands above them.
    A submodule and a deleted file add no content here."""
    out: dict[str, list[Change]] = {"": []}
    commit = ""
    fields = iter(raw.split("\0"))
    for field_text in fields:
        entry = field_text.lstrip("\n")
        if entry.startswith("\x01"):
            commit = entry[1:].strip()
            out[commit] = []
        elif entry.startswith(":"):
            parents = len(entry) - len(entry.lstrip(":"))
            words = entry[parents:].split()
            path = next(fields, "")
            mode, ids = words[parents], words[parents + 1 : 2 * parents + 2]
            if mode != "160000" and not is_zero(ids[-1]):
                out[commit].append(Change(path, ids[:-1], ids[-1]))
    return out


def _sizes(cwd: Path, changes: list[Change]) -> dict[str, int] | None:
    """The size of every object the changes name that this repository holds. One that is absent, as
    in a partial clone, is left out. None when git cannot say."""
    ids = {i for c in changes for i in (*c.before, c.after) if not is_zero(i)}
    if not ids:
        return {}
    check = ("cat-file", "--batch-check")
    code, out = gitcall.run(
        cwd, *check, timeout=STAGED_DIFF_SECONDS, stdin="".join(f"{i}\n" for i in sorted(ids))
    )
    if code != 0:
        # An older git fetches an absent object of a partial clone here, which is not allowed;
        # listing what is present never does.
        code, out = gitcall.run(
            cwd, *check, "--batch-all-objects", "--unordered", timeout=STAGED_DIFF_SECONDS
        )
    if code != 0:
        return None
    known: dict[str, int] = {}
    for line in out.splitlines():
        words = line.split()
        if len(words) == 3 and words[0] in ids and words[2].isdecimal():
            known[words[0]] = int(words[2])
    return known


def _added(
    cwd: Path, changes: list[Change], sizes: dict[str, int], timeout: float, *diff: str
) -> str | None:
    """The lines the changes add, from the diff command given; None when git cannot give them.
    New content this repository does not hold came from the remote of a partial clone and was not
    written here. When only the old content is absent, the whole new file counts as added."""
    kept: list[str] = []
    whole: list[str] = []
    for change in changes:
        size = sizes.get(change.after)
        if size is None:
            continue
        if size > LARGE_BLOB and not text.is_text(
            gitcall.head(cwd, "cat-file", "blob", change.after).replace("\0", "")
        ):
            continue
        absent = any(i not in sizes for i in change.before if not is_zero(i))
        if absent or "\ufffd" in change.path:  # a name git would not find again
            whole.append(change.after)
        else:
            kept.append(change.path)
    if len(kept) == len(changes):
        calls = [[]]
    else:
        specs = [f":(top,literal){path}" for path in kept]
        calls = [["--", *specs[i : i + 200]] for i in range(0, len(specs), 200)]
    parts: list[str] = []
    for paths in calls:
        code, out = gitcall.run(cwd, *diff, *paths, timeout=timeout)
        if code != 0:
            return None
        parts.append(text.added_lines(out))
    for blob in whole:
        code, out = gitcall.run(cwd, "cat-file", "blob", blob, timeout=timeout)
        if code != 0:
            return None
        content = out.replace("\0", "")
        if text.is_text(content):
            parts.append(content)
    return "\n".join(part for part in parts if part)


def _staged_lines(cwd: Path, *base: str) -> str | None:
    code, raw = gitcall.run(cwd, "diff", "--cached", *RAW_FLAGS, *base, timeout=STAGED_DIFF_SECONDS)
    if code != 0:
        return None
    changes = _raw_changes(raw)[""]
    sizes = _sizes(cwd, changes)
    if sizes is None:
        return None
    if not changes:
        return ""
    return _added(
        cwd,
        changes,
        sizes,
        STAGED_DIFF_SECONDS,
        *("diff", "--cached", *gitcall.DIFF_FLAGS, *base),
    )


def staged_lines(cwd: Path) -> str | None:
    """The lines the staged change adds, or None when git could not give them, which must not
    read as clean. While a merge is concluded, the lines the merged branch already has are left
    out: they are its history, not this change."""
    added = _staged_lines(cwd)
    if added is None:
        return "" if config_mod.git_common_dir(cwd) is None else None
    code, merged = gitcall.run(cwd, "rev-parse", "--verify", "--quiet", "MERGE_HEAD")
    if code != 0 or not added:
        return added
    other = _staged_lines(cwd, merged.strip())
    if other is None:
        return None
    ours = set(other.split("\n"))
    return "\n".join(line for line in added.split("\n") if line in ours)


def staged_secret_findings(
    cwd: Path, cfg: config_mod.Config, extra: str | None = ""
) -> list[text.Finding]:
    """SECRET-1 over the lines the staged change adds, and over ``extra``, the lines the same
    command is about to stage. A change that cannot be read is a finding, not a pass."""
    if extra is None:
        unread = (
            "the command stages more than can be read before it commits; stage in one call and "
            "commit in the next"
        )
        return [text.Finding("SECRET-1", unread, 0, "value withheld")]
    lines = staged_lines(cwd)
    if lines is None:
        unread = (
            "the staged change could not be read, so it was not scanned (git failed or took over "
            f"{STAGED_DIFF_SECONDS} s; commit less at a time, or list it as a held call)"
        )
        return [text.Finding("SECRET-1", unread, 0, "value withheld")]
    added = "\n".join(part for part in (lines, extra) if part)
    findings = text.secret_findings(added, cfg.extra_secret_patterns)
    if cfg.scanner == "trufflehog" and not findings:
        external = trufflehog_scan(added)
        if external:
            findings.append(text.Finding("SECRET-1", external, 0, "value withheld"))
    return findings


def _same_checkout(one: Path, other: Path) -> bool:
    if one == other:
        return True
    tops = [gitcall.run(where, "rev-parse", "--show-toplevel") for where in (one, other)]
    return tops[0][0] == 0 and tops[0] == tops[1]


def _named_files(facts: command_mod.Facts, folder: Path) -> list[str]:
    """The files a ``git add <path>`` stages, or a ``git commit <path>`` commits, as paths under
    ``folder``. A commit message that happens to name a file only adds a file to the scan."""
    verbs = ("commit",) if facts.is_commit else ("add", "stage")
    start = next((i for i, t in enumerate(facts.tokens) if t in verbs), None)
    if start is None:
        return []
    rest = [t for t in facts.tokens[start + 1 :] if t]
    operands = [t for t in rest if not t.startswith("-")]
    which = ["-c"]
    if facts.is_commit:
        operands = [t for t in operands if len(t) < 4096 and _names_path(folder, t)]
    else:
        forced = "--force" in rest or any(re.fullmatch(r"-[A-Za-z]*f[A-Za-z]*", t) for t in rest)
        which = ["-c", "-o"] if forced else ["-c", "-o", "--exclude-standard"]
    if not operands:
        return []
    code, listed = gitcall.run(folder, "ls-files", "-z", *which, "--", *operands)
    return list(dict.fromkeys(filter(None, listed.split("\0")))) if code == 0 else []


def _names_path(folder: Path, word: str) -> bool:
    if any(c in word for c in "*?["):
        return "\n" not in word and " " not in word
    try:
        return (folder / word).exists()
    except (OSError, ValueError):
        return False


def about_to_stage(parsed: command_mod.Parsed, where: Path) -> str | None:
    """The new lines of the files the same command stages before its commit runs, or names on the
    commit itself: the index does not hold them yet. None when they are too many to read. A file
    the command itself writes does not exist yet either; the check after the commit reads that
    one. No git filter runs."""
    files: list[tuple[Path, str]] = []
    for facts in parsed.commands:
        folder = facts.workdir or where
        if facts.kind != "git-add" and not facts.is_commit:
            continue
        if _same_checkout(folder, where):
            files += [(folder, name) for name in _named_files(facts, folder)]
    out: list[str] = []
    budget = STAGE_BYTES_LIMIT
    for count, (folder, name) in enumerate(dict.fromkeys(files)):
        path = folder / name
        try:
            if path.is_symlink() or not path.is_file():
                continue
            with path.open("rb") as handle:
                start = handle.read(65536)
                if not text.is_text(start.decode("utf-8", errors="replace").replace("\0", "")):
                    continue
                budget -= path.stat().st_size
                if budget < 0 or count >= STAGE_FILES_LIMIT:
                    return None
                raw = start + handle.read()
        except (OSError, ValueError):
            continue
        content = raw.decode("utf-8", errors="replace").replace("\0", "")
        if count >= STAGE_COMPARED and not text.secret_findings(content):
            continue
        # `./` makes the path relative to the directory, as ls-files printed it.
        _code, before = gitcall.run(folder, "cat-file", "blob", f":./{name}")
        known = set(before.replace("\0", "").split("\n"))
        out += [line for line in content.split("\n") if line not in known]
    return "\n".join(out)


def trufflehog_scan(added: str) -> str | None:
    """A one-line description when TruffleHog's detectors match the lines a staged change adds;
    None when clean or when the binary is absent. Only added lines are scanned, so removing a
    leaked key is never blocked. The text goes to ``trufflehog stdin`` with verification and the
    update check off, so the scan makes no network call and a candidate is never tried against
    a provider from a hook."""
    binary = shutil.which("trufflehog")
    if not binary or not added.strip():
        return None
    try:
        result = subprocess.run(
            [
                binary,
                "stdin",
                "--no-verification",
                "--results=unverified",
                "--json",
                "--no-update",
                "--fail",
                "--log-level=-1",
            ],
            input=added,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != TRUFFLEHOG_FOUND:
        return None
    detectors: list[str] = []
    for line in result.stdout.splitlines():
        if not line.startswith("{"):
            continue
        try:
            name = json.loads(line).get("DetectorName")
        except ValueError:
            continue
        if isinstance(name, str) and name not in detectors:
            detectors.append(name)
    named = ", ".join(detectors[:3]) if detectors else "a credential"
    return f"trufflehog: {named} detected in the staged changes"


def first_unpushed(cwd: Path | None) -> bool:
    """True when a commit now would be the branch's first unpushed commit (every commit on
    HEAD is already on a remote), or when git cannot say. The doubt fails closed, so the
    commit asks rather than slipping through."""
    if cwd is None:
        return True
    code, remotes = gitcall.run(cwd, "remote")
    if code != 0 or not remotes.strip():
        return True  # no remote to diff against: the safe answer is to ask
    code, count = gitcall.run(cwd, "rev-list", "HEAD", "--not", "--remotes", "--count")
    if code != 0 or not count.strip().isdigit():
        return True
    return int(count.strip()) == 0


def head_sha(cwd: Path) -> str | None:
    """The sha of the commit at HEAD, or None when there is no HEAD (an unborn branch) or
    git cannot answer."""
    code, out = gitcall.run(cwd, "rev-parse", "HEAD")
    return (out.strip() or None) if code == 0 else None


def head_age_seconds(cwd: Path) -> float | None:
    """Seconds since the commit at HEAD was made, or None when there is no HEAD."""
    code, out = gitcall.run(cwd, "log", "-1", "--format=%ct")
    if code != 0 or not out.strip().isdigit():
        return None
    return max(0.0, time.time() - int(out.strip()))


def head_message(cwd: Path) -> str:
    """The message of the commit at HEAD, for the check after a commit ran."""
    code, out = gitcall.run(cwd, "log", "-1", "--format=%B")
    return out if code == 0 else ""


# The most commits one ref update is checked for; a larger update (an import, a long rebase) is
# let through with a notice, because the pull request check scans what reaches the forge.
LANDED_LIMIT = 200
HEX_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")


# The git hooks have no time limit of their own.
SCAN_SECONDS = 60


def is_zero(sha: str) -> bool:
    """The null object id, in a SHA-1 or a SHA-256 repository."""
    return set(sha) == {"0"}


def _new_commits(cwd: Path, *revisions: str) -> list[str] | None:
    """What rev-list names, or None when there are more than LANDED_LIMIT. Raises ScanError when
    git cannot answer."""
    code, out = gitcall.run(
        cwd, "rev-list", f"--max-count={LANDED_LIMIT + 1}", *revisions, timeout=SCAN_SECONDS
    )
    if code != 0:
        raise ScanError("git could not list the new commits, so they were not scanned")
    shas = out.split()
    return None if len(shas) > LANDED_LIMIT else shas


class ScanError(Exception):
    """A scan that could not read what it checks. It refuses: unread is not clean."""


def landed_commits(cwd: Path, updates: list[tuple[str, str, str]]) -> list[str] | None:
    """The commits a reference transaction is about to make reachable from a local branch for
    the first time: each new branch tip, minus everything a branch, here or on a remote, or a tag
    already reaches. A fetched branch, a reset to a remote branch or a new branch at a release tag
    adds none. HEAD does not count as reached: a rebase commits on a detached HEAD. A tag put on an
    unchecked commit is left to the push check. None when there are more than LANDED_LIMIT."""
    tips = [
        new
        for _old, new, ref in updates
        if ref.startswith("refs/heads/") and HEX_SHA_RE.match(new) and not is_zero(new)
    ]
    if not tips:
        return []
    return _new_commits(cwd, *tips, "--not", "--branches", "--remotes", "--tags")


def pushed_commits(cwd: Path, pushes: list[tuple[str, str]]) -> tuple[list[str], set[str]] | None:
    """The commits a push sends that no remote branch known here holds, from (local sha, remote
    sha) pairs, and those of them that may be old history: a tag reaches them, or no remote branch
    is known at all. git does not say offline which tags a remote has, or what an unknown remote
    holds. None when there are more than LANDED_LIMIT."""
    tips = [local for local, _remote in pushes if HEX_SHA_RE.match(local) and not is_zero(local)]
    if not tips:
        return [], set()
    known = [
        remote
        for _local, remote in pushes
        if HEX_SHA_RE.match(remote)
        and not is_zero(remote)
        and gitcall.run(cwd, "cat-file", "-e", remote + "^{commit}")[0] == 0
    ]
    shas = _new_commits(cwd, *tips, "--not", "--remotes", *known)
    if shas is None:
        return None
    if not known:
        code, refs = gitcall.run(cwd, "for-each-ref", "--count=1", "refs/remotes")
        if code == 0 and not refs.strip():
            return shas, set(shas)
    untagged = _new_commits(cwd, *tips, "--not", "--remotes", "--tags", *known) if shas else []
    return shas, set(shas) - set(untagged or [])


def commit_findings(
    cwd: Path, shas: list[str], cfg: config_mod.Config, limit: int | None = None
) -> list[str]:
    """ATTR-1, ATTR-2 and SECRET-1 over commits, one line per finding. A merge is read as the
    lines no parent has. Raises ScanError when a commit cannot be read, or its files hold more
    than ``limit`` bytes."""
    lines: list[str] = []
    changes: dict[str, list[Change]] = {}
    sizes: dict[str, int] | None = {}
    if shas and cfg.scan_staged:
        code, raw = gitcall.run(
            cwd, "show", "--format=%x01%H", *RAW_FLAGS, "-c", *shas, timeout=SCAN_SECONDS
        )
        changes = _raw_changes(raw)
        sizes = _sizes(cwd, [c for of_one in changes.values() for c in of_one])
        if code != 0 or sizes is None:
            raise ScanError("git could not read the new commits, so they were not scanned")
    for sha in shas:
        code, message = gitcall.run(cwd, "log", "-1", "--format=%B", sha, timeout=SCAN_SECONDS)
        if code != 0:
            raise ScanError(f"git could not read commit {sha[:7]}, so it was not scanned")
        for finding in text.attribution_findings(message, cfg):
            lines.append(f"{finding.rule} {sha[:7]}: {finding.describe()}")
        files = changes.get(sha, [])
        if not files:
            continue
        if limit is not None and sum(sizes.get(c.after, 0) for c in files) > limit:
            raise ScanError(f"commit {sha[:7]} is too large to scan here, so it was not scanned")
        show = ("show", "--format=", "-c", *gitcall.DIFF_FLAGS, sha)
        added = _added(cwd, files, sizes, SCAN_SECONDS, *show)
        if added is None:
            raise ScanError(f"git could not read commit {sha[:7]}, so it was not scanned")
        for finding in text.secret_findings(added, cfg.extra_secret_patterns):
            lines.append(
                f"SECRET-1 {sha[:7]}: {finding.name} at added line {finding.line} (value withheld)"
            )
    return lines


def landed_findings(
    cwd: Path, updates: list[tuple[str, str, str]], cfg: config_mod.Config
) -> tuple[list[str], int | None]:
    """ATTR-1, ATTR-2 and SECRET-1 over the commits a branch update is about to land, however
    they were made: --no-verify skips commit-msg and pre-commit, not this check. Returns the
    findings as lines and the number of commits checked (None when over the limit)."""
    shas = landed_commits(cwd, updates)
    return ([], None) if shas is None else (commit_findings(cwd, shas, cfg), len(shas))


def pushed_findings(
    cwd: Path, pushes: list[tuple[str, str]], cfg: config_mod.Config
) -> tuple[list[str], list[str], int | None]:
    """The same check over the commits a push sends. A program that writes commits through a
    library (GitPython, an MCP git server) runs no git hook when it commits; its push does.
    Returns what refuses the push, what only warns (attribution in commits that may be old
    history, which nobody should have to rewrite), and the number of commits checked."""
    sent = pushed_commits(cwd, pushes)
    if sent is None:
        return [], [], None
    shas, old = sent
    refused = commit_findings(cwd, [s for s in shas if s not in old], cfg)
    warned: list[str] = []
    for line in commit_findings(cwd, [s for s in shas if s in old], cfg):
        (refused if line.startswith("SECRET-1") else warned).append(line)
    return refused, warned, len(shas)


# PowerShell ---------------------------------------------------------------------------------

# Syntax the POSIX parser reads differently, or not at all.
POWERSHELL_ONLY_RE = re.compile(
    r"[`$(){}]|(?<!&)&(?!&)|@['\"]|--%|\b(?:iex|invoke-expression)\b", re.IGNORECASE
)
# A string PowerShell takes as it stands, so nothing in it is syntax.
POWERSHELL_LITERAL_RE = re.compile(r"(?<!@)(?:'[^'\n]*'|\"[^\"`$\n]*\")")
POWERSHELL_WRITE_RE = re.compile(
    r"\b(?:(?:set|add|clear)-content|out-file|tee-object|(?:new|remove|move|copy|rename|set)-item"
    r"|sc|ac|clc|ni|ri|rm|rmdir|del|erase|rd|mi|mv|move|ci|cp|copy|rni|ren|tee)\b|>",
    re.IGNORECASE,
)
POWERSHELL_ENV_RE = re.compile(
    r"\b(?:get-childitem|gci|ls|dir|get-item|gi|get-content|gc|cat|type)\s+(?:-path\s+)?env:"
    r"|\$env:\w*(?:token|secret|password|passwd|api_?key|credential)\w*\s*(?:$|[;|\"'])",
    re.IGNORECASE,
)


def decide_powershell(
    command: str,
    cwd: Path | None = None,
    cfg: config_mod.Config | None = None,
    session: str = "",
) -> Decision:
    """A PowerShell command. The parser reads POSIX shell, and a plain ``git push`` is the same in
    both, so plain commands get the shell's decision. A git or forge command inside PowerShell's
    own syntax cannot be read and is refused (TRACE-1), and the words of the command are checked
    for secret files (SECRET-3), secret variables (SECRET-2) and the guard's configuration
    (GUARD-2)."""
    cfg = cfg or config_mod.Config()
    titles, fixes = registry.titles(), registry.fixes()
    plain = re.sub(r"(?i)\b(git|gh|glab)\.exe\b", r"\1", command)
    decision = decide(plain, cwd, cfg, session)
    more = Decision()

    def add(permission: str, rule: str, reason: str) -> None:
        if rule not in decision.rules:
            title = titles.get(rule, rule)
            more.add(permission, rule, f"{title}: {reason}", fixes.get(rule, ""))

    words = [w for w in re.split(r"[\s'\",;|(){}=<>]+", plain.replace("\\", "/")) if w]
    secret = next((w for w in words if command_mod.is_secret_file(w.lower())), "")
    if secret:
        add("ask", "SECRET-3", f"{secret} holds credentials by name")
    if POWERSHELL_ENV_RE.search(plain):
        add("ask", "SECRET-2", "the command prints the environment or a secret in it")
    guarded = next((w for w in words if command_mod.is_guard_config(w)), "")
    if guarded and POWERSHELL_WRITE_RE.search(plain):
        add(
            "ask", "GUARD-2", f"the command may change {guarded}, which changes what the guard does"
        )
    apply_mode(more, cfg, titles, fixes)
    syntax = POWERSHELL_ONLY_RE.search(POWERSHELL_LITERAL_RE.sub("", plain))
    if decision.permission != "deny" and looks_gated(plain) and syntax:
        more.add(
            "deny",
            "TRACE-1",
            f"{titles.get('TRACE-1', 'TRACE-1')}: the guard cannot read this git or forge command "
            "inside PowerShell syntax; run it alone, with plain arguments",
        )
    decision.rules += [rule for rule in more.rules if rule not in decision.rules]
    decision.reasons += more.reasons
    if more.permission != "allow" and decision.permission != "deny":
        decision.permission = more.permission
    return decision


def decide_upload(
    tool: str, paths: list[str], cwd: Path | None = None, cfg: config_mod.Config | None = None
) -> Decision:
    """A tool that sends files out of the session: a secret file is held as a read of it is
    (SECRET-3)."""
    decision = decide_files("Read", paths, cwd, cfg)
    if decision.rules:
        decision.reasons.append(f"{tool} would send the file out of this session")
    return decision


def decide_code_host(
    tool: str, arguments: object, cfg: config_mod.Config | None = None
) -> Decision:
    """Claude Code's CodeHost tool posts to the forge under the user's name (ASK-3). It has no
    published input format, so every string it carries is scanned for attribution (ATTR-1) and
    key-shaped literals (SECRET-1)."""
    cfg = cfg or config_mod.Config()
    titles, fixes = registry.titles(), registry.fixes()
    decision = Decision()
    carried = "\n".join(strings_in(arguments))

    def add(permission: str, rule: str, reason: str) -> None:
        decision.add(permission, rule, f"{titles.get(rule, rule)}: {reason}", fixes.get(rule, ""))

    for finding in text.attribution_findings(carried, cfg):
        add("deny", finding.rule, f"{finding.name} ({finding.excerpt})")
    for finding in text.secret_findings(carried, cfg.extra_secret_patterns):
        add("deny", "SECRET-1", f"{finding.name} in the text {tool} posts")
    if cfg.confirm_post:
        add("ask", "ASK-3", f"{tool} publishes or changes something on the forge")
    apply_mode(decision, cfg, titles, fixes)
    return decision


def strings_in(value: object, depth: int = 0) -> list[str]:
    """Every string inside a tool's JSON input."""
    if isinstance(value, str):
        return [value]
    children = value.values() if isinstance(value, dict) else value
    if depth > 20 or not isinstance(value, (dict, list)):
        return []
    return [found for child in children for found in strings_in(child, depth + 1)]


def separate_sessions(
    decision: Decision,
    merges: list[tuple[int | None, str]],
    session: str,
    cwd: Path | None,
    cfg: config_mod.Config,
) -> None:
    """REVIEW-13: in agent mode, with review.separate_sessions on, a merge is refused unless a
    session other than the one that opened the request recorded a review of it; when no session
    here opened it, a session other than the one merging. ``merges`` holds each merge's number
    and branch (either may be empty; an empty branch means the current one)."""
    if not (cfg.separate_sessions and cfg.agent_decides and merges):
        return
    titles = registry.titles()
    fixes = registry.fixes()

    def refuse(reason: str) -> None:
        decision.add(
            "deny",
            "REVIEW-13",
            f"{titles.get('REVIEW-13', 'REVIEW-13')}: {reason}",
            fixes.get("REVIEW-13", ""),
        )

    if not session:
        refuse("the hook got no session id, so it cannot tell who reviewed the change")
        return
    acts = record.read_acts(cwd) if cwd is not None else []
    for pr, branch in merges:
        if pr is None and not branch and cwd is not None:
            branch = command_mod.current_branch(cwd) or ""
        if pr is None:
            opened = [a for a in acts if a.get("act") == "open" and a.get("branch") == branch]
            pr = opened[-1].get("pr") if opened and isinstance(opened[-1].get("pr"), int) else None
        if pr is None:
            refuse("the merge names no pull request number the record knows; name it by number")
            continue
        branches = {a.get("branch") for a in acts if a.get("pr") == pr and a.get("branch")}
        if branch:
            branches.add(branch)

        def about(entry: dict, pr: int = pr, branches: set = branches) -> bool:
            return entry.get("pr") == pr or (
                entry.get("pr") is None and entry.get("branch") in branches
            )

        authors = {a.get("session") for a in acts if a.get("act") == "open" and about(a)}
        reviewers = {a.get("session") for a in acts if a.get("act") == "review" and about(a)}
        others = reviewers - authors if authors else reviewers - {session}
        if not others:
            who = "the session that opened it" if authors else "this session"
            refuse(f"pull request {pr} has no review recorded from a session other than {who}")
