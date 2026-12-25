"""Per-repository configuration from ``.agentic-sdlc.json``.

Every key has a default. The file is optional. Unknown keys are reported, never fatal: a
hook that refuses to run because of a typo in its own config would block every command.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from . import gitcall, registry

try:  # the parser moved in 3.11, and the old name warns
    from re import _parser as sre_parse  # type: ignore[attr-defined]
except ImportError:
    import sre_parse  # type: ignore[no-redef]

CONFIG_NAME = ".agentic-sdlc.json"
SCANNERS = ("trufflehog", "none")
CONFIRM_SCOPES = ("each", "slice", "off")
# Set by whoever launches a run that nobody watches. Read from the hook's own environment, which
# is Claude Code's, so neither committed config nor a command the agent runs can set it.
UNATTENDED_ENV = "AGENTIC_SDLC_UNATTENDED"

# Names that identify a tool when they appear inside a trailer, a footer or a sign-off.
# Wide on purpose: in that position a match is unambiguous.
TRAILER_VENDORS = [
    "claude",
    "claude code",
    "claude-code",
    "anthropic",
    "copilot",
    "chatgpt",
    "openai",
    "gpt",
    "gemini",
    "cursor",
    "codex",
    "devin",
    "aider",
    "windsurf",
    "cline",
    "kimi",
    "qwen",
    "deepseek",
    "mistral",
    "llama",
    "grok",
    "amp",
    "opencode",
    "jules",
    "antigravity",
    "ai assistant",
]

# Names a strict repository refuses anywhere in change text. Narrow on purpose: "cursor",
# "amp" or "llama" are ordinary words in a commit message about code.
STRICT_VENDORS = [
    "claude",
    "claude code",
    "claude-code",
    "anthropic",
    "copilot",
    "chatgpt",
    "openai",
    "gemini",
    "codex",
    "devin",
    "aider",
    "windsurf",
    "cline",
    "kimi",
    "qwen",
    "deepseek",
]

VENDOR_EMAIL_DOMAINS = [
    "anthropic.com",
    "cursor.com",
    "cursor.sh",
    "openai.com",
    "devin.ai",
    "cognition.ai",
    "aider.chat",
    "codeium.com",
    "windsurf.com",
    "sourcegraph.com",
    "ampcode.com",
]


# Who answers an ask (AGENT-1): the agent decides by default; "confirm" puts a person in front of
# every ask. The environment overrides the file, and a value it does not know means confirm.
MODE_ENV = "AGENTIC_SDLC_MODE"
MODES = ("agent", "confirm")


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def unattended_from_env() -> bool:
    """True when the launcher marked this run as one that nobody watches (RUN-1)."""
    return _env_flag(UNATTENDED_ENV)


# What marks a command as reaching production (PROD-1): a word in a host, URL, profile,
# context or variable name, matched where no letter or digit comes before it and no letter after
# it, so prod-db, $PROD_URL and orders-production match and products, nonprod and preprod do not.
DEFAULT_PRODUCTION_MARKERS = ("prod", "production")
# Database clients whose writes to production the hook refuses (PROD-1).
DEFAULT_DB_CLIENTS = (
    "psql",
    "pg_restore",
    "mysql",
    "mariadb",
    "sqlcmd",
    "mongosh",
    "mongo",
    "redis-cli",
    "cqlsh",
    "clickhouse-client",
    "clickhouse",
)


def marker_pattern(marker: str) -> re.Pattern[str]:
    """A production marker as a case-insensitive pattern bounded by non-letters."""
    return re.compile(rf"(?<![A-Za-z0-9])(?:{marker})(?![A-Za-z])", re.IGNORECASE)


@dataclass
class Config:
    protected_branches: list[str] = field(default_factory=lambda: ["main", "master"])
    attribution_mode: str = "patterns"
    vendors: list[str] = field(default_factory=list)
    mode: str = "agent"
    confirm_commit: bool = True
    confirm_push: bool = True
    confirm_post: bool = True
    confirm_scope: str = "each"
    quiet_rules: list[dict[str, Any]] = field(default_factory=list)
    deny_add_all: bool = True
    deny_commit_all: bool = True
    scan_staged: bool = True
    scanner: str = "trufflehog"
    extra_secret_patterns: list[str] = field(default_factory=list)
    extra_posting_commands: list[str] = field(default_factory=list)
    mcp_forge_servers: list[str] = field(default_factory=list)
    separate_sessions: bool = False
    record_decisions: bool = False
    record_shadow: bool = False
    record_path: str = ""
    trace_untracked: str = "allow"
    unattended_push: list[str] = field(default_factory=list)
    production_markers: list[re.Pattern[str]] = field(
        default_factory=lambda: [marker_pattern(m) for m in DEFAULT_PRODUCTION_MARKERS]
    )
    production_clients: frozenset[str] = frozenset(DEFAULT_DB_CLIENTS)
    source: Path | None = None
    problems: list[str] = field(default_factory=list)

    @property
    def strict(self) -> bool:
        return self.attribution_mode == "strict"

    @property
    def trailer_vendors(self) -> list[str]:
        return _merge(TRAILER_VENDORS, self.vendors)

    @property
    def strict_vendors(self) -> list[str]:
        return _merge(STRICT_VENDORS, self.vendors)

    @property
    def shadow(self) -> bool:
        """Record what the hook would decide and let everything through."""
        return self.record_shadow or _env_flag("AGENTIC_SDLC_SHADOW")

    @property
    def effective_mode(self) -> str:
        """agent or confirm, after the environment's override (AGENT-1)."""
        env = os.environ.get(MODE_ENV, "").strip().lower()
        if env:
            return env if env in MODES else "confirm"
        return self.mode

    @property
    def agent_decides(self) -> bool:
        """The agent answers its own asks; the guard records them (AGENT-1)."""
        return self.effective_mode == "agent"

    @property
    def unattended(self) -> bool:
        """In confirm mode, nobody can answer a prompt in this run, so an ask is refused (RUN-1).
        In agent mode there is no ask to refuse, and the signal changes nothing."""
        return not self.agent_decides and unattended_from_env()

    @property
    def recording(self) -> bool:
        return self.record_decisions or self.shadow or _env_flag("AGENTIC_SDLC_RECORD")


def _shown(value: object) -> str:
    """A name from the configuration as it appears in a problem. Problems reach the decision
    record and the terminal, so anything but a plain name is quoted, escaped and cut."""
    name = str(value)
    return name if re.fullmatch(r"[\w.$-]{1,60}", name) else ascii(name)[:60]


def _merge(base: list[str], extra: list[str]) -> list[str]:
    out = list(base)
    for item in extra:
        low = item.strip().lower()
        if low and low not in out:
            out.append(low)
    return out


def from_dict(data: dict[str, Any], source: Path | None = None) -> Config:
    """Build a Config from parsed JSON, collecting problems instead of raising."""
    cfg = Config(source=source)
    problems = cfg.problems
    known_top = {
        "$schema",
        "version",
        "protected_branches",
        "attribution",
        "confirm",
        "mode",
        "stage",
        "secrets",
        "posting",
        "production",
        "review",
        "record",
        "trace",
        "unattended",
    }
    for key in data:
        if key not in known_top:
            problems.append(f"unknown key {_shown(key)}")
    version = data.get("version", 1)
    if version != 1:
        problems.append(f"unsupported version {_shown(version)}; expected 1")

    branches = data.get("protected_branches")
    if branches is not None:
        if _is_str_list(branches):
            cfg.protected_branches = [b.strip() for b in branches if b.strip()]
        else:
            problems.append("protected_branches must be an array of strings")

    attribution = data.get("attribution") or {}
    if isinstance(attribution, dict):
        mode = attribution.get("mode", "patterns")
        if mode in ("patterns", "strict"):
            cfg.attribution_mode = mode
        else:
            problems.append("attribution.mode must be patterns or strict")
        vendors = attribution.get("vendors")
        if vendors is not None:
            if _is_str_list(vendors):
                cfg.vendors = [v.lower() for v in vendors]
            else:
                problems.append("attribution.vendors must be an array of strings")
    else:
        problems.append("attribution must be an object")

    mode = data.get("mode", "agent")
    if isinstance(mode, str) and mode in MODES:
        cfg.mode = mode
    else:
        # A typo fails toward a person, as an unknown value in the environment does.
        cfg.mode = "confirm"
        problems.append("mode must be agent or confirm")

    confirm = data.get("confirm") or {}
    if isinstance(confirm, dict):
        cfg.confirm_commit = _flag(confirm, "commit", True, problems, "confirm")
        cfg.confirm_push = _flag(confirm, "push", True, problems, "confirm")
        cfg.confirm_post = _flag(confirm, "post", True, problems, "confirm")
        scope = confirm.get("scope", "each")
        if scope in CONFIRM_SCOPES:
            cfg.confirm_scope = scope
        else:
            problems.append("confirm.scope must be each, slice or off")
        quiet = confirm.get("quiet_rules", [])
        if isinstance(quiet, list):
            for entry in quiet:
                parsed_entry = _quiet_rule(entry, problems)
                if parsed_entry is not None:
                    cfg.quiet_rules.append(parsed_entry)
        else:
            problems.append("confirm.quiet_rules must be an array of {rule, until} objects")
    else:
        problems.append("confirm must be an object")
    if cfg.confirm_scope == "off":
        cfg.confirm_commit = cfg.confirm_push = cfg.confirm_post = False

    trace = data.get("trace") or {}
    if isinstance(trace, dict):
        untracked = trace.get("untracked", "allow")
        if untracked in ("allow", "ask", "deny"):
            cfg.trace_untracked = untracked
        else:
            problems.append("trace.untracked must be allow, ask or deny")
    else:
        problems.append("trace must be an object")

    production = data.get("production") or {}
    if isinstance(production, dict):
        markers = production.get("markers")
        if markers is not None:
            if _is_str_list(markers):
                compiled = []
                for marker in markers:
                    try:
                        compiled.append(marker_pattern(marker))
                    except re.error as exc:
                        problems.append(
                            f"production.markers {_shown(marker)} is not a pattern: {exc}"
                        )
                cfg.production_markers = compiled
            else:
                problems.append("production.markers must be an array of strings")
        clients = production.get("clients")
        if clients is not None:
            if _is_str_list(clients):
                cfg.production_clients = frozenset(c.strip() for c in clients if c.strip())
            else:
                problems.append("production.clients must be an array of strings")
    else:
        problems.append("production must be an object")

    stage = data.get("stage") or {}
    if isinstance(stage, dict):
        cfg.deny_add_all = _flag(stage, "deny_add_all", True, problems, "stage")
        cfg.deny_commit_all = _flag(stage, "deny_commit_all", True, problems, "stage")
    else:
        problems.append("stage must be an object")

    secrets = data.get("secrets") or {}
    if isinstance(secrets, dict):
        cfg.scan_staged = _flag(secrets, "scan_staged", True, problems, "secrets")
        scanner = secrets.get("scanner", "trufflehog")
        if scanner in SCANNERS:
            cfg.scanner = scanner
        else:
            problems.append("secrets.scanner must be trufflehog or none")
        if "use_gitleaks" in secrets:  # the 1.0 key; gitleaks is retired
            legacy = _flag(secrets, "use_gitleaks", True, problems, "secrets")
            cfg.scanner = "trufflehog" if legacy else "none"
            problems.append(
                "secrets.use_gitleaks is replaced by secrets.scanner (trufflehog or none)"
            )
        extra = secrets.get("extra_patterns", [])
        if _is_str_list(extra):
            cfg.extra_secret_patterns = list(extra)
        else:
            problems.append("secrets.extra_patterns must be an array of strings")
    else:
        problems.append("secrets must be an object")

    record = data.get("record") or {}
    if isinstance(record, dict):
        cfg.record_decisions = _flag(record, "decisions", False, problems, "record")
        cfg.record_shadow = _flag(record, "shadow", False, problems, "record")
        path_value = record.get("path", "")
        if isinstance(path_value, str):
            if path_value and not _record_name(path_value):
                problems.append("record.path must name a .jsonl file")
            else:
                cfg.record_path = path_value
        else:
            problems.append("record.path must be a string")
    else:
        problems.append("record must be an object")

    unattended = data.get("unattended") or {}
    if isinstance(unattended, dict):
        for key in unattended:
            if key != "push_branches":
                problems.append(f"unknown key unattended.{_shown(key)}")
        pushes = unattended.get("push_branches", [])
        if _is_str_list(pushes):
            cfg.unattended_push = [p.strip() for p in pushes if p.strip()]
        else:
            problems.append("unattended.push_branches must be an array of strings")
    else:
        problems.append("unattended must be an object")

    review = data.get("review") or {}
    if isinstance(review, dict):
        for key in review:
            if key != "separate_sessions":
                problems.append(f"unknown key review.{_shown(key)}")
        separate = review.get("separate_sessions", False)
        if isinstance(separate, bool):
            cfg.separate_sessions = separate
        else:
            problems.append("review.separate_sessions must be true or false")
    else:
        problems.append("review must be an object")

    posting = data.get("posting") or {}
    if isinstance(posting, dict):
        for key in posting:
            if key not in ("extra_commands", "mcp_servers"):
                problems.append(f"unknown key posting.{_shown(key)}")
        extra = posting.get("extra_commands", [])
        if _is_str_list(extra):
            cfg.extra_posting_commands = list(extra)
        else:
            problems.append("posting.extra_commands must be an array of strings")
        servers = posting.get("mcp_servers", [])
        if _is_str_list(servers) and all(_compiles(p) for p in servers):
            cfg.mcp_forge_servers = [p for p in servers if p.strip() and not _slow(p)]
            if any(_slow(p) for p in servers):
                problems.append(
                    f"posting.mcp_servers patterns are at most {PATTERN_LIMIT} characters with no "
                    "repeat inside a repeat; the others were dropped"
                )
        else:
            problems.append("posting.mcp_servers must be an array of regular expressions")
    else:
        problems.append("posting must be an object")
    return cfg


def _compiles(pattern: str) -> bool:
    try:
        re.compile(pattern)
    except re.error:
        return False
    return True


PATTERN_LIMIT = 200


def _slow(pattern: str) -> bool:
    """A server-name pattern that could take exponential time: too long, or a variable repeat
    or an alternative inside another repeat. The hook matches it on every MCP call."""
    try:
        return len(pattern) > PATTERN_LIMIT or _nested_repeat(sre_parse.parse(pattern), False)
    except (re.error, RecursionError):
        return True


def _nested_repeat(node: Any, inside: bool) -> bool:
    if isinstance(node, tuple) and len(node) == 2 and "REPEAT" in str(node[0]):
        low, high, body = node[1]
        return (inside and low != high) or _nested_repeat(body, inside or int(high) > 1)
    if isinstance(node, tuple) and len(node) == 2 and str(node[0]) == "BRANCH" and inside:
        return True
    if isinstance(node, (tuple, list, sre_parse.SubPattern)):
        return any(_nested_repeat(child, inside) for child in node)
    return False


def _quiet_rule(entry: Any, problems: list[str]) -> dict[str, Any] | None:
    """One quiet_rules entry as {"rule": id, "until": date}, or None with a problem noted.
    Only an ask rule can be quieted; an expired entry is kept but warns, so a quiet period
    cannot silently run forever."""
    if not isinstance(entry, dict):
        problems.append("confirm.quiet_rules entries must be objects with rule and until")
        return None
    rule, until = entry.get("rule"), entry.get("until")
    if not isinstance(rule, str) or not isinstance(until, str):
        problems.append("confirm.quiet_rules entries need a rule id and an until date")
        return None
    known = registry.by_id()
    if rule not in known:
        problems.append(f"confirm.quiet_rules names unknown rule {_shown(rule)}")
        return None
    if known[rule].get("decision") == "deny":
        problems.append(f"confirm.quiet_rules cannot suppress deny rule {rule}")
        return None
    if known[rule].get("decision") != "ask":
        problems.append(f"confirm.quiet_rules rule {rule} is not an ask rule")
        return None
    try:
        until_date = date.fromisoformat(until)
    except ValueError:
        problems.append(f"confirm.quiet_rules until must be a YYYY-MM-DD date, got {_shown(until)}")
        return None
    if until_date < datetime.now(timezone.utc).date():
        problems.append(f"confirm.quiet_rules entry for {rule} expired on {until_date}")
    return {"rule": rule, "until": until_date}


def _flag(obj: dict[str, Any], key: str, default: bool, problems: list[str], section: str) -> bool:
    value = obj.get(key, default)
    if isinstance(value, bool):
        return value
    problems.append(f"{section}.{key} must be true or false")
    return default


def _is_str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _record_name(value: str) -> bool:
    return value.endswith(".jsonl") and value.isprintable()


def contained_record_path(value: str, cwd: Path) -> Path | None:
    """The file record.path names, when the hook may append to it, else None. The value comes
    from a file anyone can commit, so after links are resolved it must be a .jsonl file inside
    the worktree or the git directory (the folder itself outside a repository), and be new or a
    regular file."""
    if not _record_name(value):
        return None
    roots = [root for root in (git_toplevel(cwd), git_common_dir(cwd)) if root] or [cwd]
    try:
        path = (cwd / value).resolve()
        inside = any(root.resolve() in path.parents for root in roots)
        if inside and _record_name(path.name) and (path.is_file() or not path.exists()):
            return path
    except (OSError, ValueError, RuntimeError):
        return None
    return None


def find_config_file(cwd: Path) -> Path | None:
    """The nearest ``.agentic-sdlc.json`` from ``cwd`` up to the git top level, or up to the
    filesystem root when ``cwd`` is not inside a repository."""
    top = git_toplevel(cwd)
    current = cwd.resolve()
    stop = top.resolve() if top else None
    while True:
        candidate = current / CONFIG_NAME
        if candidate.is_file():
            return candidate
        if stop is not None and current == stop:
            return None
        if current.parent == current:
            return None
        current = current.parent


def _git_line(cwd: Path, *args: str) -> str | None:
    """The first line git prints for a read-only query, or None when git fails or is absent."""
    code, out = gitcall.run(cwd, *args)
    return (out.strip() or None) if code == 0 else None


# Per-directory answers to the two git path queries, and parsed configs by (path, mtime).
# Both are pure per-repository facts; a hook process asks them on every Bash call.
_TOPLEVEL_CACHE: dict[Path, Path | None] = {}
_COMMON_DIR_CACHE: dict[Path, Path | None] = {}
_CONFIG_CACHE: dict[Path, tuple[float, Config]] = {}


def git_toplevel(cwd: Path) -> Path | None:
    if cwd not in _TOPLEVEL_CACHE:
        line = _git_line(cwd, "rev-parse", "--show-toplevel")
        _TOPLEVEL_CACHE[cwd] = Path(line) if line else None
    return _TOPLEVEL_CACHE[cwd]


def git_common_dir(cwd: Path) -> Path | None:
    """The common git directory: `.git`, or the main repository's for a worktree."""
    if cwd not in _COMMON_DIR_CACHE:
        line = _git_line(cwd, "rev-parse", "--git-common-dir")
        path = Path(line) if line else None
        _COMMON_DIR_CACHE[cwd] = (
            (path if path.is_absolute() else cwd / path).resolve() if path else None
        )
    return _COMMON_DIR_CACHE[cwd]


def load(cwd: Path) -> Config:
    """Config for a working directory: the nearest file, or the defaults. The parsed Config
    is cached by the file's path and mtime, so a hook call re-parses only after the file
    changed; a directory with no config file costs no subprocess after the first lookup."""
    path = find_config_file(cwd)
    if path is None:
        return Config()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = None
    if mtime is not None:
        cached = _CONFIG_CACHE.get(path)
        if cached is not None and cached[0] == mtime:
            return cached[1]
    cfg = _parse_file(path)
    if cfg.record_path and contained_record_path(cfg.record_path, cwd) is None:
        cfg.problems.append(
            "record.path must stay inside the repository; the default record is used"
        )
    if mtime is not None:
        _CONFIG_CACHE[path] = (mtime, cfg)
    return cfg


def _parse_file(path: Path) -> Config:
    """A file the guard cannot read may have set confirm mode, so it means confirm until fixed."""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        cfg = Config(source=path, mode="confirm")
        cfg.problems.append(f"{path.name} unreadable: {exc}")
        return cfg
    if not isinstance(data, dict):
        cfg = Config(source=path, mode="confirm")
        cfg.problems.append(f"{path.name} must hold a JSON object")
        return cfg
    return from_dict(data, path)
