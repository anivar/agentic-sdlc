"""Shell command analysis for the git and forge rules.

A Bash tool call carries one string that may hold several simple commands joined by
``&&``, ``||``, ``;``, pipes and newlines, plus heredocs. This module splits it, classifies
each simple command and extracts the change text it carries (commit messages, PR bodies,
issue text, release notes) so the text rules can run before anything is sent.

The parser is deliberately tolerant: it never raises on odd input, and when it cannot
tell, it reports what it saw and lets ``guard`` decide conservatively.
"""

from __future__ import annotations

import contextlib
import fnmatch
import glob
import itertools
import os
import re
import shlex
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeVar, cast

from . import gitcall

OPERATORS = {"&&", "||", ";", ";;", ";&", ";;&", "|", "|&", "&", "(", ")", "{", "}"}
# shlex returns a run of punctuation as one token: ``(ls); git push`` holds ``);``.
PUNCTUATION_RUN_RE = re.compile(r"^[();<>|&]{2,}$")
PUNCTUATION_RE = re.compile(r"&>>|&>|<<<|<<|<&|<>|<|>>|>\||>&|>|&&|\|\||\|&|;;&|;;|;&|[();|&]")
# Shell words that come before a command and are not one.
RESERVED_WORDS = {"if", "then", "elif", "else", "while", "until", "do", "!", "coproc"}
# Programs that run another program: dropped, with their own options, before classification.
# The value is the set of options that take an argument.
WRAPPER_OPTION_ARGS: dict[str, set[str]] = {
    "command": set(),
    "exec": {"-a"},
    "builtin": set(),
    "nohup": set(),
    "time": {"-f", "--format", "-o", "--output"},
    "sudo": {"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-T", "-U", "--user", "--group"},
    "doas": {"-u", "-C"},
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n", "-p", "--class", "--classdata"},
    "timeout": {"-k", "--kill-after", "-s", "--signal"},
    "gtimeout": {"-k", "--kill-after", "-s", "--signal"},
    "flock": {"-w", "--timeout", "--wait", "-E", "--conflict-exit-code"},
    "taskset": set(),
    "strace": {"-o", "-e", "-p", "-s", "-u", "-E", "-a", "-b", "-P", "-S", "-X"},
    "watch": {"-n", "--interval"},
    "xargs": {
        "-n",
        "-I",
        "-i",
        "-L",
        "-l",
        "-P",
        "-s",
        "-a",
        "-d",
        "-E",
        "--max-args",
        "--replace",
        "--max-lines",
        "--max-procs",
        "--max-chars",
        "--arg-file",
        "--delimiter",
        "--eof",
    },
    "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "unbuffer": set(),
    "caffeinate": {"-t", "-w"},
    "setsid": set(),
    "chrt": {"-p"},
}
WRAPPERS = set(WRAPPER_OPTION_ARGS)
# Wrappers that take one operand of their own before the command: a time, a lock file, a mask.
WRAPPER_OPERAND = {"timeout", "gtimeout", "flock", "taskset", "chrt"}
SHELL_OPTION_ARGS = {"-o", "+o", "--rcfile", "--init-file", "-O", "+O"}
MAX_SHELL_DEPTH = 3
SUBSTITUTION_RE = re.compile(r"\$\(|`|<\(|__SUBST__")
SUBST_PLACEHOLDER = "__SUBST__"
# Substitutions whose value the parser knows: the current branch and the top of the work tree.
BRANCH_SUBST = "__SUBST__BRANCH__"
TOP_SUBST = "__SUBST__TOP__"
KNOWN_SUBSTITUTIONS = (
    (re.compile(r"git (?:branch --show-current|rev-parse --abbrev-ref HEAD)"), BRANCH_SUBST),
    (re.compile(r"git symbolic-ref (?:-q )?--short (?:-q )?HEAD"), BRANCH_SUBST),
    (re.compile(r"git rev-parse --show-toplevel"), TOP_SUBST),
    (re.compile(r"git rev-parse --git(?:-common)?-dir"), ".git"),
    (re.compile(r"git rev-parse --git-path ([\w./-]+)"), r".git/\1"),
)
REDIRECT_TOKENS = {"<", ">", ">>", "<<", "<<<", ">&", "<&", "<>", "&>", "&>>", ">|"}
ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\[[^\]]*\])?\+?=")
# A here-string (``<<<``) is not a heredoc: it reads no lines after the command.
HEREDOC_RE = re.compile(r"(?<!<)<<(?!<)-?\s*(?P<q>['\"]?)(?P<tag>[A-Za-z_][A-Za-z0-9_]*)(?P=q)")

GIT_GLOBAL_WITH_ARG = {
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--exec-path",
    "--super-prefix",
    "--config-env",
    "--attr-source",
    "--shallow-file",
}
GIT_GLOBAL_FLAGS = {
    "--no-pager",
    "-p",
    "--paginate",
    "--no-optional-locks",
    "--literal-pathspecs",
    "--glob-pathspecs",
    "--noglob-pathspecs",
    "--icase-pathspecs",
    "--no-replace-objects",
    "--bare",
    "--html-path",
    "--man-path",
    "--info-path",
}

HOOK_OVERRIDE_RE = re.compile(
    r"^(core\.hookspath|include\.path|includeif\.|core\.fsmonitor|alias\.|hook\.)", re.IGNORECASE
)
# Push configuration that forces or mirrors every later push that names no refspec.
PUSH_CONFIG_RE = re.compile(r"^remote\..+\.(push|mirror)$", re.IGNORECASE)
# Programs whose arguments are files they read, copy or send.
SECRET_READERS = {
    "cat",
    "less",
    "more",
    "head",
    "tail",
    "bat",
    "strings",
    "xxd",
    "hexdump",
    "base64",
    "cp",
    "scp",
    "rsync",
    "curl",
    "wget",
    "open",
    "pbcopy",
    "xclip",
    "source",
    ".",
}
# A file that holds credentials by name. Matched on the tail of a path, also after @ (curl -d @.env).
SECRET_FILE_RE = re.compile(
    r"(^|[/@])(\.env(\.[\w.-]+)?~?|[\w.-]*(prod|production|staging|secrets?|local)\.env"
    r"|\.netrc|\.npmrc|\.pypirc|\.git-credentials|\.pgpass|\.my\.cnf|\.vault-token|\.databrickscfg"
    r"|id_(rsa|dsa|ecdsa|ed25519)[\w-]*(\.pub)?|\.?credentials(\.(json|toml|db|tfrc\.json))?"
    r"|application_default_credentials\.json|oauth_creds\.json|client_secret[\w.-]*\.json"
    r"|(\.codex|opencode)/auth\.json|\.docker/config\.json|\.kube/config"
    r"|(gh/hosts|glab-cli/config)\.yml|proc/[^/]+/environ|terraform\.tfstate(\.backup)?"
    r"|service[-_]?account[\w.-]*\.json|[\w.-]+\.(pem|key|p12|pfx|jks|keystore|kdbx))\*?$",
    re.IGNORECASE,
)
# The names a file-tool glob is matched against, since a glob names no single file.
SECRET_FILE_SAMPLES = (
    ".env",
    ".env.local",
    ".env.production",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    ".credentials.json",
    "id_rsa",
    "id_ed25519",
)
COPY_PROGRAMS = {"cp", "scp", "rsync"}
SECRET_FILE_EXAMPLE_RE = re.compile(r"\.(example|sample|template|dist|md|txt)$", re.IGNORECASE)
# Programs beyond SECRET_READERS that print, compare, archive or send a file named on their
# command line. They count for SECRET-3 only: their kind stays "other", so a search is never
# mistaken for a traced git call.
SECRET_PRINTERS = {
    "grep",
    "egrep",
    "fgrep",
    "rg",
    "ag",
    "awk",
    "gawk",
    "sed",
    "gsed",
    "sort",
    "uniq",
    "nl",
    "od",
    "tac",
    "rev",
    "cut",
    "paste",
    "column",
    "jq",
    "yq",
    "diff",
    "cmp",
    "openssl",
    "gpg",
    "zcat",
    "tar",
    "zip",
    "gzip",
    "fold",
    "fmt",
    "pr",
    "expand",
    "iconv",
    "split",
    "shuf",
    "comm",
    "join",
    "base32",
    "perl",
    "nc",
}
# Programs whose first operand is a pattern or a script, not a file.
SCRIPT_FIRST = {
    "grep",
    "egrep",
    "fgrep",
    "rg",
    "ag",
    "awk",
    "gawk",
    "sed",
    "gsed",
    "jq",
    "yq",
    "perl",
}
# An option that already carries the pattern, so every operand is a file.
SCRIPT_OPTION_RE = re.compile(r"-[A-Za-z]*[ef]\S+$|--(?:regexp|expression|file)=")
# Programs that copy their stdin to the terminal, so a here-string into one prints it.
STDIN_PRINTERS = {"cat", "tee", "head", "tail", "less", "more", "xxd", "od", "base64", "rev", "nl"}
# Files whose change alters what the guard does (GUARD-2), matched on the path's tail. The git
# configuration files are here because a hooksPath set in one switches the git hooks off, and
# the Codex files because they hold its hooks and the switch that turns hooks off.
# .git/agentic-sdlc and the plugin's own folder hold the guard's code and its record, .mcp.json
# starts programs whose tools the guard does not see, and a mod can approve what the guard denied.
GUARD_CONFIG_RE = re.compile(
    r"(^|/)(\.agentic-sdlc\.json|\.pre-commit-config\.yaml|\.mcp\.json|\.claude\.json"
    r"|\.claude/settings(\.local)?\.json|\.claude/plugins/installed_plugins\.json"
    r"|\.claude/plugins/([^/]+/)*agentic-sdlc(/.+)?|\.claude/dev-mods/.+"
    r"|\.claude/skills/[^/]+/\.claude-plugin/plugin\.json"
    r"|\.git/hooks(/.+)?|\.git/agentic-sdlc(/.+)?|hooks/hooks\.json"
    r"|\.codex/([\w.-]+\.)?config\.toml|\.codex/hooks\.json|\.codex/rules/[^/]+\.rules"
    r"|\.git/(worktrees/[^/]+/)?config(\.worktree)?|\.gitconfig|\.config/git/config"
    r"|(etc/claude-code|ClaudeCode)/managed-settings(\.json|\.d(/.+)?)"
    r"|etc/codex/(hooks\.json|config\.toml|requirements\.toml))/?$",
    re.IGNORECASE,
)
# Folders that hold files matched above. Removing or moving one takes the files with it.
GUARD_DIR_RE = re.compile(r"(^|/)(\.claude|\.claude/plugins|\.codex|\.git)/?$", re.IGNORECASE)
# Programs that change or remove every file named on their command line (GUARD-2).
FILE_CHANGERS = {
    "tee",
    "rm",
    "unlink",
    "truncate",
    "shred",
    "chmod",
    "chown",
    "chgrp",
    "mv",
    "sponge",
}
# Programs whose last operand is the file they write.
FILE_COPIERS = {"cp", "install", "ln", "rsync", "scp", "ditto"}
# Programs that edit their file operands in place when given -i.
IN_PLACE_EDITORS = {"sed", "gsed", "perl"}
# Redirections that write their target. The target of >& is a file only when it is not a
# descriptor digit or "-".
OUTPUT_REDIRECTS = {">", ">>", ">|", "&>", "&>>", ">&"}
# Interpreters that run code given on their command line, and the short flags that take it.
# Python's flag is -c; deno takes its code after the eval subcommand.
PYTHON_RE = re.compile(r"^(python|pypy)[0-9.]*$")
INLINE_CODE_FLAGS = {
    "node": "ep",
    "nodejs": "ep",
    "ruby": "e",
    "perl": "eE",
    "php": "r",
    "bun": "e",
    "osascript": "e",
}
INLINE_CODE_LONG = {"--eval", "--print"}
# Words in inline code that could be a path: the parser cannot run the code, so any word that
# names a guarded or secret file counts.
PATHLIKE_RE = re.compile(r"[\w@.~/*+-]+")
# A variable reference in an argument; ${#NAME} is the length and prints no secret.
# ${NAME:+word} gives the word, never the value.
VAR_REF_RE = re.compile(r"\$(?!\{\w+:?\+)\{?(?!#)([A-Za-z_][A-Za-z0-9_]*)")
# Code that names a guarded file changes it only when the code also writes something, so a
# read of the guard's configuration from inline code passes (GUARD-2).
CODE_WRITE_RE = re.compile(
    r"write|append|unlink|remove|rename|replace|truncate|chmod|copy|move|dump|rmdir|rmSync"
    r"|\brm\b|['\"][wax]b?\+?['\"]|>",
    re.IGNORECASE,
)
# Interpreters that run a script file named as their first operand. A shell's script is parsed
# as shell; any other script is read like inline code.
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "ash", "fish", "source", "."}
SCRIPT_RUNNERS = {"node", "nodejs", "ruby", "perl", "php", "bun", "deno", "osascript"}
SCRIPT_LIMIT = 256 * 1024
# Environment variables a database client takes its target from when the command names none
# (PROD-1).
CLIENT_TARGET_ENV = {
    "psql": ("PGHOST", "PGHOSTADDR", "PGSERVICE", "PGDATABASE"),
    "pg_restore": ("PGHOST", "PGHOSTADDR", "PGSERVICE", "PGDATABASE"),
    "mysql": ("MYSQL_HOST",),
    "mariadb": ("MYSQL_HOST",),
}
# Parts of a variable name that mark it as holding a credential (SECRET-2).
SECRET_NAME_PARTS = {
    "TOKEN",
    "SECRET",
    "SECRETS",
    "PASSWORD",
    "PASSWD",
    "PASS",
    "KEY",
    "APIKEY",
    "CREDENTIAL",
    "CREDENTIALS",
    "PAT",
    "DSN",
    "COOKIE",
    "SSHPASS",
}
SECRET_NAME_ENDINGS = ("TOKEN", "SECRET", "PASSWORD", "APIKEY", "_PWD", "CONNECTION_STRING")
# Database clients and the flags that carry an inline statement: short-flag letters, then long
# flags. A client without an entry is treated as able to write on every call (PROD-1).
QUERY_FLAGS = {
    "psql": ("c", ("--command",)),
    "mysql": ("e", ("--execute",)),
    "mariadb": ("e", ("--execute",)),
    "sqlcmd": ("Qq", ()),
    "mongosh": ("", ("--eval",)),
    "mongo": ("", ("--eval",)),
    "cqlsh": ("e", ("--execute",)),
    "clickhouse-client": ("q", ("--query",)),
    "clickhouse": ("q", ("--query",)),
}
# Flags that read statements from a file the hook does not open.
QUERY_FILE_FLAGS = {
    "psql": ("-f", "--file"),
    "sqlcmd": ("-i",),
    "cqlsh": ("-f", "--file"),
    "mongosh": ("-f", "--file"),
    "clickhouse-client": ("--queries-file",),
    "clickhouse": ("--queries-file",),
}
# Statement text that changes data, schema or grants, or runs a file (psql \i).
SQL_WRITE_RE = re.compile(
    r"\b(?:insert|update|delete|merge|upsert|drop|alter|truncate|create|grant|revoke|call|exec"
    r"|execute|vacuum|reindex|cluster|replace\s+into|load\s+data|refresh\s+materialized"
    r"|comment\s+on)\b"
    r"|\binto\b|\bdo\s+\$"
    r"|\\(?:ir?|include(?:_relative)?)\b|\\!",
    re.IGNORECASE,
)
SQL_COPY_RE = re.compile(r"\bcopy\b", re.IGNORECASE)
SQL_FROM_RE = re.compile(r"\bfrom\b", re.IGNORECASE)
# A MongoDB shell method that writes.
MONGO_WRITE_RE = re.compile(
    r"\.(?:insert|update|delete|replace|remove|drop|bulkWrite|findOneAnd|findAndModify|rename"
    r"|createIndex|createCollection)\w*\s*\("
)
REDIS_WRITE_VERBS = {
    "set",
    "setex",
    "psetex",
    "setnx",
    "mset",
    "msetnx",
    "append",
    "del",
    "unlink",
    "getdel",
    "getset",
    "expire",
    "pexpire",
    "expireat",
    "persist",
    "rename",
    "renamenx",
    "incr",
    "incrby",
    "decr",
    "decrby",
    "hset",
    "hmset",
    "hdel",
    "hincrby",
    "lpush",
    "rpush",
    "lpop",
    "rpop",
    "lrem",
    "lset",
    "ltrim",
    "sadd",
    "srem",
    "spop",
    "zadd",
    "zrem",
    "zincrby",
    "zremrangebyrank",
    "zremrangebyscore",
    "zremrangebylex",
    "zpopmin",
    "zpopmax",
    "setrange",
    "rpoplpush",
    "lmove",
    "linsert",
    "smove",
    "xgroup",
    "publish",
    "xadd",
    "xdel",
    "xtrim",
    "flushall",
    "flushdb",
    "config",
    "eval",
    "evalsha",
    "script",
    "function",
    "fcall",
    "restore",
    "migrate",
    "move",
    "copy",
    "swapdb",
    "shutdown",
    "debug",
    "bgsave",
    "save",
    "replicaof",
    "slaveof",
}
REDIS_VALUE_FLAGS = {
    "-h",
    "-p",
    "-s",
    "-a",
    "-u",
    "-n",
    "-r",
    "-i",
    "-d",
    "--user",
    "--pass",
    "--cacert",
    "--cacertdir",
    "--cert",
    "--key",
    "--sni",
}
CONFIG_READ_FLAGS = (
    "--get",
    "--unset",
    "--list",
    "-l",
)
CONFIG_READ_VERBS = {"get", "unset", "list", "edit"}
CONFIG_WITH_ARG = {"-f", "--file", "--blob", "--type", "--default", "--comment", "--value", "--url"}

GH_WRITE: dict[str, set[str]] = {
    "pr": {
        "create",
        "edit",
        "merge",
        "close",
        "reopen",
        "comment",
        "review",
        "ready",
        "lock",
        "unlock",
        "update-branch",
        "revert",
    },
    "issue": {
        "create",
        "edit",
        "close",
        "reopen",
        "comment",
        "delete",
        "transfer",
        "pin",
        "unpin",
        "lock",
        "unlock",
        "develop",
    },
    "release": {"create", "edit", "delete", "delete-asset", "upload"},
    "repo": {
        "create",
        "delete",
        "edit",
        "rename",
        "archive",
        "unarchive",
        "sync",
        "fork",
        "set-default",
    },
    "label": {"create", "edit", "delete", "clone"},
    "workflow": {"run", "enable", "disable"},
    "run": {"rerun", "cancel", "delete"},
    "gist": {"create", "edit", "delete", "rename"},
    "secret": {"set", "delete"},
    "variable": {"set", "delete"},
    "project": {
        "create",
        "edit",
        "delete",
        "close",
        "copy",
        "item-add",
        "item-create",
        "item-edit",
        "item-delete",
        "item-archive",
        "link",
        "unlink",
        "field-create",
        "field-delete",
        "mark-template",
    },
    "codespace": {"create", "delete", "edit", "rebuild", "stop"},
    "ssh-key": {"add", "delete"},
    "gpg-key": {"add", "delete"},
    "cache": {"delete"},
    "discussion": {"create", "comment", "edit"},
    "skill": {"publish"},
    "agent-task": {"create"},
    # A noun under a noun; the empty ones only read.
    "issue artifact": {"create", "edit", "delete"},
    "repo deploy-key": {"add", "delete"},
    "repo autolink": {"create", "delete"},
    "repo gitignore": set(),
    "repo license": set(),
    "codespace ports": {"visibility"},
    "event subscription": {"create", "delete"},
}
# Verbs verified read-only against `gh <noun> --help` (gh 2.108.0), and nouns whose every
# verb is read-only. scripts/check_verb_tables.py watches the CLIs for verbs neither table
# knows.
GH_READ = {
    "view",
    "list",
    "status",
    "browse",
    "search",
    "diff",
    "checks",
    "watch",
    "help",
    "get",
    "download",
    "clone",
    "logs",
    "field-list",
    "item-list",
    "checkout",
    "read-file",
    "read-dir",
    "verify-asset",
    "preview",
}
GH_READ_NOUNS = {"browse", "search", "status", "org", "ruleset", "licenses", "completion"}
# Other nouns the CLI has. A noun in no table is an extension, an alias or a new command, which
# can run anything, so it asks to be reviewed even with no verb.
GH_NOUNS = {"alias", "attestation", "auth", "config", "event", "extension", "help", "version"}
GH_NOUN_ALIASES = {
    "agent": "agent-task",
    "agents": "agent-task",
    "agent-tasks": "agent-task",
    "at": "attestation",
    "cs": "codespace",
    "ext": "extension",
    "extensions": "extension",
    "rs": "ruleset",
    "skills": "skill",
}
# By verb, or by "noun verb" where the alias holds for one noun only.
GH_VERB_ALIASES = {
    "new": "create",
    "ls": "list",
    "pr co": "checkout",
    "secret remove": "delete",
    "variable remove": "delete",
    "skill show": "preview",
}
GLAB_WRITE: dict[str, set[str]] = {
    "mr": {
        "create",
        "update",
        "merge",
        "approve",
        "revoke",
        "close",
        "reopen",
        "note",
        "comment",
        "rebase",
        "todo",
        "subscribe",
        "unsubscribe",
        "delete",
        "for",
    },
    "issue": {
        "create",
        "update",
        "close",
        "reopen",
        "note",
        "comment",
        "delete",
        "subscribe",
        "unsubscribe",
        "link",
        "unlink",
    },
    "release": {"create", "upload", "delete", "delete-asset"},
    "repo": {
        "create",
        "delete",
        "archive",
        "unarchive",
        "fork",
        "transfer",
        "mirror",
        "update",
        "publish",
    },
    "label": {"create", "delete", "edit"},
    "ci": {"run", "retry", "cancel", "delete", "trigger", "run-trig"},
    "variable": {"set", "update", "delete", "create", "import"},
    "snippet": {"create", "delete"},
    "schedule": {"create", "run", "delete", "update"},
    "ssh-key": {"add", "delete"},
    "deploy-key": {"add", "delete"},
    "gpg-key": {"add", "delete"},
    "deploy-token": {"create", "delete"},
    "incident": {"close", "note", "reopen", "subscribe", "unsubscribe"},
    "milestone": {"create", "delete", "edit"},
    "packages": {"delete", "upload"},
    "runner": {"assign", "create", "delete", "unassign", "update"},
    "runner-controller": {"create", "delete", "update"},
    "securefile": {"create", "remove", "update"},
    "service-account": {"create", "delete", "update"},
    "stack": {"create", "delete", "sync"},
    "todo": {"done"},
    "token": {"create", "revoke", "rotate"},
    "work-items": {"create", "delete", "update"},
    "ci cancel": {"job", "pipeline"},
    "ci config": set(),
    "cluster agent": {"bootstrap"},
    "cluster agent token": {"revoke"},
    "container-registry repository": {"delete"},
    "container-registry tag": {"delete"},
    "issue board": {"create"},
    "issue note": {"update"},
    "mr note": {"create", "delete", "reopen", "resolve", "update"},
    "mr note draft": {"create", "delete", "publish", "update"},
    "opentofu state": {"delete", "lock", "unlock"},
    "repo members": {"add", "remove"},
    "repo publish": {"catalog"},
    "runner-controller scope": {"create", "delete"},
    "runner-controller token": {"create", "revoke", "rotate"},
    "security config": {"disable", "enable"},
    "service-account token": {"create", "revoke", "rotate"},
}
# Same grounding as the gh side (glab 1.141.0).
GLAB_READ = {
    "view",
    "list",
    "status",
    "search",
    "diff",
    "watch",
    "help",
    "get",
    "download",
    "trace",
    "approvers",
    "contributors",
    "issues",
    "lint",
    "export",
    "jobs",
    "checkout",
    "clone",
    "compile",
    "managers",
    "verify",
}
GLAB_READ_NOUNS = {"search", "iteration", "user", "timelog"}
GLAB_NOUNS = {
    "alias",
    "analytics",
    "artifact-central",
    "attestation",
    "auth",
    "changelog",
    "check-update",
    "cluster",
    "completion",
    "config",
    "container-registry",
    "dependency-firewall",
    "help",
    "job",
    "opentofu",
    "security",
    "skills",
    "version",
    "whatsnew",
}
GLAB_NOUN_ALIASES = {
    "cr": "container-registry",
    "df": "dependency-firewall",
    "merge-request": "mr",
    "pipe": "ci",
    "pipeline": "ci",
    "project": "repo",
    "sched": "schedule",
    "stacks": "stack",
    "terraform": "opentofu",
    "tf": "opentofu",
    "var": "variable",
}
GLAB_VERB_ALIASES = {
    "new": "create",
    "ls": "list",
    "del": "delete",
    "show": "view",
    "open": "reopen",
    "comment": "note",
    "dl": "download",
    "ul": "upload",
    "ci create": "run",
    "mr accept": "merge",
    "mr unapprove": "revoke",
    "securefile delete": "remove",
    "securefile overwrite": "update",
    "securefile rm": "remove",
    "securefile upload": "create",
    "token rm": "revoke",
    "variable new": "set",
    "variable remove": "delete",
}
GH_TEXT_OPTIONS = {"--body", "-b", "--title", "-t", "--notes", "-n", "--comment", "-c", "--subject"}
GH_TEXT_FILE_OPTIONS = {"--body-file", "-F", "--notes-file", "--input"}
GLAB_TEXT_OPTIONS = {
    "--description",
    "-d",
    "--title",
    "-t",
    "--message",
    "-m",
    "--note",
    "--notes",
    "-n",
}
GLAB_TEXT_FILE_OPTIONS = {"--description-file", "--notes-file", "--input"}
API_FIELD_OPTIONS = {"-f", "--raw-field", "-F", "--field", "--form"}
API_VALUE_OPTIONS = API_FIELD_OPTIONS | {
    "-X",
    "--method",
    "--input",
    "-H",
    "--header",
    "-q",
    "--jq",
    "-t",
    "--template",
    "-p",
    "--preview",
    "--cache",
    "--hostname",
    "--output",
    "--placeholder",
}


@dataclass
class Facts:
    tokens: list[str]
    kind: str = "other"
    add_all: bool = False
    commit_all: bool = False
    amend: bool = False
    dry_run: bool = False
    texts: list[str] = field(default_factory=list)
    text_files: list[str] = field(default_factory=list)
    text_from_stdin: bool = False
    force: bool = False
    force_tags: bool = False
    mirror: bool = False
    deletes: list[str] = field(default_factory=list)
    targets: list[str] = field(default_factory=list)
    tags_pushed: bool = False
    post: bool = False
    post_reason: str = ""
    unrecognized_verb: bool = False
    workdir: Path | None = None
    text_by_substitution: bool = False
    text_file_missing: bool = False
    no_verify: bool = False
    hooks_path_override: bool = False
    # A force push or a delete whose target the parser cannot read (PUSH-1).
    unread_target: bool = False
    # Where a push goes, as the command names it, and the URLs a command pushes to or points a
    # remote at (PUSH-3).
    destination: str = ""
    remote_urls: list[str] = field(default_factory=list)
    # Why the command starts an agent without the guard (GUARD-1) or switches it off (GUARD-2).
    bypasses_guard: str = ""
    disables_guard: str = ""
    reads_secret_file: list[str] = field(default_factory=list)
    writes_guard_config: list[str] = field(default_factory=list)
    prints_secret: str = ""
    printed_variables: list[str] = field(default_factory=list)
    script: str = ""
    starts_run: bool = False
    # A pull or merge request this gh or glab call opens, reviews or merges (REVIEW-13): the act,
    # the request it names (a number, a URL or a branch; empty for the current branch) and the
    # head branch a create names.
    pr_act: str = ""
    pr_target: str = ""
    pr_head: str = ""

    @property
    def program(self) -> str:
        """The program this simple command runs once wrappers and redirections are stripped,
        or an empty string when nothing is left."""
        rest = _strip_wrappers(_strip_redirections(self.tokens))
        return _basename(rest[0]) if rest else ""

    @property
    def sets_variables(self) -> set[str]:
        """The variables this simple command sets for what it runs."""
        return assigned_names(self.tokens)

    @property
    def is_commit(self) -> bool:
        return self.kind == "git-commit"

    @property
    def is_push(self) -> bool:
        return self.kind == "git-push"

    @property
    def carries_text(self) -> bool:
        return self.kind in ("git-commit", "git-tag") or self.post


@dataclass
class Parsed:
    raw: str
    commands: list[Facts]
    heredocs: list[str]

    @property
    def gated(self) -> bool:
        return any(c.is_commit or c.is_push or c.post for c in self.commands)

    @property
    def traced(self) -> bool:
        """True when at least one simple command was recognised as git, gh or glab. A file read
        is not a trace: "cat README.md; python3 -c ..." must not hide the interpreter call."""
        return any(c.kind not in ("other", "read") for c in self.commands)


SHELL_SPECIAL_RE = re.compile(r"[\\'\"()<#\n$`]")
WORD_START = " \t\n;&|()"


def _scan_heredocs(raw: str) -> tuple[str, list[tuple[str, bool, str]]]:
    """The command text with heredoc bodies and comments removed, and each heredoc as (tag,
    quoted, body). One pass that follows the shell's quoting: a ``<<`` or a ``#`` inside quotes is
    text, and one inside a ``$( )`` inside double quotes is not. ``$'...'`` is decoded and
    ``${IFS}`` becomes a space, since both exist to spell a word another way."""
    out: list[str] = []
    heredocs: list[tuple[str, bool, str]] = []
    pending: list[tuple[str, bool, bool]] = []
    stack: list[str] = []  # '"' for double quotes, "(" for a parenthesis, "a" for arithmetic
    index, length = 0, len(raw)
    while index < length:
        found = SHELL_SPECIAL_RE.search(raw, index)
        if found is None:
            out.append(raw[index:])
            break
        at = found.start()
        out.append(raw[index:at])
        ch = raw[at]
        index = at + 1
        quoted = bool(stack) and stack[-1] == '"'
        if ch == "\\":
            out.append(raw[at : at + 2])
            index = at + 2
        elif ch == '"':
            if quoted:
                stack.pop()
            else:
                stack.append('"')
            out.append(ch)
        elif ch == "'" and not quoted:
            end = raw.find("'", index)
            end = length if end == -1 else end + 1
            out.append(raw[at:end])
            index = end
        elif ch == "$" and not quoted and raw.startswith("'", index):
            end = index + 1
            while end < length and raw[end] != "'":
                end += 2 if raw[end] == "\\" else 1
            out.append(shlex.quote(_ansi_c(raw[index + 1 : end])))
            index = end + 1
        elif ch == "$" and not quoted and raw.startswith(("{IFS}", "IFS"), index):
            out.append(" ")
            index += 5 if raw[index] == "{" else 3
        elif ch == "(" and (not quoted or raw[at - 1 : at] == "$"):
            arithmetic = raw.startswith("(", index) or (bool(stack) and stack[-1] == "a")
            stack.append("a" if arithmetic else "(")
            out.append(ch)
        elif ch == ")" and not quoted:
            if stack:
                stack.pop()
            out.append(ch)
        elif ch == "#" and not quoted and (at == 0 or raw[at - 1] in WORD_START):
            end = raw.find("\n", at)
            index = length if end == -1 else end
        elif ch == "<" and not quoted and not (stack and stack[-1] == "a"):
            tag = HEREDOC_RE.match(raw, at)
            if tag:
                pending.append((tag.group("tag"), bool(tag.group("q")), "<<-" in tag.group(0)))
                out.append(tag.group(0))
                index = tag.end()
            elif raw.startswith("<<<", at):
                out.append("<<<")
                index = at + 3
            else:
                out.append(ch)
        elif ch == "\n" and pending:
            out.append(ch)
            for name, literal, strip_tabs in pending:
                body: list[str] = []
                while index < length:
                    end = raw.find("\n", index)
                    end = length if end == -1 else end
                    line = raw[index:end]
                    index = end + 1
                    if (line.lstrip("\t") if strip_tabs else line) == name:
                        break
                    body.append(line)
                heredocs.append((name, literal, "\n".join(body)))
            pending = []
        else:
            out.append(ch)
    heredocs.extend((name, literal, "") for name, literal, _ in pending)
    return "".join(out), heredocs


ANSI_C_RE = re.compile(r"\\(x[0-9A-Fa-f]{1,2}|u[0-9A-Fa-f]{1,4}|[0-7]{1,3}|.)", re.DOTALL)
ANSI_C_LETTERS = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "f": "\f", "v": "\v"}


def _ansi_c(body: str) -> str:
    """The text of a ``$'...'`` string."""

    def decode(match: re.Match) -> str:
        code = match.group(1)
        if code[0] in "xu" and len(code) > 1:
            return chr(int(code[1:], 16))
        if code[0] in "01234567":
            return chr(int(code, 8))
        return ANSI_C_LETTERS.get(code, code)

    return ANSI_C_RE.sub(decode, body)


def split_heredocs(raw: str) -> tuple[str, list[str]]:
    """Return the command text with heredoc bodies and comments removed, and the bodies."""
    text, heredocs = _scan_heredocs(raw)
    return text, [body for _, _, body in heredocs]


def _mark_newlines(text: str) -> str:
    """Turn every newline outside quotes into a ``;`` separator and join backslash
    continuations, so a multi-line message inside quotes stays one token."""
    out: list[str] = []
    quote: str | None = None
    index = 0
    length = len(text)
    while index < length:
        ch = text[index]
        if quote == "'":
            out.append(ch)
            if ch == "'":
                quote = None
            index += 1
            continue
        if ch == "\\" and index + 1 < length:
            nxt = text[index + 1]
            if nxt == "\n" and quote is None:
                index += 2
                continue
            if nxt in "();" and quote is None:
                # An escaped parenthesis or semicolon is find's word, not the shell's.
                out.append(f"'\\{nxt}'")
                index += 2
                continue
            out.append(ch)
            out.append(nxt)
            index += 2
            continue
        if quote == '"':
            out.append(ch)
            if ch == '"':
                quote = None
            index += 1
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == "\n":
            out.append(" ; ")
            index += 1
            continue
        out.append(ch)
        index += 1
    return "".join(out)


def mask_substitutions(text: str, bodies: list[str] | None = None) -> str:
    """Replace command and process substitutions outside single quotes with a placeholder,
    so ``$( … )``, ``<( … )`` and backticks neither split the command nor pass as text. With
    ``bodies``, each substitution's text is kept there and its placeholder carries the index."""

    def mark(body: str) -> str:
        if bodies is None:
            return _placeholder(body)
        bodies.append(body)
        return f"{SUBST_PLACEHOLDER}{len(bodies) - 1}_"

    out: list[str] = []
    index = 0
    length = len(text)
    in_double = False
    unclosed = False  # one unclosed "$(" means none after it is searched for: a linear scan
    while index < length:
        ch = text[index]
        if ch == "\\" and index + 1 < length:
            out.append(ch)
            out.append(text[index + 1])
            index += 2
            continue
        if ch == "'" and not in_double:
            end = text.find("'", index + 1)
            end = length if end == -1 else end + 1
            out.append(text[index:end])
            index = end
            continue
        if ch == '"':
            in_double = not in_double
            out.append(ch)
            index += 1
            continue
        if ch == "`":
            end = text.find("`", index + 1)
            if end == -1:
                out.append(ch)
                index += 1
                continue
            out.append(mark(text[index + 1 : end]))
            index = end + 1
            continue
        if not unclosed and text.startswith(("$(", "<(", ">("), index):
            depth = 0
            scan = index + 1
            while scan < length:
                if text[scan] == "(":
                    depth += 1
                elif text[scan] == ")":
                    depth -= 1
                    if depth == 0:
                        break
                scan += 1
            if scan >= length:
                unclosed = True
                out.append(ch)
                index += 1
                continue
            out.append(mark(text[index + 2 : scan]) if ch == "$" else SUBST_PLACEHOLDER)
            index = scan + 1
            continue
        out.append(ch)
        index += 1
    return "".join(out)


def _placeholder(body: str) -> str:
    """What stands for a substitution: its value when the parser knows it, else a mark."""
    words = " ".join(body.split())
    if len(words) <= 200:
        for pattern, value in KNOWN_SUBSTITUTIONS:
            match = pattern.fullmatch(words)
            if match:
                return match.expand(value)
    return SUBST_PLACEHOLDER


def _strip_redirections(tokens: list[str]) -> list[str]:
    """Drop redirection operators, their file operands and a file-descriptor digit before them.
    Every redirection operator, the descriptor forms ``>&`` and ``<&`` included, consumes the
    next token as its target."""
    out: list[str] = []
    skip_next = False
    for token in tokens:
        if skip_next:
            skip_next = False
            continue
        if token in REDIRECT_TOKENS:
            if out and out[-1].isdigit() and len(out[-1]) == 1:
                out.pop()
            skip_next = True
            continue
        out.append(token)
    return out


# shlex builds each token a character at a time, which is quadratic in the token's length: one
# 1 MB word took 20 s, near the hook's timeout. Spans shlex gives no structure (a single-quoted
# string, a double-quoted one with no backslash, a run of plain word characters) are swapped
# for a placeholder before it runs and put back in the tokens after, so the tokens are unchanged.
LONG_SPAN = 4096
PLAIN_STOP = frozenset(" \t\r\n'\"\\();<>|&")
PLACEHOLDER_RE = re.compile("\ue000([0-9]+)\ue001")


def tokenize(line: str) -> list[str]:
    shielded, spans = _shield_long_spans(line)
    lexer = shlex.shlex(shielded, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return line.split()
    if not spans:
        return tokens
    return [PLACEHOLDER_RE.sub(lambda m: spans[int(m.group(1))], tok) for tok in tokens]


def _shield_long_spans(line: str) -> tuple[str, list[str]]:
    """``line`` with each literal span of LONG_SPAN characters or more replaced by a numbered
    placeholder, and the spans. A linear scan that follows shlex's quoting rules."""
    if len(line) < LONG_SPAN or "\ue000" in line or "\ue001" in line:
        return line, []
    spans: list[str] = []
    out: list[str] = []

    def keep(text: str, quote: str = "") -> None:
        if len(text) >= LONG_SPAN:
            out.append(f"{quote}\ue000{len(spans)}\ue001{quote}")
            spans.append(text)
        else:
            out.append(f"{quote}{text}{quote}")

    i, n = 0, len(line)
    while i < n:
        c = line[i]
        if c == "'":
            end = line.find("'", i + 1)
            if end < 0:
                break
            keep(line[i + 1 : end], "'")
            i = end + 1
        elif c == '"':
            end, escaped = i + 1, False
            while end < n and line[end] != '"':
                escaped = escaped or line[end] == "\\"
                end += 2 if line[end] == "\\" else 1
            if end >= n:
                break
            if escaped:
                out.append(line[i : end + 1])
            else:
                keep(line[i + 1 : end], '"')
            i = end + 1
        elif c == "\\":
            out.append(line[i : i + 2])
            i += 2
        elif c in PLAIN_STOP:
            out.append(c)
            i += 1
        else:
            end = i
            while end < n and line[end] not in PLAIN_STOP:
                end += 1
            keep(line[i:end])
            i = end
    out.append(line[i:])
    return "".join(out), spans


def simple_commands(text: str) -> list[list[str]]:
    """Token lists for each simple command in ``text`` (heredoc bodies already removed)."""
    return [tokens for tokens in _split_commands(text) if tokens not in SUBSHELL_MARKS]


# A parenthesis kept between the simple commands, so a cd inside a subshell ends with it.
SUBSHELL_MARKS = (["("], [")"])


class Simple(list):
    """The tokens of one simple command, and its neighbours in a pipe."""

    reader: Simple | None = None  # the command that reads this one's output
    fed: bool = False  # a pipe gives this one its input


def _split_commands(text: str) -> list[list[str]]:
    out: list[list[str]] = []
    current: list[str] = []
    piped: list[Simple] = []  # the command whose output the next one reads

    def flush() -> None:
        while current and current[0] in RESERVED_WORDS:
            current.pop(0)
        if current:
            command = Simple(current)
            for writer in piped:
                writer.reader, command.fed = command, True
            piped.clear()
            out.append(command)
        current.clear()

    for token in tokenize(_mark_newlines(text)):
        parts = PUNCTUATION_RE.findall(token) if PUNCTUATION_RUN_RE.match(token) else [token]
        for part in parts:
            if part in OPERATORS:
                flush()
                if part in ("|", "|&") and out and isinstance(out[-1], Simple):
                    piped[:] = [out[-1]]
                else:
                    piped.clear()
                if part in ("(", ")"):
                    out.append([part])
            else:
                current.append(part)
    flush()
    return out


@dataclass
class Wrapping:
    """What the wrappers in front of a command did to it."""

    assigned: set[str] = field(default_factory=set)
    programs: list[str] = field(default_factory=list)
    chdir: str = ""


def _strip_wrappers(tokens: list[str], wrapping: Wrapping | None = None) -> list[str]:
    """Drop variable assignments and wrapper programs (with their options) from the front.
    What was dropped is noted in ``wrapping`` when it is given."""
    seen = wrapping or Wrapping()
    rest = list(tokens)
    hops = 0
    while rest and hops < 8:
        head = rest[0]
        if ENV_ASSIGN_RE.match(head):
            seen.assigned.add(re.split(r"[\[+=]", head, maxsplit=1)[0])
            rest.pop(0)
            continue
        name = _basename(head)
        if name == "command" and len(rest) > 1 and rest[1] in ("-v", "-V"):
            break
        if name not in WRAPPERS:
            break
        rest.pop(0)
        hops += 1
        seen.programs.append(name)
        with_arg = WRAPPER_OPTION_ARGS[name]
        while rest:
            token = rest[0]
            if token == "--":
                rest.pop(0)
                break
            if token.startswith("-") and len(token) > 1:
                rest.pop(0)
                if name == "env" and token.startswith(("-S", "--split-string")):
                    inline = token[2:] if token.startswith("-S") else token.partition("=")[2]
                    value = inline or (rest.pop(0) if rest else "")
                    rest = tokenize(value) + rest
                    continue
                if name == "env" and token.startswith("--chdir="):
                    seen.chdir = token.partition("=")[2]
                if token in with_arg and rest:
                    value = rest.pop(0)
                    if name == "env" and token in ("-C", "--chdir"):
                        seen.chdir = value
                continue
            break
        if name in WRAPPER_OPERAND and rest:
            rest.pop(0)
        if name == "flock" and len(rest) > 1 and rest[0] in ("-c", "--command"):
            rest = ["sh", "-c", rest[1]]
        elif name == "watch" and len(rest) == 1:
            rest = ["sh", "-c", rest[0]]
    return rest


# Builtins that put a variable in the environment of the shell and of what it runs next.
EXPORTERS = {"export", "declare", "typeset", "readonly", "local"}
NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def assigned_names(tokens: list[str]) -> set[str]:
    """The variables a simple command sets for what it runs: leading NAME=value words, the
    NAME=value arguments of env and the other wrappers, and the names given to export,
    declare, typeset, readonly or local. A word that only names a variable is not one."""
    wrapping = Wrapping()
    rest = _strip_wrappers(_strip_redirections(tokens), wrapping)
    assigned = wrapping.assigned
    if rest and _basename(rest[0]) in EXPORTERS:
        for word in rest[1:]:
            if word.startswith("-"):
                continue
            name = word.split("=", 1)[0]
            if NAME_RE.match(name):
                assigned.add(name)
    return assigned


def shell_inner(tokens: list[str]) -> str | None:
    """The command string a shell wrapper or ``eval`` would run, or None."""
    rest = _strip_wrappers(tokens)
    if not rest:
        return None
    name = _basename(rest[0])
    if name == "eval":
        return " ".join(rest[1:]) or None
    if name == "script":
        return next(iter(flag_values(rest[1:], "c", ("--command",))), None)
    if name not in SHELLS or name in ("source", "."):
        return None
    index = 1
    inline = False
    while index < len(rest):
        token = rest[index]
        index += 1
        if token in SHELL_OPTION_ARGS:
            index += 1
        elif token == "--":
            break
        elif token.startswith(("-", "+")) and len(token) > 1:
            inline = inline or (not token.startswith("--") and "c" in token[1:])
        else:
            index -= 1
            break
    if not inline or index >= len(rest):
        return None
    return _positional(rest[index], rest[index + 1 :])


def _positional(code: str, args: list[str]) -> str:
    """``sh -c CODE name a b`` with ``$@`` and ``$1`` put in, which is what the shell runs."""
    if not args:
        return code
    every = " ".join(shlex.quote(a) for a in args[1:])
    code = re.sub(r'"\$[@*]"|\$[@*]', lambda _: every, code)
    return re.sub(
        r'"\$(\d)"|\$(\d)',
        lambda m: (
            shlex.quote(args[int(m.group(1) or m.group(2))])
            if int(m.group(1) or m.group(2)) < len(args)
            else ""
        ),
        code,
    )


def carried_commands(tokens: list[str]) -> list[list[str]]:
    """The commands a program runs from its own operands: find -exec, git rebase --exec, git
    bisect run, git submodule foreach, git difftool -x."""
    rest = _strip_wrappers(_strip_redirections(tokens))
    if not rest:
        return []
    program, args = _basename(rest[0]), rest[1:]
    out: list[list[str]] = []
    if program == "find":
        args = _find_words(args)
        found = find_operands(args)
        if len(found) > 50:  # only the names a rule could match are worth repeating
            found = [f for f in found if is_secret_file(f) or is_guard_config(f)]
        for index, token in enumerate(args):
            if token not in FIND_RUNS:
                continue
            inner: list[str] = []
            for word in itertools.takewhile(lambda w: w not in (";", "+"), args[index + 1 :]):
                if word == "{}":
                    inner.extend(found or [word])
                else:
                    inner.append(word)
            if inner:
                out.append(inner)
        return out
    if program != "git":
        return []
    sub, words = _git_subcommand(args)
    if sub == "rebase":
        lines = flag_values(words, "x", ("--exec",), attached=True)
    elif sub == "difftool":
        lines = flag_values(words, "x", ("--extcmd",), attached=True)
    elif sub == "bisect" and words[:1] == ["run"]:
        return [words[1:]] if words[1:] else []
    elif sub == "submodule" and "foreach" in words:
        inner = words[words.index("foreach") + 1 :]
        while inner and inner[0].startswith("-"):
            inner.pop(0)
        if len(inner) > 1:
            return [inner]
        lines = inner
    else:
        return []
    for line in lines:
        out.extend(simple_commands(mask_substitutions(split_heredocs(line)[0])))
    return out


FIND_NAMES = {"-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename"}
FIND_RUNS = {"-exec", "-execdir", "-ok", "-okdir"}


def find_operands(args: list[str]) -> list[str]:
    """The paths a find names: each start folder joined to each -name or -path pattern it takes
    in, or the start folders alone when it has none. A pattern that is negated, or that only
    prunes, is one the find leaves out."""
    args = _find_words(args)
    starts = list(itertools.takewhile(lambda a: not a.startswith(("-", "(", "!")), args)) or ["."]
    starts = _unique(starts)
    names = _unique(_find_names(iter(args))[0])
    if not names:
        return starts
    if len(starts) * len(names) > FIND_LIMIT:
        starts = _unique([s for s in starts if GUARD_DIR_RE.search(os.path.normpath(s))])[:8] or [
            "."
        ]
    return [f"{start.rstrip('/') or '/'}/{name}" for start in starts for name in names]


def _find_words(args: list[str]) -> list[str]:
    """The arguments as find reads them, with the escapes ``_mark_newlines`` kept taken off."""
    return [a[1:] if a in ("\\(", "\\)", "\\;") else a for a in args]


FIND_LIMIT = 200


def _find_names(words: Iterator[str], depth: int = 0) -> tuple[list[str], bool]:
    """The patterns one level of a find expression takes in, and whether it acts on a match."""
    names: list[str] = []  # of the finished alternatives
    here: list[str] = []  # of the alternative being read
    pruned = acts = any_acts = negated = False
    for word in words:
        if word in ("-not", "!"):
            negated = not negated
            continue
        if word in FIND_NAMES:
            value = next(words, "")
            if not negated:
                here.append(value)
        elif word == "(" and depth < 20:
            inner, inner_acts = _find_names(words, depth + 1)
            if not negated:
                here += inner
            acts = acts or inner_acts
        elif word == ")":
            break
        elif word in ("-o", "-or", ","):
            names += [] if pruned and not acts else here
            any_acts = any_acts or acts
            here, pruned, acts = [], False, False
        elif word == "-prune":
            pruned = True
        elif word == "-delete":
            acts = True
        elif word in FIND_RUNS:
            acts = True
            for skipped in words:
                if skipped in (";", "+"):
                    break
        negated = False
    names += [] if pruned and not acts else here
    return names, any_acts or acts


def _expand(token_lists: list[list[str]], depth: int = 0) -> list[list[str]]:
    out: list[list[str]] = []
    for tokens in token_lists:
        if depth >= MAX_SHELL_DEPTH or tokens in SUBSHELL_MARKS:
            out.append(tokens)
            continue
        inner = shell_inner(tokens)
        if inner is not None:
            body = _expand(_split_commands(mask_substitutions(split_heredocs(inner)[0])), depth + 1)
            out.extend(body if _runs_eval(tokens) else [["("], *body, [")"]])
            continue
        out.append(tokens)
        carried = carried_commands(tokens)
        if carried:
            out.extend([["("], *_expand(carried, depth + 1), [")"]])
    return out


def _runs_eval(tokens: list[str]) -> bool:
    rest = _strip_wrappers(tokens)
    return bool(rest) and rest[0] == "eval"


def _basename(token: str) -> str:
    return token.rsplit("/", 1)[-1]


def _short_flags(token: str) -> str:
    """Letters of a combined short-flag token such as ``-am``; empty for anything else."""
    if token.startswith("-") and not token.startswith("--") and len(token) > 1:
        return token[1:]
    return ""


def parse(raw: str, cwd: Path | None = None, extra_posting: Iterable[str] = ()) -> Parsed:
    text, heredocs = _scan_heredocs(raw)
    walk = _Walk(cwd, extra_posting, list(heredocs))
    walk.run(_expand(_split_commands(mask_substitutions(text))))
    return Parsed(raw=raw, commands=walk.commands, heredocs=[body for _, _, body in heredocs])


VARIABLE_VALUES = 50
FILLED_TOKENS = 2000
PATH_LIMIT = 1024  # a longer directory counts as unknown


class _Walk:
    """Follows the simple commands in order, with the directory and the plain variables each one
    starts from."""

    def __init__(
        self, cwd: Path | None, extra: Iterable[str], heredocs: list[tuple[str, bool, str]]
    ) -> None:
        self.current = cwd
        self.previous = cwd
        self.extra = extra
        self.heredocs = heredocs
        self.variables: dict[str, list[str]] = {}
        self.commands: list[Facts] = []

    def run(self, token_lists: list[list[str]], depth: int = 0) -> None:
        outer: list[tuple[Path | None, Path | None, dict[str, list[str]]]] = []
        for tokens in token_lists:
            if tokens == ["("]:
                outer.append((self.current, self.previous, dict(self.variables)))
            elif tokens == [")"]:
                if outer:
                    self.current, self.previous, self.variables = outer.pop()
            else:
                self.step(tokens, depth)

    def step(self, tokens: list[str], depth: int) -> None:
        stdin = self.stdin(tokens)
        filled = self.fill(tokens)
        rest = _strip_wrappers(_strip_redirections(filled))
        self.remember(filled, rest)
        if rest and rest[0] in ("cd", "pushd", "popd"):
            operands = [t for t in rest[1:] if not t.startswith("-") or t == "-"]
            target = "-" if rest[0] == "popd" else (operands[0] if operands else "~")
            before = self.current
            self.current = self.previous if target == "-" else _resolve(self.current, target)
            if self.current is not None and len(str(self.current)) > PATH_LIMIT:
                self.current = None
            self.previous = before
            self.commands.append(Facts(tokens=list(tokens)))
            return
        self.commands.append(classify(tokens, self.current, self.extra, filled, stdin))
        # A shell with no script runs what it reads: ``bash <<EOF``, ``sh <<< 'git push'``.
        reads_code = bool(rest) and _basename(rest[0]) in SHELLS
        if reads_code and depth < MAX_SHELL_DEPTH and all(t.startswith("-") for t in rest[1:]):
            for _, body in stdin:
                text = mask_substitutions(split_heredocs(body)[0])
                self.run([["("], *_expand(_split_commands(text)), [")"]], depth + 1)

    def stdin(self, tokens: list[str]) -> list[tuple[bool, str]]:
        """The text a heredoc or a here-string gives the command, as (expands, text)."""
        out: list[tuple[bool, str]] = []
        for index, token in enumerate(tokens[:-1]):
            if token == "<<<":
                out.append((True, tokens[index + 1]))
            elif token == "<<":
                tag = tokens[index + 1].lstrip("-")
                for doc in self.heredocs:
                    if doc[0] == tag:
                        out.append((not doc[1], doc[2]))
                        self.heredocs.remove(doc)
                        break
        return out

    def remember(self, filled: list[str], rest: list[str]) -> None:
        """Keep the value of a plain ``name=value`` command and of a ``for`` loop's variable."""
        if not rest:
            for word in filled:
                self.assign(word)
        elif rest[0] == "for" and len(rest) > 3 and rest[2] == "in":
            self.variables[rest[1]] = rest[3 : 3 + VARIABLE_VALUES]
        elif rest[0] in EXPORTERS:
            for word in rest[1:]:
                self.assign(word)
        elif rest[0] == "read":
            for word in rest[1:]:
                self.variables.pop(word, None)

    def assign(self, word: str) -> None:
        if not ENV_ASSIGN_RE.match(word):
            return
        name, _, value = word.partition("=")
        if not name.endswith("+"):
            self.variables[name] = [value]
        elif name[:-1] in self.variables:
            old = self.variables[name[:-1]]
            self.variables[name[:-1]] = [v[:LONG_SPAN] + value for v in old]

    def fill(self, tokens: list[str]) -> list[str]:
        """``tokens`` with the variables this command line itself set put in."""
        if not self.variables or not any("$" in token for token in tokens):
            return tokens
        out: list[str] = []
        for token in tokens:
            whole = re.fullmatch(r"\$(?:\{(\w+)\}|(\w+))", token)
            name = (whole.group(1) or whole.group(2)) if whole else ""
            if len(out) > FILLED_TOKENS:
                out.append(token)
            elif name in self.variables:
                out.extend(self.variables[name])
            elif "$" in token and len(token) < LONG_SPAN:
                out.append(re.sub(r"\$(?:\{(\w+)\}|(\w+))", self._value, token))
            else:
                out.append(token)
        return out

    def _value(self, match: re.Match) -> str:
        values = self.variables.get(match.group(1) or match.group(2))
        return values[0] if values and len(values[0]) < LONG_SPAN else match.group(0)


def _resolve(base: Path | None, value: str) -> Path | None:
    value = _expand_home(value)
    if value in ("$PWD", "${PWD}", TOP_SUBST):
        return base  # the top of the work tree has the same branch, remotes and index
    if value.startswith(("$PWD/", "${PWD}/")):
        value = value.partition("/")[2]
    if value.startswith(("$", "~")) or value == "-" or SUBST_PLACEHOLDER in value:
        return None
    path = Path(value)
    if path.is_absolute():
        return path
    return (base / path) if base is not None else None


def _expand_home(value: str) -> str:
    for name in ("~", "$HOME", "${HOME}"):
        if value == name or value.startswith(name + "/"):
            return os.path.expanduser("~") + value[len(name) :]
    return value


def classify(
    tokens: list[str],
    cwd: Path | None = None,
    extra_posting: Iterable[str] = (),
    filled: list[str] | None = None,
    stdin: Iterable[tuple[bool, str]] = (),
) -> Facts:
    """What one simple command does. ``filled`` is the command with the variables it was given
    earlier on the line put in, and ``stdin`` the heredocs and here-strings it reads."""
    wrapping = Wrapping()
    filled = tokens if filled is None else filled
    rest = _strip_wrappers(_strip_redirections(filled), wrapping)
    if wrapping.chdir:
        cwd = _resolve(cwd, wrapping.chdir)
    facts = Facts(tokens=list(tokens), workdir=cwd)
    writes, reads = redirect_targets(filled)
    facts.prints_secret, facts.printed_variables = environment_print(_strip_redirections(tokens))
    program = _basename(rest[0]) if rest else ""
    args = rest[1:]
    code = inline_code(rest)
    if (PYTHON_RE.match(program) or program in SCRIPT_RUNNERS) and not code:
        code = [body for _, body in stdin]
    if code and not facts.prints_secret:
        facts.prints_secret = code_print(program, args, code)
    reader = _strip_wrappers(_strip_redirections(getattr(tokens, "reader", None) or []))
    handed_on = bool(reader) and _basename(reader[0]) not in PIPE_PRINTERS
    if program in STDIN_PRINTERS and not (writes or handed_on or facts.prints_secret):
        named = [m.group(1) for ok, t in stdin if ok for m in VAR_REF_RE.finditer(t)]
        secret = [n for n in named if secret_variable(n)]
        if secret:
            facts.prints_secret = f"{program} prints ${secret[0]}, a credential, from its input"
    if not code:
        shell, script = script_file(rest, cwd)
        if shell:
            facts.script = script  # the guard parses it as shell
        elif script:
            code = [script]
    code_words = [word for text in code for word in code_paths(text)]
    code_writes = [
        w for text in code if CODE_WRITE_RE.search(text) for w in PATHLIKE_RE.findall(text)
    ]
    if program in ("apply_patch", "applypatch"):
        writes = writes + [p for t in [*args, *(b for _, b in stdin)] for p in patch_paths(t)]
    facts.writes_guard_config = _unique(
        [t for t in writes + file_write_targets(rest) if is_guard_config(t, cwd)]
        + [d for d in removed_paths(rest) if is_guard_dir(d, cwd)]
        + [w for w in code_writes if is_guard_config(w)]
    )
    if not rest:
        facts.reads_secret_file = _unique([r for r in reads if is_secret_file(r, cwd)])
        return facts
    if program == "git":
        facts.workdir = _git_workdir(args, cwd)
        facts.hooks_path_override = _overrides_hooks(args)
        _classify_git(facts, args, facts.workdir, "xargs" in wrapping.programs)
    elif program in SECRET_READERS:
        facts.kind = "read"
        operands = [a for a in args if not a.startswith("-")]
        if program in COPY_PROGRAMS:
            operands = operands[:-1]  # the last operand is the destination, a write
        if program in ("curl", "wget"):
            operands += [a[a.index("@") :] for a in args if a.startswith("-") and "@" in a]
        facts.reads_secret_file = [a for a in operands if is_secret_file(a, cwd)]
    elif program in SECRET_PRINTERS:
        operands = [a for a in args if not a.startswith("-")]
        filters = program in ("jq", "yq")  # their -e and -f carry no attached value
        attached = not filters and any(SCRIPT_OPTION_RE.match(a) for a in args)
        # yq with one operand reads that file, unless a pipe or a redirection feeds it.
        lone = program == "yq" and len(operands) == 1 and not (reads or stdin)
        lone = lone and not getattr(tokens, "fed", False)
        if program in SCRIPT_FIRST and not attached and not lone:
            operands = operands[1:]  # a pattern or a filter: jq '.env' names a key
            operands += flag_values(args, "f", ("--file", "--from-file", "--include", "--glob"))
        facts.reads_secret_file = [a for a in operands if is_secret_file(a, cwd)]
    elif program == "dd":
        inputs = [a[3:] for a in args if a.startswith("if=")]
        facts.reads_secret_file = [a for a in inputs if is_secret_file(a, cwd)]
    elif program == "agentic-sdlc" and args[:1] == ["run"] and "--dry-run" not in args:
        facts.starts_run = True
    elif program == "gh":
        _classify_gh(facts, args)
    elif program == "glab":
        _classify_glab(facts, args)
    facts.bypasses_guard, facts.disables_guard = guard_switch(program, args, wrapping.assigned)
    hidden = [r for r in reads if is_secret_file(r, cwd)] + [
        w for w in code_words if is_secret_file(w)
    ]
    facts.reads_secret_file = _unique(facts.reads_secret_file + hidden)
    joined = " ".join(rest)
    for pattern in extra_posting:
        try:
            if re.search(pattern, joined):
                facts.post = True
                facts.post_reason = (
                    facts.post_reason or f"matches posting.extra_commands {pattern!r}"
                )
        except re.error:
            continue
    return facts


# A path a Codex patch adds, updates, deletes or moves to.
PATCH_PATH_RE = re.compile(r"^\*\*\* (?:(?:Add|Update|Delete) File|Move to): (.+?)\s*$", re.M)


def patch_paths(patch: str) -> list[str]:
    """The files a Codex patch adds, updates, deletes or moves to, in patch order."""
    return _unique(PATCH_PATH_RE.findall(patch))


def guard_switch(program: str, args: list[str], assigned: set[str]) -> tuple[str, str]:
    """Why a command starts an agent that runs without the guard (GUARD-1), and why it switches
    the guard off for later sessions (GUARD-2)."""
    words = [a for a in args if not a.startswith("-")]
    if program == "claude":
        for flag in ("--safe-mode", "--bare"):
            if flag in args:
                return f"claude {flag} starts a session without this plugin's hooks", ""
        for value in flag_values(args, "", ("--settings",)):
            if re.search(r"disableAllHooks\W+true", value):
                return "claude --settings turns every hook off", ""
        if "CLAUDE_CODE_SAFE_MODE" in assigned:
            return "CLAUDE_CODE_SAFE_MODE starts a session without this plugin's hooks", ""
        if words[:1] in (["plugin"], ["plugins"]) and words[1:2] and len(words) > 1:
            off = words[1] in ("disable", "uninstall", "remove", "rm")
            ours = any(w.startswith("agentic-sdlc") for w in words[2:])
            if off and (ours or "--all" in args or "-a" in args):
                return "", f"claude plugin {words[1]} switches the guard off"
    elif program == "codex":
        off = flag_values(args, "", ("--disable",))
        config = flag_values(args, "c", ("--config",))
        if "hooks" in off or any(re.match(r"features\.hooks\s*=\s*false", c) for c in config):
            return "codex starts a session with hooks disabled", ""
        if words[:3] == ["features", "disable", "hooks"]:
            return "", "codex features disable hooks switches the guard off"
    elif program in ("agentic-sdlc", "uv", "uvx") or PYTHON_RE.match(program):
        ours = program == "agentic-sdlc" or any(re.search(r"agentic.sdlc", w) for w in args)
        if ours and "hooks" in words and "uninstall" in words[words.index("hooks") :]:
            return "", "agentic-sdlc hooks uninstall removes the git hooks"
    return "", ""


def _unique(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


# Environment variables that set git configuration for every git call they reach, hooksPath
# included (GUARD-1).
GIT_CONFIG_ENV = {
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM",
    "GIT_CONFIG",
}


def sets_git_config(name: str) -> bool:
    """True for a variable that hands git configuration to the git calls after it."""
    return name in GIT_CONFIG_ENV or name.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))


# Python variables that decide which code the guard's git hooks load (GUARD-1).
PYTHON_LOAD_ENV = {"PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE", "PYTHONPYCACHEPREFIX"}
GLOB_LIMIT = 500
T = TypeVar("T")


def _braces(word: str, limit: int = 32) -> list[str]:
    """``word`` with its brace lists expanded: ``.e{nv,x}`` is ``.env`` and ``.ex``."""
    if len(word) > 4096 or "}" not in word:
        return [word]
    done: list[str] = []
    queue = [word]
    while queue and len(done) + len(queue) <= limit:
        item = queue.pop(0)
        groups = re.finditer(r"(?<!\$)\{([^{}]*)\}", item)
        match = next((m for m in groups if "," in m.group(1)), None)
        if match is None:
            done.append(item)
            continue
        head, tail = item[: match.start()], item[match.end() :]
        queue.extend(head + part + tail for part in match.group(1).split(","))
    return done + queue


# What one decision has read from the disk and from git, so a long command asks once. It is kept
# only inside ``one_decision``: the next command may find another state.
_READ: dict[tuple, object] | None = None


@contextlib.contextmanager
def one_decision() -> Iterator[None]:
    """Read each path, branch, tag and remote once until the outermost block ends."""
    global _READ
    outer = _READ
    _READ = {} if outer is None else outer
    try:
        yield
    finally:
        _READ = outer


def _once(read: Callable[[], T], *key: object) -> T:
    if _READ is None:
        return read()
    if key not in _READ:
        _READ[key] = read()
    return cast("T", _READ[key])


def _real(path: str | Path) -> str:
    """The path with its symlinks followed, or as it is when no file can have that name."""
    try:
        return os.path.realpath(path)
    except (OSError, ValueError):
        return str(path)


def spellings(path: str, cwd: Path | None = None) -> list[str]:
    return _once(lambda: list(_spellings(path, cwd)), "path", path, cwd)


def _spellings(path: str, cwd: Path | None) -> Iterator[str]:
    """Every name the path goes by: as written, normalized, joined to the directory the command
    runs in, with its symlinks followed, and, for a glob, the files it matches there."""
    path = path.replace("\\", "/")
    if len(path) > 4096 or "\0" in path or "\n" in path:
        return
    for word in _braces(path) if "{" in path else [path]:
        yield word
        plain = _expand_home(word.lstrip("@"))
        if "/" in plain:
            yield os.path.normpath(plain)
        full = _resolve(cwd, plain) if cwd is not None else None
        if full is None:
            continue
        try:
            joined = os.path.normpath(full)
            yield joined
            yield os.path.realpath(full)
            folders = [part for part in os.path.dirname(plain).split("/") if glob.has_magic(part)]
            if glob.has_magic(plain) and len(folders) <= 1:
                for found in itertools.islice(glob.iglob(joined), GLOB_LIMIT):
                    yield found
                    yield os.path.realpath(found)
        except (OSError, ValueError):
            continue


# Code that hands a string to a shell: every word of it may be a path.
CODE_SHELL_RE = re.compile(
    r"\b(?:system|popen|subprocess|check_output|exec\w*|spawn\w*|qx)\b|`", re.IGNORECASE
)
# A call that takes a file name, up to the quote that opens it.
CODE_OPEN_RE = re.compile(
    r"\b(?:open\w*|read\w*|load\w*|Path|File(?:\.\w+)?|file\w*|copy\w*|cat|slurp)\s*\(?\s*\w?['\"]$"
)


def code_paths(text: str) -> list[str]:
    """The words of interpreter code that name a file: a whole string literal, or any word when
    the code runs a shell. ``item.key`` is an attribute and ``import credentials`` a module, so a
    bare name of that kind counts only where a call opens it."""
    shell = CODE_SHELL_RE.search(text) is not None
    out: list[str] = []
    for match in PATHLIKE_RE.finditer(text):
        word, start, end = match.group(), match.start(), match.end()
        literal = text[max(start - 1, 0) : start] in tuple("'\"`}<") and (
            text[end : end + 1] in tuple("'\"`{>")
        )
        named = "/" in word or word.startswith((".", "~"))
        if literal and not named:
            named = not BARE_NAME_RE.search(word) or bool(
                CODE_OPEN_RE.search(text[max(start - 60, 0) : start])
            )
            named = named or shell
        elif shell and not literal and not named:
            # ``os.system("cat server.key")``: a word after a space, inside a string.
            named = text[max(start - 1, 0) : start] == " " and text[end : end + 1] in tuple("'\"` ")
        if named and (literal or shell):
            out.append(word)
    return out


BARE_NAME_RE = re.compile(r"\.key$|^credentials$", re.IGNORECASE)


def _env_glob(word: str) -> bool:
    """A glob such as ``.en*`` that would match .env, whether or not the file is there yet."""
    name = _basename(word)
    if not (name.startswith(".") and glob.has_magic(name) and len(name.rstrip("*?")) > 1):
        return False
    return any(fnmatch.fnmatchcase(sample, name) for sample in SECRET_FILE_SAMPLES[:3])


def is_guard_config(path: str, cwd: Path | None = None) -> bool:
    """True when the path names a file whose change alters what the guard does (GUARD-2)."""
    return any(GUARD_CONFIG_RE.search(name) for name in spellings(path, cwd))


def is_guard_dir(path: str, cwd: Path | None = None) -> bool:
    """True when the path is a folder of guard configuration that this session uses: in the
    directory the command runs in, in one above it, or in the home folder. A .git in a
    throwaway clone elsewhere is not one."""
    for word in _braces(path):
        plain = _expand_home(word)
        if not GUARD_DIR_RE.search(os.path.normpath(plain)):
            continue
        full = _resolve(cwd, plain)
        if full is None:
            if "/" not in plain.rstrip("/"):
                return True
            continue
        parent = os.path.dirname(_real(full))
        here = _real(cwd) if cwd is not None else ""
        if parent == _real(os.path.expanduser("~")) or (
            here and (here == parent or here.startswith(parent.rstrip("/") + "/"))
        ):
            return True
    return False


def redirect_targets(tokens: list[str]) -> tuple[list[str], list[str]]:
    """The files a simple command's redirections write and read. A descriptor (2>&1, >&-) is
    not a file; a heredoc tag and a here-string are not files either."""
    writes: list[str] = []
    reads: list[str] = []
    for index, token in enumerate(tokens[:-1]):
        target = tokens[index + 1]
        if token in OUTPUT_REDIRECTS and not target.isdigit() and target != "-":
            writes.append(target)
        elif token == "<":
            reads.append(target)
    return writes, reads


def file_write_targets(rest: list[str]) -> list[str]:
    """The files a program named on the command line changes: every operand of tee, rm, mv,
    chmod and the like, the destination of cp, install, ln and rsync, the operands of sed or
    perl given -i, a sed w file, dd's of= file, the output of curl and wget, and what find
    -delete removes."""
    if not rest:
        return []
    program = _basename(rest[0])
    args = rest[1:]
    operands = [a for a in args if not a.startswith("-")]
    if program in FILE_COPIERS or program == "mv":
        named = flag_values(args, "t", ("--target-directory",))
        folder = named or operands[-1:]
        sources = [_basename(o.rstrip("/")) for o in operands if o not in folder]
        into = [
            f"{f.rstrip('/')}/{name}"
            for f in folder
            if _holds_config(f)
            for name in sources
            if name
        ]
        return (operands if program == "mv" else folder) + into
    if program in FILE_CHANGERS:
        return operands
    if program in IN_PLACE_EDITORS:
        in_place = any(
            a.startswith("--in-place") or ("i" in _short_flags(a) and not a.startswith("--"))
            for a in args
        )
        written = [] if program == "perl" else [w for a in args for w in SED_WRITE_RE.findall(a)]
        return (operands if in_place else []) + written
    if program == "dd":
        return [a[3:] for a in args if a.startswith("of=")]
    if program == "curl":
        return flag_values(args, "o", ("--output",), attached=True)
    if program == "wget":
        return flag_values(args, "O", ("--output-document",), attached=True)
    if program == "patch":
        return operands[:1]
    if program == "find" and "-delete" in args:
        return find_operands(args)
    return []


def _holds_config(folder: str) -> bool:
    """A destination whose files can be guard configuration: the current directory or one above,
    or a folder the configuration lives in. A copy to any other folder is a backup."""
    plain = os.path.normpath(folder)
    return set(plain) <= set("./") or GUARD_DIR_RE.search(plain) is not None


# The file a sed script writes with its w command or the w flag of s///.
SED_WRITE_RE = re.compile(r"(?:^|[^A-Za-z]|/[a-z0-9]*)w\s+([^\s;}]+)")


def removed_paths(rest: list[str]) -> list[str]:
    """What a command removes, moves or unpacks over as a whole: rm, mv, chmod, find -delete,
    tar -C."""
    program = _basename(rest[0]) if rest else ""
    args = rest[1:]
    if program in ("rm", "mv", "chmod", "chown"):
        return [a for a in args if not a.startswith("-")]
    if program == "find" and "-delete" in args:
        return find_operands(args)
    if program == "tar" and (
        (args and args[0].isalpha() and "x" in args[0])
        or any("x" in _short_flags(a) or a == "--extract" for a in args)
    ):
        return flag_values(args, "C", ("--directory",))
    return []


def flag_values(
    args: list[str], letters: str, longs: Iterable[str], attached: bool = False
) -> list[str]:
    """The values given to the short flags in letters (-c 'x'; -c'x' when attached is set) and
    to the long flags in longs (--eval 'x', --eval='x')."""
    out: list[str] = []
    for index, token in enumerate(args):
        if token.startswith("--"):
            key, eq, value = token.partition("=")
            if key in longs:
                if eq:
                    out.append(value)
                elif index + 1 < len(args):
                    out.append(args[index + 1])
            continue
        flags = _short_flags(token)
        if not flags:
            continue
        if flags[-1] in letters and index + 1 < len(args):
            out.append(args[index + 1])
        elif attached and flags[0] in letters and len(flags) > 1 and not flags[1:].isalpha():
            out.append(flags[1:])
    return out


def inline_code(rest: list[str]) -> list[str]:
    """The code an interpreter runs from its own command line (python -c, node -e, perl -e,
    ruby -e, php -r, bun -e, deno eval), which the parser can read but not follow."""
    if not rest:
        return []
    name = _basename(rest[0])
    args = rest[1:]
    if name == "deno":
        return args[1:2] if args[:1] == ["eval"] else []
    if name in ("awk", "gawk", "mawk"):
        return [a for a in args if not a.startswith("-") and ("{" in a or "ENVIRON" in a)][:1]
    letters = "c" if PYTHON_RE.match(name) else INLINE_CODE_FLAGS.get(name)
    if letters is None:
        return []
    return flag_values(args, letters, INLINE_CODE_LONG, attached=True)


def script_file(rest: list[str], cwd: Path | None) -> tuple[bool, str]:
    """The script an interpreter runs from a file (bash deploy.sh, python3 tool.py, node x.js)
    as (is_shell, text). Only a script with uncommitted changes is opened: new, edited, ignored,
    untracked, or outside any repository. A committed script is reviewed code. A secret file is
    never opened, and neither is a file over 256 KB."""
    if not rest:
        return False, ""
    name = _basename(rest[0])
    args = rest[1:]
    shell = name in SHELLS
    if name == "deno":
        args = args[1:] if args[:1] == ["run"] else []
    elif not (shell or PYTHON_RE.match(name) or name in SCRIPT_RUNNERS):
        return False, ""
    operand = ""
    for token in args:
        flags = _short_flags(token)
        if (shell and "c" in flags) or (PYTHON_RE.match(name) and "m" in flags):
            return False, ""  # inline code or a module, not a file
        if not token.startswith("-"):
            operand = token
            break
    script = _resolve(cwd, operand) if operand else None
    if script is None or is_secret_file(operand):
        return False, ""
    try:
        if not script.is_file() or script.stat().st_size > SCRIPT_LIMIT or _committed(script):
            return False, ""
        return shell, script.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False, ""


def _committed(file: Path) -> bool:
    """True when git tracks the file and its content is the content of the last commit. The file
    is hashed as it is, not compared with ``git status``, which runs the repository's own clean
    filter and trusts an --assume-unchanged mark."""
    where, name = file.parent, file.name
    code, staged = gitcall.run(where, "ls-files", "-s", "--", name)
    fields = staged.split()
    if code != 0 or len(fields) < 4:
        return False
    code, committed = gitcall.run(where, "rev-parse", "--verify", "--quiet", f"HEAD:./{name}")
    if code != 0 or committed.strip() != fields[1]:
        return False
    code, now = gitcall.run(where, "hash-object", "--no-filters", "--", name)
    return code == 0 and now.strip() == fields[1]


def environment_value(name: str) -> str:
    """A variable's value in the hook's environment, which the shell tool's commands inherit.
    The guard matches it against patterns and never puts it into a reason."""
    return os.environ.get(name, "")


def secret_variable(name: str) -> bool:
    """True when a variable's name marks it as holding a credential: GITLAB_TOKEN,
    AWS_SECRET_ACCESS_KEY, DB_PASSWORD. PATH, HOME and PWD are not."""
    upper = name.upper()
    parts = upper.split("_")
    return any(part in SECRET_NAME_PARTS for part in parts) or upper.endswith(SECRET_NAME_ENDINGS)


def environment_print(stripped: list[str]) -> tuple[str, list[str]]:
    """Why a simple command prints credentials from the environment (SECRET-2), and the
    variables it prints by name. The reason covers the whole environment (env or printenv with
    no command or name, export -p, declare -p, set alone) and a variable whose name marks a
    credential; the guard checks the values of the other printed variables."""
    rest = _strip_wrappers(stripped)
    if not rest:
        # Only wrappers and assignments are left: a bare env prints, the rest run nothing.
        last = [i for i, t in enumerate(stripped) if _basename(t) == "env"]
        rest = stripped[last[-1] :] if last else []
    if not rest:
        return "", []
    reason, printed = _environment_print(rest)
    return reason, printed


# A call that prints, up to the end of its line.
PRINT_CALL_RE = re.compile(
    r"\b(?:print|pprint|puts|say|echo|log|write|dumps?|inspect|printf)\b([^;\n]*)"
)
# The whole environment in each language's spelling. An index, a lookup or a list of names is
# not the whole of it.
_NOT_WHOLE = r"\b(?!\s*(?:\[|\{|\.(?!items|values|copy(?!\(\)\.keys)|to_)))"
CODE_ENV_RE = {
    "python": re.compile(r"\bos\.environ" + _NOT_WHOLE),
    "node": re.compile(r"\bprocess\.env" + _NOT_WHOLE),
    "awk": re.compile(r"\bENVIRON" + _NOT_WHOLE),
    "ruby": re.compile(r"\bENV" + _NOT_WHOLE),
    "perl": re.compile(r"%\{?ENV\b"),
    "php": re.compile(r"\$_ENV\b(?!\s*\[)|\bgetenv\(\s*\)"),
}
CODE_LANGUAGES = {"nodejs": "node", "bun": "node", "deno": "node", "gawk": "awk", "mawk": "awk"}
# A string or a pattern in code, with nothing interpolated into it.
CODE_LITERAL_RE = re.compile(r"'[^'{}\n]*'|\"[^\"{}\n]*\"|/[^/{}\s]*/")
# One variable of the environment.
CODE_ENV_NAME_RE = re.compile(
    r"(?:os\.environ(?:\.get)?|getenv|process\.env|ENVIRON|ENV(?:\.fetch)?)"
    r"[\[({.]+\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)"
)
# Code that shows a credential's length or presence prints no credential.
CODE_LENGTH_RE = re.compile(r"\b(?:len|bool|strlen|sha256)\((?:[^()]|\([^()]*\))*\)")


def code_print(program: str, args: list[str], code: list[str]) -> str:
    """Why inline code prints credentials from the environment (SECRET-2), or an empty string."""
    prints_result = program in ("node", "nodejs") and any(
        a == "--print" or "p" in _short_flags(a) for a in args
    )
    language = "python" if PYTHON_RE.match(program) else CODE_LANGUAGES.get(program, program)
    whole = CODE_ENV_RE.get(language)
    for text in code:
        text = CODE_LENGTH_RE.sub("", text[:SCRIPT_LIMIT])
        printed = [text] if prints_result else PRINT_CALL_RE.findall(text)
        if program in ("awk", "gawk", "mawk") and "print" in text:
            printed = [text]
        for line in printed:
            if whole and whole.search(CODE_LITERAL_RE.sub("", line)):
                return f"{program} prints the whole environment, credentials included"
            for name in CODE_ENV_NAME_RE.findall(line):
                if secret_variable(name):
                    return f"{program} prints ${name}, a credential"
    return ""


def _jq_environment(script: str) -> bool:
    """A jq filter that reads ``env`` or ``$ENV`` whole. As the key of an object (``{env: .a}``,
    ``{name, env}``) the word is only a name."""
    if re.search(r"\$ENV\b(?!\.)", script):
        return True
    open_brackets: list[str] = []
    before = ""
    for match in re.finditer(r'"(?:\\.|[^"\\])*"|[.$]?\w+|\S', script):
        word = match.group()
        if word == "env" and not re.match(r"\s*[.:]", script[match.end() : match.end() + 20]):
            inside = open_brackets[-1:] == ["{"]
            if not (inside and before in ("{", ",")):
                return True
        if word in ("(", "[", "{"):
            open_brackets.append(word)
        elif word in (")", "]", "}") and open_brackets:
            open_brackets.pop()
        before = word
    return False


def _environment_print(rest: list[str]) -> tuple[str, list[str]]:
    name = _basename(rest[0])
    args = rest[1:]
    if name == "env":
        if any(a in ("-i", "--ignore-environment") or a == "-" for a in args):
            return "", []
        index = 0
        while index < len(args):
            token = args[index]
            if token in ("-u", "--unset", "-C", "--chdir"):
                index += 2
                continue
            if token.startswith("-") or ENV_ASSIGN_RE.match(token):
                index += 1
                continue
            return "", []  # env runs a command: a wrapper, not a print
        return "env with no command prints the whole environment, credentials included", []
    if name == "printenv":
        names = [a for a in args if not a.startswith("-")]
        if not names:
            return "printenv with no name prints the whole environment, credentials included", []
        secret = [n for n in names if secret_variable(n)]
        if secret:
            return f"printenv {' '.join(secret[:3])} prints a credential", names
        return "", names
    if name in ("declare", "typeset") and any("p" in _short_flags(a) for a in args):
        names = [a for a in args if not a.startswith("-")]
        secret = [n for n in names if secret_variable(n)]
        if secret:
            return f"{name} -p {secret[0]} prints a credential", names
        if names:
            return "", names
    if name in ("export", "declare", "typeset") and all(a.startswith("-") for a in args):
        if not args:
            return f"{name} with no arguments prints every variable, credentials included", []
        if name == "export" or any(set(_short_flags(a)) & {"p", "x"} for a in args):
            return f"{' '.join(rest)} prints every exported variable, credentials included", []
        return "", []
    if name == "jq":
        for script in [a for a in args if not a.startswith("-")][:1]:
            if _jq_environment(script):
                return "jq prints the whole environment, credentials included", []
            for found in re.findall(r"(?:\benv|\$ENV)\.([A-Za-z_]\w*)", script):
                if secret_variable(found):
                    return f"jq prints ${found}, a credential", []
    if name == "set" and not args:
        return "set with no arguments prints every variable, credentials included", []
    if name in ("echo", "printf"):
        named = _unique([m.group(1) for a in args for m in VAR_REF_RE.finditer(a)])
        secret = [n for n in named if secret_variable(n)]
        if secret:
            return f"{name} ${secret[0]} prints a credential", named
        return "", named
    return "", []


def database_write(tokens: list[str], clients: Iterable[str]) -> tuple[str, list[str]]:
    """Why a database client call can change data (PROD-1), with the statements it was given.
    It can change data when a statement writes, or when the hook cannot read the statements (a
    file, stdin, an interactive session, a client it has no flag table for). The reason is empty
    for a client call that only runs read statements, or for a program that is no client."""
    rest = _strip_wrappers(_strip_redirections(tokens))
    if not rest or _basename(rest[0]) not in set(clients):
        return "", []
    statements = _statements(rest)
    return _database_write(rest, statements), statements


def _statements(rest: list[str]) -> list[str]:
    name = _basename(rest[0])
    if name not in QUERY_FLAGS:
        return []
    letters, longs = QUERY_FLAGS[name]
    return flag_values(rest[1:], letters, longs, attached=True)


def _database_write(rest: list[str], statements: list[str]) -> str:
    name = _basename(rest[0])
    args = rest[1:]
    if name == "pg_restore":
        return "pg_restore writes a dump into the database"
    if name == "redis-cli":
        index = 0
        while index < len(args):
            token = args[index]
            if token in REDIS_VALUE_FLAGS:
                index += 2
                continue
            if token.startswith("-"):
                index += 1
                continue
            verb = token.lower()
            if verb in REDIS_WRITE_VERBS:
                return f"runs the write command {token}"
            return ""
        return "reads its commands from stdin or an interactive session, which the hook cannot see"
    if name not in QUERY_FLAGS:
        return f"{name} has no statement flags the hook knows, so any call may write"
    file_flags = QUERY_FILE_FLAGS.get(name, ())
    for token in args:
        key, _, value = token.partition("=")
        if key in file_flags or (name != "mongosh" and key[:2] in file_flags and key[1:2] != "-"):
            return f"runs the statements in a file ({value or 'named after ' + key}), which the hook does not open"
    if not statements:
        return "reads its statements from stdin, a file or an interactive session, which the hook cannot see"
    text = " ".join(statements)
    found = SQL_WRITE_RE.search(text) or MONGO_WRITE_RE.search(text)
    copy = SQL_COPY_RE.search(text)
    if copy and SQL_FROM_RE.search(text, copy.end()):
        found = found or copy
    if found:
        return f"runs a write ({found.group(0).strip()[:24]})"
    return ""


def is_secret_file(path: str, cwd: Path | None = None) -> bool:
    """True when the path names a credential file and is not a published example of one."""
    return any(
        SECRET_FILE_RE.search(name) and not SECRET_FILE_EXAMPLE_RE.search(name)
        for name in spellings(path, cwd)
    ) or (cwd is not None and any(_env_glob(word) for word in _braces(path)))


def secret_glob(pattern: str) -> bool:
    """True when a file tool's glob (``.env*``, ``**/id_rsa``) picks out credential files. A
    broad glob such as ``*.json`` or ``*`` does not: it names no credential."""
    return any(
        is_secret_file(word)
        or (
            len(_basename(word).strip("*?")) > 1
            and not _basename(word).startswith("*.")
            and any(fnmatch.fnmatch(name, _basename(word)) for name in SECRET_FILE_SAMPLES)
        )
        for word in _braces(pattern)
    )


def _config_setting(rest: list[str]) -> tuple[str, str] | None:
    """The key and value a ``git config`` call sets, in the old form (``git config KEY VALUE``)
    and the new (``git config set KEY VALUE``), or None when it reads or unsets."""
    words: list[str] = []
    index = 0
    while index < len(rest):
        token = rest[index]
        index += 1
        if token.startswith("-") and not words[1:]:
            if token.startswith(CONFIG_READ_FLAGS):
                return None
            index += token in CONFIG_WITH_ARG
            continue
        if not words and token in CONFIG_READ_VERBS:
            return None
        words.append(token)
    if words[:1] == ["set"]:
        words = words[1:]
    return (words[0], words[1]) if len(words) > 1 else None


def _overrides(key: str, value: str) -> bool:
    """True when setting ``key`` changes which hooks run, or makes every push a forced one."""
    if HOOK_OVERRIDE_RE.match(key):
        return True
    push = PUSH_CONFIG_RE.match(key)
    if push is None:
        return False
    if push.group(1).lower() == "push":
        return value.startswith("+") or value == SUBST_PLACEHOLDER
    return value.lower() not in ("false", "no", "off", "0")


def _git_globals(args: list[str]) -> tuple[list[tuple[str, str]], int]:
    """Global options before the git subcommand as (option, value) pairs, and the index of the
    subcommand (``len(args)`` when there is none). ``-cKEY=VAL``, ``--git-dir=X`` and the
    two-token forms come back as pairs; a flag comes back with an empty value."""
    pairs: list[tuple[str, str]] = []
    index = 0
    while index < len(args):
        token = args[index]
        if token in GIT_GLOBAL_WITH_ARG:
            pairs.append((token, args[index + 1] if index + 1 < len(args) else ""))
            index += 2
            continue
        if (
            token.startswith("--")
            and "=" in token
            and token.split("=", 1)[0] in GIT_GLOBAL_WITH_ARG
        ):
            option, value = token.split("=", 1)
            pairs.append((option, value))
            index += 1
            continue
        if token.startswith("-c") and len(token) > 2 and not token.startswith("--"):
            pairs.append(("-c", token[2:]))
            index += 1
            continue
        if token.startswith("-"):
            pairs.append((token, ""))
            index += 1
            continue
        break
    return pairs, index


def _config_pairs(args: list[str]) -> list[tuple[str, str]]:
    """The keys a git call's own -c and --config-env options set. The value of --config-env is in
    a variable, so it comes back as a mark."""
    out: list[tuple[str, str]] = []
    for option, value in _git_globals(args)[0]:
        key, eq, setting = value.partition("=")
        if option == "-c":
            out.append((key, setting if eq else "true"))
        elif option == "--config-env":
            out.append((value.rpartition("=")[0], SUBST_PLACEHOLDER))
    return out


def _overrides_hooks(args: list[str]) -> bool:
    """True when a global option sets core.hooksPath, include.path or an alias."""
    return any(_overrides(key, value) for key, value in _config_pairs(args))


def _git_workdir(args: list[str], cwd: Path | None) -> Path | None:
    """The directory a git command runs in after its global ``-C`` and ``--git-dir`` options."""
    current = cwd
    for option, value in _git_globals(args)[0]:
        if option == "-C" and value:
            current = _resolve(current, value)
        elif option == "--git-dir" and _basename(value.rstrip("/")) == ".git":
            current = _resolve(current, os.path.dirname(value.rstrip("/")) or ".")
    return current


def _git_subcommand(args: list[str]) -> tuple[str | None, list[str]]:
    _, index = _git_globals(args)
    if index >= len(args):
        return None, []
    return args[index], args[index + 1 :]


# The shortest prefix git takes for each long option the parser acts on. Git accepts any prefix
# that names one option only, so --no-verif is --no-verify and --no-ver is an error.
LONG_PREFIXES: dict[str, tuple[tuple[str, str], ...]] = {
    "add": (
        ("--a", "--all"),
        ("--u", "--update"),
        ("--pathspec-fr", "--pathspec-from-file"),
    ),
    "commit": (
        ("--am", "--amend"),
        ("--no-veri", "--no-verify"),
        ("--m", "--message"),
        ("--fil", "--file"),
        ("--tr", "--trailer"),
        ("--dr", "--dry-run"),
        ("--no-dr", "--no-dry-run"),
        ("--pathspec-fr", "--pathspec-from-file"),
    ),
    "push": (
        ("--al", "--all"),
        ("--b", "--branches"),
        ("--m", "--mirror"),
        ("--de", "--delete"),
        ("--ta", "--tags"),
        ("--dr", "--dry-run"),
        ("--no-dr", "--no-dry-run"),
        ("--no-veri", "--no-verify"),
        ("--force-w", "--force-with-lease"),
        ("--force-i", "--force-if-includes"),
        ("--rep", "--repo"),
        ("--prun", "--prune"),
    ),
    "other": (("--no-veri", "--no-verify"),),
}


def _full_option(token: str, sub: str) -> str:
    """``token`` with an abbreviated long option written out."""
    if not token.startswith("--") or token == "--":
        return token
    name, eq, value = token.partition("=")
    for shortest, full in LONG_PREFIXES[sub]:
        if name.startswith(shortest) and full.startswith(name):
            return full + eq + value
    return token


# Git commands that change files in the work tree by name.
GIT_FILE_CHANGERS = {"restore", "checkout", "rm", "mv"}
# Git commands that make commits and run hooks --no-verify skips.
GIT_HOOKED = {"merge", "rebase", "am", "pull"}


def _classify_git(facts: Facts, args: list[str], cwd: Path | None, xargs: bool = False) -> None:
    sub, rest = _git_subcommand(args)
    facts.remote_urls = [u for k, v in _config_pairs(args) for u in _config_urls(k, v)]
    if sub is None:
        facts.kind = "git-other"
        return
    if sub in ("add", "stage"):
        facts.kind = "git-add"
        _parse_add(facts, rest, cwd, xargs)
    elif sub == "commit":
        facts.kind = "git-commit"
        _parse_commit(facts, rest, cwd)
    elif sub == "history" and rest and not rest[0].startswith("-"):
        facts.kind = "git-commit"  # rewrites commits, and git runs no commit hook for it
        facts.dry_run = any(len(t) > 3 and "--dry-run".startswith(t) for t in rest)
    elif sub in ("push", "send-pack"):
        facts.kind = "git-push"
        _parse_push(facts, rest, cwd, xargs)
    elif sub == "tag":
        facts.kind = "git-tag"
        _parse_tag(facts, rest)
    elif sub == "config":
        facts.kind = "git-config"
        setting = _config_setting(rest)
        if setting is not None:
            facts.hooks_path_override = facts.hooks_path_override or _overrides(*setting)
            facts.remote_urls += _config_urls(*setting)
    else:
        facts.kind = "git-other"
        operands = [t for t in rest if not t.startswith("-")]
        if sub in GIT_HOOKED:
            facts.no_verify = any(_full_option(t, "other") == "--no-verify" for t in rest)
        elif sub == "remote" and rest[:1] in (["add"], ["set-url"]):
            facts.remote_urls += [u for u in operands[2:] if "--delete" not in rest][:1]
        elif sub in GIT_FILE_CHANGERS:
            index_only = "--cached" in rest or (
                sub == "restore"
                and bool({"--staged", "-S"} & set(rest))
                and not {"--worktree", "-W"} & set(rest)
            )
            if not index_only:
                facts.writes_guard_config += [t for t in operands if is_guard_config(t, cwd)]
        elif sub in ("show", "cat-file"):
            named = [t.rpartition(":")[2] for t in operands if ":" in t]
            facts.reads_secret_file = [n for n in named if is_secret_file(n)]
        elif sub == "diff" and "--no-index" in rest:
            facts.reads_secret_file = [t for t in operands if is_secret_file(t, cwd)]
        elif (sub == "credential" and rest[:1] == ["fill"]) or (
            sub.startswith("credential-") and "get" in rest
        ):
            facts.prints_secret = f"git {sub} {rest[-1]} prints a stored password"


def _config_urls(key: str, value: str) -> list[str]:
    """The URL a configuration key sends pushes to (PUSH-3)."""
    if re.match(r"^remote\..+\.(url|pushurl)$", key, re.IGNORECASE):
        return [value]
    rewrite = re.match(r"^url\.(.+)\.(insteadof|pushinsteadof)$", key, re.IGNORECASE)
    return [rewrite.group(1)] if rewrite else []


HOST_ALIASES = {"ssh.github.com": "github.com", "altssh.gitlab.com": "gitlab.com"}


def url_host(url: str) -> str:
    """The host a git URL names, the same for its https, ssh and scp forms; empty for a local
    path or a remote's name. A host the parser cannot read comes back as written, and so does a
    transport helper (``ext::``), which can run any program."""
    if re.match(r"^[A-Za-z][\w+.-]*::", url):
        return url.split("::", 1)[0].lower() + "::"
    match = re.match(r"^([A-Za-z][\w+.-]*)://(?:[^/]*@)?(\[[^\]]*\]|[^/:]*)", url)
    if match:
        if match.group(1).lower() == "file":
            return ""
        host = match.group(2)
    else:
        scp = re.match(r"^(?:[^/:]*@)?([^/:]+):(?!//)", url)
        if scp is None:
            return url if url.startswith("$") or SUBST_PLACEHOLDER in url else ""
        host = scp.group(1)
        if len(host) == 1:
            return ""  # a drive letter
    host = host.lower()
    return HOST_ALIASES.get(host, host)


def remote_hosts(cwd: Path | None) -> set[str] | None:
    """The hosts the repository's remotes use, or None when it has no remote or cannot be read."""
    if cwd is None:
        return None
    code, listed = _once(lambda: gitcall.run(cwd, "remote", "-v"), "remotes", cwd)
    urls = [
        line.split("\t", 1)[1].rsplit(" (", 1)[0] for line in listed.splitlines() if "\t" in line
    ]
    if code != 0 or not urls:
        return None
    return {url_host(url) for url in urls}


def known_host(host: str, known: set[str]) -> bool:
    """A host in use, or an ssh alias of one (``github.com-work``)."""
    if host in known:
        return True
    return any(k and host.startswith(k + "-") and "." not in host[len(k) :] for k in known)


def _root_pathspec(spec: str, cwd: Path | None) -> bool:
    """True when a pathspec names the whole tree or the directory the command runs in: ``.``,
    ``src/..``, ``:/``, ``**``, ``"$PWD"``, or its absolute path."""
    if spec in (":", TOP_SUBST, "$PWD", "${PWD}"):
        return True
    match = re.match(r"^:(?:\(([^)]*)\)|(/))", spec)
    if match:
        spec = spec[match.end() :]
        if not spec:
            return True
    if not spec:
        return False
    if set(spec) <= set("*?./"):
        return not spec.startswith("/")
    plain = os.path.normpath(spec)
    if plain == "." or set(plain) <= set("./"):
        return True
    if os.path.isabs(plain) and cwd is not None:
        here = _real(cwd)
        top = _real(plain)
        return here == top or here.startswith(top.rstrip("/") + "/")
    return False


def _sweeps(pathspecs: list[str], cwd: Path | None) -> bool:
    """True when the pathspecs take in everything: one names the root, one is a list a
    substitution builds, or all of them only exclude."""
    specs = [word for spec in pathspecs for word in _braces(spec)]
    excluded = [s for s in specs if re.match(r"^:(?:[!^]|\([^)]*exclude)", s)]
    if specs and len(excluded) == len(specs):
        return True
    return any(s == SUBST_PLACEHOLDER or _root_pathspec(s, cwd) for s in specs if s not in excluded)


def _parse_add(facts: Facts, rest: list[str], cwd: Path | None, xargs: bool) -> None:
    pathspecs: list[str] = []
    update = False
    from_list = xargs  # the paths come from another command's output, so nothing names them
    index = 0
    while index < len(rest):
        token = _full_option(rest[index], "add")
        index += 1
        if token == "--":
            pathspecs.extend(rest[index:])
            break
        if token in ("-A", "--all", "--no-ignore-removal"):
            facts.add_all = True
        elif token in ("-u", "--update"):
            update = True
        elif token.startswith("--pathspec-from-file"):
            _, eq, value = token.partition("=")
            if not eq:
                value = rest[index] if index < len(rest) else ""
                index += 1
            from_list = from_list or value in ("-", "/dev/stdin")
        elif token.startswith("--"):
            continue
        elif flags := _short_flags(token):
            if "A" in flags:
                facts.add_all = True
            if "u" in flags:
                update = True
        else:
            pathspecs.append(token)
    facts.add_all = (
        from_list or _sweeps(pathspecs, cwd) or ((facts.add_all or update) and not pathspecs)
    )


# Short options of git commit that take the next word. -S and -u take only an attached value.
COMMIT_ARG_LETTERS = set("mFCct")
COMMIT_ATTACHED_LETTERS = set("Su")


def _parse_commit(facts: Facts, rest: list[str], cwd: Path | None) -> None:
    index = 0
    pathspecs: list[str] = []
    while index < len(rest):
        token = _full_option(rest[index], "commit")
        index += 1
        if token == "--":
            pathspecs.extend(rest[index:])
            break
        if token in ("-a", "--all"):
            facts.commit_all = True
        elif token == "--amend":
            facts.amend = True
        elif token in ("--dry-run", "--no-dry-run"):
            facts.dry_run = token == "--dry-run"
        elif token in ("-n", "--no-verify"):
            facts.no_verify = True
        elif token in ("-m", "--message"):
            if index < len(rest):
                facts.texts.append(rest[index])
                index += 1
        elif token.startswith("--message="):
            facts.texts.append(token.split("=", 1)[1])
        elif token in ("-F", "--file"):
            if index < len(rest):
                _text_file(facts, rest[index])
                index += 1
        elif token.startswith("--file="):
            _text_file(facts, token.split("=", 1)[1])
        elif token == "--trailer":
            if index < len(rest):
                facts.texts.append(rest[index])
                index += 1
        elif token.startswith("--trailer="):
            facts.texts.append(token.split("=", 1)[1])
        elif token.startswith("--"):
            if token in (
                "--template",
                "--reuse-message",
                "--reedit-message",
                "--fixup",
                "--squash",
                "--author",
                "--date",
                "--cleanup",
                "--pathspec-from-file",
            ):
                index += 1
        else:
            flags = _short_flags(token)
            if not flags:
                pathspecs.append(token)
                continue
            for position, letter in enumerate(flags):
                if letter == "a":
                    facts.commit_all = True
                elif letter == "n":
                    facts.no_verify = True
                elif letter in COMMIT_ATTACHED_LETTERS:
                    break
                elif letter in COMMIT_ARG_LETTERS:
                    attached = flags[position + 1 :]
                    if attached:
                        value = attached
                    elif index < len(rest):
                        value = rest[index]
                        index += 1
                    else:
                        value = ""
                    if letter == "m":
                        facts.texts.append(value)
                    elif letter == "F":
                        _text_file(facts, value)
                    break
    if _sweeps(pathspecs, cwd):
        facts.commit_all = True


def _text_file(facts: Facts, value: str) -> None:
    if value in ("-", "/dev/stdin"):
        facts.text_from_stdin = True
    elif value.startswith("<(") or SUBST_PLACEHOLDER in value:
        facts.text_by_substitution = True
    elif value:
        facts.text_files.append(value)


def _parse_tag(facts: Facts, rest: list[str]) -> None:
    index = 0
    while index < len(rest):
        token = rest[index]
        index += 1
        if token in ("-m", "--message") and index < len(rest):
            facts.texts.append(rest[index])
            index += 1
        elif token.startswith("--message="):
            facts.texts.append(token.split("=", 1)[1])
        elif token in ("-F", "--file") and index < len(rest):
            _text_file(facts, rest[index])
            index += 1
        elif token.startswith("--file="):
            _text_file(facts, token.split("=", 1)[1])
        elif token in ("-f", "--force"):
            facts.force = True
        else:
            flags = _short_flags(token)
            if "f" in flags:
                facts.force = True
            if "m" in flags:
                attached = flags.split("m", 1)[1]
                if attached:
                    facts.texts.append(attached)
                elif index < len(rest):
                    facts.texts.append(rest[index])
                    index += 1


PUSH_WITH_ARG = {
    "-o",
    "--push-option",
    "--repo",
    "--receive-pack",
    "--exec",
    "--signed",
    "--recurse-submodules",
}


def _parse_push(facts: Facts, rest: list[str], cwd: Path | None, xargs: bool = False) -> None:
    positionals: list[str] = []
    index = 0
    delete = False
    push_all = False
    prune = False
    while index < len(rest):
        token = _full_option(rest[index], "push")
        index += 1
        if token == "--":
            positionals.extend(rest[index:])
            break
        if (
            token in ("-f", "--force")
            or token.startswith("--force-with-lease")
            or token == "--force-if-includes"
        ):
            facts.force = True
        elif token == "--tags":
            facts.tags_pushed = True
        elif token in ("--all", "--branches"):
            push_all = True
        elif token == "--mirror":
            facts.mirror = True
            facts.force = True
        elif token in ("-d", "--delete"):
            delete = True
        elif token == "--prune":
            prune = True
        elif token in ("-n", "--dry-run", "--no-dry-run"):
            facts.dry_run = token != "--no-dry-run"
        elif token == "--no-verify":
            facts.no_verify = True
        elif token in PUSH_WITH_ARG:
            if token == "--repo" and index < len(rest):
                facts.destination = rest[index]
            index += 1
        elif token.startswith("--repo="):
            facts.destination = token.split("=", 1)[1]
        elif token.startswith("--"):
            continue
        elif flags := _short_flags(token):
            letters = flags.split("o", 1)[0]
            if "f" in letters:
                facts.force = True
            if "d" in letters:
                delete = True
            if "n" in letters:
                facts.dry_run = True
            if flags.endswith("o") and flags.count("o") == 1:
                index += 1
        else:
            positionals.append(token)
    facts.destination = positionals[0] if positionals else facts.destination
    if facts.destination:
        facts.remote_urls.append(facts.destination)
    refspecs = positionals[1:]
    branch: list[str] = []  # the current branch, read once and only when a refspec needs it

    def here() -> str:
        if not branch:
            branch.append(current_branch(cwd) or "HEAD")
        return branch[0]

    def name_of(ref: str) -> str:
        if BRANCH_SUBST in ref:
            ref = ref.replace(BRANCH_SUBST, here())
        name = _branch_name(ref)
        return here() if name in ("HEAD", "@") else name

    if delete:
        facts.deletes = [name_of(r) for r in refspecs]
        facts.unread_target = xargs or any(_unread(name) for name in facts.deletes)
        return
    split = []
    for spec in refspecs:
        force_this = spec.startswith("+")
        src, colon, dst = spec.lstrip("+").partition(":")
        split.append((force_this, src, dst if colon else src, bool(colon)))
    tags = _tags_among(cwd, [src for _, src, dst, _ in split if _maybe_tag(src, dst)])
    for force_this, src, dst, colon in split:
        if colon and not src and not dst:
            facts.force = facts.force or force_this
            facts.targets.append("*")  # ":" pushes every branch both sides have
            continue
        if src == "":
            facts.deletes.append(name_of(dst))
            continue
        if _names_tag(src, dst) or (src in tags and _maybe_tag(src, dst)):
            facts.tags_pushed = True
            if force_this or facts.force:
                facts.force_tags = True
            continue
        if force_this:
            facts.force = True
        facts.targets.append(name_of(dst))
    if facts.tags_pushed and facts.force:
        facts.force_tags = True
    if push_all or facts.mirror:
        facts.targets.append("*")
    if prune:
        facts.deletes.extend(t for t in facts.targets if "*" in t)
    if not refspecs and not facts.tags_pushed and not push_all and not facts.mirror:
        facts.targets.append(here())
    unread = [t for t in facts.targets if _unread(t)]
    facts.unread_target = (facts.force and (bool(unread) or xargs)) or any(
        _unread(name) for name in facts.deletes
    )


def _unread(name: str) -> bool:
    """A branch name only the shell knows, or HEAD where the current branch could not be read."""
    return name == "HEAD" or "$" in name or "`" in name or SUBST_PLACEHOLDER in name


def names_branch(target: str, branch: str) -> bool:
    """True when a push target is the branch, or a pattern or brace list that takes it in."""
    return any(
        word == branch or ("*" in word and fnmatch.fnmatchcase(branch, _branch_name(word)))
        for word in _braces(target)
    )


def _branch_name(ref: str) -> str:
    for prefix in ("refs/heads/", "refs/remotes/origin/", "heads/"):
        if ref.startswith(prefix):
            return ref[len(prefix) :]
    return ref


def _names_tag(src: str, dst: str) -> bool:
    return src.startswith(("refs/tags/", "tags/")) or dst.startswith("refs/tags/")


def _maybe_tag(src: str, dst: str) -> bool:
    """A short name that is a tag only if the repository has one by that name."""
    if _names_tag(src, dst) or dst.startswith("refs/heads/") or src in ("HEAD", "@", ""):
        return False
    return not src.startswith("refs/")


def _tags_among(cwd: Path | None, names: list[str]) -> set[str]:
    """Which of the names are tags, read in one git call."""
    if cwd is None or not names:
        return set()
    wanted = tuple(dict.fromkeys(names))
    asked = _once(lambda: set(), "tags asked", cwd)
    asked.add(wanted)
    # After a few different questions one list of every tag is cheaper.
    refs = ("refs/tags",) if len(asked) > 5 else tuple(f"refs/tags/{n}" for n in wanted)
    _, listed = _once(
        lambda: gitcall.run(cwd, "for-each-ref", "--format=%(refname)", *refs, timeout=3),
        "tags",
        cwd,
        refs,
    )
    return {line[len("refs/tags/") :] for line in listed.splitlines()}


def current_branch(cwd: Path | None) -> str | None:
    if cwd is None:
        return None
    code, out = _once(
        lambda: gitcall.run(cwd, "symbolic-ref", "--short", "-q", "HEAD", timeout=3), "head", cwd
    )
    return (out.strip() or None) if code == 0 else None


def _options(args: list[str], value_options: set[str]) -> Iterable[tuple[str, str]]:
    """Each option as (name, value) and each operand as ("", word), the way gh and glab read
    them: ``--body x``, ``--body=x``, ``-b x``, ``-bx``, ``-b=x`` and ``-ibx`` with a leading
    switch. An option outside ``value_options`` is a switch with an empty value."""
    index = 0
    while index < len(args):
        token = args[index]
        index += 1
        if token == "--":
            for word in args[index:]:
                yield "", word
            return
        if token.startswith("--"):
            name, eq, value = token.partition("=")
            if not eq and name in value_options and index < len(args):
                value = args[index]
                index += 1
            yield name, value
            continue
        letters = _short_flags(token)
        if not letters:
            yield "", token
            continue
        for at, letter in enumerate(letters):
            name = "-" + letter
            if name not in value_options:
                yield name, ""
                continue
            value = letters[at + 1 :]
            if value:
                value = value[1:] if value.startswith("=") else value
            elif index < len(args):
                value = args[index]
                index += 1
            yield name, value
            break


def _collect_text_options(
    facts: Facts, args: list[str], text_options: set[str], file_options: set[str]
) -> None:
    for name, value in _options(args, text_options | file_options):
        if name in file_options:
            _text_file(facts, value)
        elif name in text_options and value:
            facts.texts.append(value)


# Options of gh pr and glab mr that take a value, so the value is not read as the request.
PR_VALUE_OPTIONS = {
    "--body",
    "-b",
    "--body-file",
    "-F",
    "--title",
    "-t",
    "--subject",
    "--author-email",
    "--match-head-commit",
    "--repo",
    "-R",
    "--head",
    "-H",
    "--base",
    "-B",
    "--description",
    "-d",
    "--message",
    "-m",
    "--source-branch",
    "-s",
    "--target-branch",
    "--assignee",
    "-a",
    "--reviewer",
    "-r",
    "--label",
    "-l",
    "--milestone",
    "-M",
    "--sha",
    "--squash-message",
}
GH_PR_ACTS = {"merge": "merge", "review": "review", "create": "open"}
GLAB_MR_ACTS = {
    "merge": "merge",
    "approve": "review",
    "note": "review",
    "note create": "review",
    "note draft publish": "review",
    "create": "open",
}
# Short flags that are switches for one verb and take a value for another.
PR_SWITCHES = {
    "gh merge": {"-d", "-m", "-r", "-s"},
    "gh review": {"-a", "-r"},
    "glab merge": {"-d", "-r", "-s"},
}


def _pr_facts(facts: Facts, act: str, cli: str, verb: str, rest: list[str]) -> None:
    facts.pr_act = act
    heads = ("--head", "-H") if cli == "gh" else ("--source-branch", "-s")
    for name, value in _options(rest, PR_VALUE_OPTIONS - PR_SWITCHES.get(f"{cli} {verb}", set())):
        if name in heads:
            facts.pr_head = value.split(":")[-1]
        elif not name and not facts.pr_target and act != "open":
            facts.pr_target = value


@dataclass
class ForgeCli:
    """What the hook knows about one forge CLI."""

    name: str
    write: dict[str, set[str]]
    read: set[str]
    read_nouns: set[str]
    nouns: set[str]
    noun_aliases: dict[str, str]
    verb_aliases: dict[str, str]
    text_options: set[str]
    text_file_options: set[str]
    pr_noun: str
    pr_acts: dict[str, str]


GH = ForgeCli(
    "gh",
    GH_WRITE,
    GH_READ,
    GH_READ_NOUNS,
    GH_NOUNS,
    GH_NOUN_ALIASES,
    GH_VERB_ALIASES,
    GH_TEXT_OPTIONS,
    GH_TEXT_FILE_OPTIONS,
    "pr",
    GH_PR_ACTS,
)
GLAB = ForgeCli(
    "glab",
    GLAB_WRITE,
    GLAB_READ,
    GLAB_READ_NOUNS,
    GLAB_NOUNS,
    GLAB_NOUN_ALIASES,
    GLAB_VERB_ALIASES,
    GLAB_TEXT_OPTIONS,
    GLAB_TEXT_FILE_OPTIONS,
    "mr",
    GLAB_MR_ACTS,
)


def _next_word(args: list[str]) -> tuple[str, list[str]]:
    """The next subcommand word and the arguments without it. Both CLIs look past the options
    before a subcommand, and take the word after an option written without ``=`` as its value
    (``gh pr -R o/r merge 1`` runs ``merge``)."""
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            break
        if not token.startswith("-") or token == "-":
            return token, args[:index] + args[index + 1 :]
        switch = token in ("--help", "-h", "--version") or "=" in token
        index += 1 if switch or (not token.startswith("--") and len(token) > 2) else 2
    return "", args


def forge_words(cli: ForgeCli, args: list[str]) -> tuple[list[str], list[str]]:
    """The noun and the verbs of a gh or glab call with aliases resolved, and the rest of its
    arguments. A verb that is itself a noun (``repo deploy-key add``) is followed down."""
    noun, rest = _next_word(args)
    if not noun:
        return [], rest
    if cli.name == "gh" and noun == "co":
        return ["pr", "checkout"], rest
    words = [cli.noun_aliases.get(noun, noun)]
    if words == ["api"]:
        return words, rest
    while len(words) == 1 or " ".join(words) in cli.write:
        word, after = _next_word(rest)
        if not word:
            break
        path = " ".join(words)
        word = cli.verb_aliases.get(f"{path} {word}", cli.verb_aliases.get(word, word))
        known = word in cli.write.get(path, ()) or f"{path} {word}" in cli.write
        if len(words) > 1 and not known and word not in cli.read and _writes(cli, words):
            break  # the operand of a verb that also has verbs of its own: glab mr note 12
        words.append(word)
        rest = after
    return words, rest


def _writes(cli: ForgeCli, words: list[str]) -> bool:
    return len(words) > 1 and words[-1] in cli.write.get(" ".join(words[:-1]), ())


# A REST path that opens, reviews or merges a pull or merge request.
API_REQUEST_RE = re.compile(r"/(?:pulls|merge_requests)(?:/(\d+)(?:/(merge|reviews|approve))?)?/?$")


def _classify_api(facts: Facts, cli: str, args: list[str]) -> None:
    method, endpoint = "", ""
    texts: list[str] = []
    files: list[str] = []
    fields = False
    for name, value in _options(args, API_VALUE_OPTIONS):
        if name in ("-X", "--method"):
            method = value.upper()
        elif name == "--input":
            fields = True
            files.append(value)
        elif name in API_FIELD_OPTIONS:
            fields = True
            body = value.split("=", 1)[1] if "=" in value else value
            if body.startswith("@") and name not in ("-f", "--raw-field"):
                files.append(body[1:].partition(";")[0])
            else:
                texts.append(body)
        elif not name and not endpoint:
            endpoint = value
    method = method or ("POST" if fields else "GET")
    if method in ("GET", "HEAD"):
        return
    facts.post = True
    facts.post_reason = f"{cli} api {method}"
    facts.texts += [t for t in texts if t]
    for name in files:
        _text_file(facts, name)
    if endpoint == "graphql":
        if any(GRAPHQL_MERGE_RE.search(t) for t in texts):
            facts.pr_act, facts.pr_target = "merge", "(not named)"
        return
    match = API_REQUEST_RE.search(endpoint.partition("?")[0])
    if match:
        number, act = match.group(1), match.group(2)
        if number and act:
            facts.pr_act = "merge" if act == "merge" else "review"
            facts.pr_target = number
        elif not number and method == "POST":
            facts.pr_act = "open"
            for text in args:
                key, eq, value = text.partition("=")
                if eq and key.lstrip("-fF") in ("head", "source_branch"):
                    facts.pr_head = value.split(":")[-1]


GRAPHQL_MERGE_RE = re.compile(r"mergePullRequest|enablePullRequestAutoMerge|mergeRequestAccept")


def _classify_gh(facts: Facts, args: list[str]) -> None:
    _classify_forge(facts, GH, args)


def _classify_glab(facts: Facts, args: list[str]) -> None:
    _classify_forge(facts, GLAB, args)


def _classify_forge(facts: Facts, cli: ForgeCli, args: list[str]) -> None:
    facts.kind = cli.name
    words, rest = forge_words(cli, args)
    if not words or words[0] == "help":
        return
    if words[0] == "api":
        _classify_api(facts, cli.name, rest)
        return
    named = " ".join(words)
    if words[0] == cli.pr_noun:
        act = cli.pr_acts.get(" ".join(words[1:]))
        if act:
            _pr_facts(facts, act, cli.name, words[1], rest)
    if _writes(cli, words):
        facts.post = True
        facts.post_reason = f"{cli.name} {named}"
        _collect_text_options(facts, rest, cli.text_options, cli.text_file_options)
    elif words[0] in cli.read_nouns or "--help" in rest or credential_command([cli.name, *args]):
        return
    elif len(words) == 1:
        known = words[0] in cli.nouns or any(k.split()[0] == words[0] for k in cli.write)
        facts.unrecognized_verb = not known
    else:
        facts.unrecognized_verb = words[-1] not in cli.read
    if facts.unrecognized_verb:
        facts.post_reason = f"{cli.name} {named}"


# Subcommands that write a credential to their output (SECRET-2). A status or a config read
# counts only with the flag or the key that shows the token.
CREDENTIAL_VERBS = {
    "gh auth token",
    "gh auth git-credential",
    "glab auth git-credential",
    "glab artifact-central get-token",
    "glab cluster agent get-token",
    "glab deploy-token create",
    "glab runner-controller token create",
    "glab runner-controller token rotate",
    "glab service-account token create",
    "glab service-account token rotate",
    "glab token create",
    "glab token rotate",
    "glab variable export",
}
CREDENTIAL_CALLS = {
    "git": ("credential fill",),
    "gcloud": ("print-access-token", "print-identity-token"),
    "az": ("account get-access-token",),
    "aws": ("configure export-credentials",),
    "kubectl": ("config view",),
}


def credential_command(rest: list[str]) -> str:
    """Why a CLI call writes a credential to its output (SECRET-2), or an empty string."""
    if not rest or "--help" in rest or "-h" in rest:
        return ""
    program, args = _basename(rest[0]), rest[1:]
    if program in ("gh", "glab"):
        words, after = forge_words(GH if program == "gh" else GLAB, args)
        named = " ".join([program, *words])
        if named.endswith(" auth status"):
            shown = any(name in ("-t", "--show-token") for name, _ in _options(after, set()))
        elif named in ("glab config get", "glab variable get"):
            operands = [v for n, v in _options(after, {"-R", "--repo", "--host"}) if not n]
            shown = any(secret_variable(v) for v in operands)
        else:
            shown = named in CREDENTIAL_VERBS
    else:
        joined = " ".join(a for a in args if not a.startswith("-"))
        named = next(
            (c for c in CREDENTIAL_CALLS.get(program, ()) if f" {c} " in f" {joined} "), ""
        )
        shown = bool(named) and (program != "kubectl" or "--raw" in args)
        named = f"{program} {named}"
    return f"{named} prints a credential" if shown else ""


# Programs that show what they read, so a credential piped into one still reaches the transcript.
PIPE_PRINTERS = SECRET_PRINTERS | {"cat", "tee", "head", "tail", "less", "more", "base64", "xxd"}


def credential_print(raw: str, depth: int = 0) -> str:
    """Why a command line shows a credential a CLI prints (SECRET-2). A credential that goes
    into a variable, a file, an argument or another program (``TOKEN=$(gh auth token)``,
    ``gh auth token | docker login --password-stdin``) is used, not shown."""
    if depth > MAX_SHELL_DEPTH or not CREDENTIAL_CLI_RE.search(raw):
        return ""
    text, _ = split_heredocs(raw)
    bodies: list[str] = []
    tokens = tokenize(_mark_newlines(mask_substitutions(text, bodies)))
    commands: list[tuple[list[str], str]] = [([], "")]
    for token in tokens:
        if token in OPERATORS:
            commands[-1] = (commands[-1][0], token)
            commands.append(([], ""))
        else:
            commands[-1][0].append(token)
    for index, (words, operator) in enumerate(commands):
        inner = shell_inner(words)
        if inner is not None:
            why = credential_print(inner, depth + 1)
        else:
            why = credential_command(_strip_wrappers(_strip_redirections(words)))
        if not why or any(t in (">", ">>", ">|", "&>", "&>>") for t in words):
            continue
        if operator in ("|", "|&"):
            reader = _strip_wrappers(_strip_redirections(commands[index + 1][0]))
            if reader and _basename(reader[0]) not in PIPE_PRINTERS:
                continue
        return why
    for words, operator in commands:
        if (
            _basename((_strip_wrappers(words) or [""])[0]) not in ("echo", "printf")
            or any(t in (">", ">>", ">|") for t in words)
            or operator in ("|", "|&")
        ):
            continue
        for index in re.findall(SUBST_PLACEHOLDER + r"(\d+)_", " ".join(words)):
            why = credential_print(bodies[int(index)], depth + 1)
            if why:
                return why
    return ""


CREDENTIAL_CLI_RE = re.compile(r"\b(?:gh|glab|git|gcloud|az|aws|kubectl)\b")


MAX_TEXT_FILE_BYTES = 1_000_000


def carried_text(parsed: Parsed, cwd: Path | None) -> str:
    """Every piece of change text the command carries: inline messages, referenced files that
    already exist, heredoc bodies, and the raw command when a message comes from stdin."""
    pieces: list[str] = []
    stdin_used = False
    file_missing = False
    for facts in parsed.commands:
        if not facts.carries_text:
            continue
        for piece in facts.texts:
            pieces.append(piece)
            if "\\n" in piece:
                pieces.append(piece.replace("\\n", "\n"))
            if SUBSTITUTION_RE.search(piece):
                facts.text_by_substitution = True
        if facts.text_from_stdin:
            stdin_used = True
        for name in facts.text_files:
            path = Path(name)
            base = facts.workdir or cwd
            if not path.is_absolute() and base is not None:
                path = base / path
            try:
                if path.is_file() and path.stat().st_size <= MAX_TEXT_FILE_BYTES:
                    pieces.append(path.read_text(encoding="utf-8", errors="replace"))
                    continue
            except OSError:
                pass
            facts.text_file_missing = True  # written by this command, or absent: scan the raw text
            file_missing = True
    if parsed.heredocs and (stdin_used or any(f.carries_text for f in parsed.commands)):
        pieces.extend(parsed.heredocs)
    if stdin_used or file_missing:
        pieces.append(parsed.raw)
        if "\\n" in parsed.raw:
            pieces.append(parsed.raw.replace("\\n", "\n"))
    return "\n".join(pieces)


# An MCP tool call reaches the hook as tool_name mcp__<server>__<tool> with its arguments as a
# JSON object. A forge tool is named for the forge in its server or its own name;
# posting.mcp_servers adds more servers. The verb is read from the tool's name, the way the gh
# and glab tables read a subcommand (ASK-3, ATTR-1).
FORGE_MCP_SERVER_RE = re.compile(r"github|gitlab|gitea|forgejo|bitbucket|codeberg", re.IGNORECASE)
_MCP_READS = (
    "get list search read view fetch download show describe find query whoami check diff compare"
)
_MCP_WRITES = (
    "create update delete merge add push fork close reopen submit request assign unassign remove"
    " resolve unresolve enable disable set edit comment post publish reply approve unapprove"
    " dismiss lock unlock label run rerun trigger cancel transfer archive star unstar mark upload"
    " write rename move revert sync retry invite save accept apply link unlink attach start send"
    " manage protect unprotect play stop dispatch hide unhide put patch change reset"
)
MCP_READ_VERBS = set(_MCP_READS.split())
MCP_WRITE_VERBS = set(_MCP_WRITES.split())
# Write verbs that are also nouns: "label_read" reads a label.
MCP_NOUN_VERBS = {"label", "comment", "run", "request", "trigger", "star", "post", "link"}
# A read verb first, one of these last: "check_run_create" writes.
MCP_LAST_WRITES = {"create", "update", "delete", "merge", "remove", "write"}
# Tools that take the operation's name and its arguments as arguments.
MCP_DISPATCHERS = {"execute_read", "execute_write", "execute_destructive"}
# Arguments that hold change text: a title, a body, a commit message, a comment. File content is
# not change text: only its key shapes are scanned (SECRET-1).
MCP_TEXT_KEYS = {
    "title",
    "body",
    "message",
    "commit_message",
    "commit_title",
    "commitmessage",
    "committitle",
    "squash_commit_message",
    "description",
    "notes",
    "comment",
    "text",
    "release_notes",
    "summary",
    "verdict",
}
MCP_PR_KEYS = (
    "pullNumber",
    "pull_number",
    "pullRequestNumber",
    "pullRequestId",
    "pull_request_id",
    "pr_number",
    "number",
    "merge_request_iid",
    "mergeRequestIid",
    "mr_iid",
    "iid",
    "index",
)
MCP_HEAD_KEYS = ("head", "source_branch", "sourceBranch", "branch")
MCP_BRANCH_KEYS = ("branch", "branch_name", "branchName", "name", "ref")
MCP_PATH_KEYS = {"path", "file_path", "filepath", "new_path", "previous_path"}
MCP_CONTENT_KEYS = {"content", "action", "new_str"}


@dataclass
class McpCall:
    """What the guard needs from one MCP tool call."""

    server: str
    tool: str
    forge: bool = False
    write: bool = False
    unrecognized: bool = False
    texts: list[str] = field(default_factory=list)
    strings: list[str] = field(default_factory=list)  # every string argument
    files: list[str] = field(default_factory=list)  # repository files the call writes
    deletes: list[str] = field(default_factory=list)  # branches the call deletes
    pr: int | None = None
    head: str = ""
    opens: bool = False
    merges: bool = False
    reviews: bool = False

    @property
    def name(self) -> str:
        return f"{self.server} {self.tool}"


def split_mcp_name(tool_name: str) -> tuple[str, str] | None:
    """(server, tool) for an MCP tool name, or None for any other tool."""
    if not tool_name.startswith("mcp__"):
        return None
    server, sep, tool = tool_name[5:].partition("__")
    if not sep or not server or not tool:
        return None
    return server, tool


def _mcp_words(name: str) -> list[str]:
    """A tool's name as lower-case words, without the forge's own name, and with a merge or
    pull request as one word, so "merge" is only ever a verb."""
    snake = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()
    snake = re.sub(r"[^a-z0-9]+", "_", snake)
    snake = re.sub(r"(?:merge|pull)_request", "mr", snake)
    return [w for w in snake.split("_") if w and not FORGE_MCP_SERVER_RE.fullmatch(w)]


def _mcp_walk(value: object, call: McpCall, key: str = "", parent: str = "") -> None:
    if isinstance(value, str):
        call.strings.append(value)
        low = key.lower()
        text = low in MCP_TEXT_KEYS or (low == "new_str" and "description" in parent)
        if (text or (low == "query" and "mutation" in value)) and value.strip():
            call.texts.append(value)
    elif isinstance(value, dict):
        writes = any(str(name).lower() in MCP_CONTENT_KEYS for name in value)
        for name, item in value.items():
            if writes and str(name).lower() in MCP_PATH_KEYS and isinstance(item, str):
                call.files.append(item)
            _mcp_walk(item, call, str(name), key)
    elif isinstance(value, list):
        for item in value:
            _mcp_walk(item, call, key, parent)


def _mcp_number(arguments: dict) -> int | None:
    for key in MCP_PR_KEYS:
        value = arguments.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and value > 0:
            return value
        if isinstance(value, str) and value.isdecimal() and int(value) > 0:
            return int(value)
    url = arguments.get("url")
    match = PR_URL_RE.search(url) if isinstance(url, str) else None
    return int(match.group(1)) if match else None


def _mcp_reads(words: list[str], method: str, arguments: dict) -> bool:
    first, last = words[0], words[-1]
    if first in MCP_READ_VERBS:
        return last not in MCP_LAST_WRITES
    if last in ("read", "get", "list", "search"):
        return first in MCP_NOUN_VERBS or first not in MCP_WRITE_VERBS
    if first in MCP_WRITE_VERBS or last in MCP_WRITE_VERBS:
        return False
    if last == "graphql":
        query = arguments.get("query")
        return isinstance(query, str) and "mutation" not in query
    return method.split("_")[0] in MCP_READ_VERBS


def parse_mcp(
    tool_name: str, arguments: object, extra_servers: Iterable[str] = ()
) -> McpCall | None:
    """The forge facts of an MCP tool call, or None when the tool is not an MCP tool."""
    parts = split_mcp_name(tool_name)
    if parts is None:
        return None
    server, tool = parts
    call = McpCall(server=server, tool=tool)
    args = arguments if isinstance(arguments, dict) else {}
    dispatcher = "_".join(_mcp_words(tool))
    operation = args.get("name")
    if dispatcher in MCP_DISPATCHERS and isinstance(operation, str):
        call.tool = tool = operation
        inner = args.get("inputs")
        args = inner if isinstance(inner, dict) else args
    call.forge = bool(
        FORGE_MCP_SERVER_RE.search(server) or FORGE_MCP_SERVER_RE.search(tool)
    ) or any(re.search(p, server, re.IGNORECASE) for p in extra_servers)
    if not call.forge:
        return call
    method = args.get("method")
    method = method.lower() if isinstance(method, str) else ""
    words = _mcp_words(tool) or [tool.lower()]
    if dispatcher == "execute_read" or _mcp_reads(words, method, args):
        return call
    call.write = words[0] in MCP_WRITE_VERBS or words[-1] in MCP_WRITE_VERBS
    call.write = call.write or dispatcher in MCP_DISPATCHERS
    call.unrecognized = not call.write
    _mcp_walk(args, call)
    if "file" in words or "files" in words:
        call.files += [v for k, v in args.items() if k in MCP_PATH_KEYS and isinstance(v, str)]
    if "branch" in words and (words[0] in ("delete", "remove") or method == "delete"):
        named = next((args[k] for k in MCP_BRANCH_KEYS if isinstance(args.get(k), str)), "")
        if named:
            call.deletes.append(named[11:] if named.startswith("refs/heads/") else named)
    _mcp_request_act(call, words, method, args)
    return call


def _mcp_request_act(call: McpCall, words: list[str], method: str, args: dict) -> None:
    """Whether the call opens, reviews or merges a pull or merge request (REVIEW-13). Only a
    call that submits a verdict is a review: asking for a reviewer, resolving a thread and
    deleting a review are not."""
    call.pr = _mcp_number(args)
    if words[-1] == "graphql":
        call.merges = any(GRAPHQL_MERGE_RE.search(t) for t in call.texts)
        return
    if "mr" not in words and "pr" not in words:
        return
    first, last = words[0], words[-1]
    stopped = {"disable", "cancel"} & {first, method}
    if first in ("merge", "accept") or ("merge" in (last, method) and not stopped):
        call.merges = True
    elif "review" in words or first == "approve" or method == "approve":
        verb = method or first
        call.reviews = (
            verb in ("approve", "create", "submit", "submit_pending", "save", "add")
            and "comment" not in words
            and not (verb == "create" and "pending" in words)
        )
    elif set(words) <= {"create", "open", "new", "save", "write", "mr", "pr", "repo", "draft"}:
        saves = first == "save" and call.pr is None
        call.opens = saves or first in ("create", "open") or method == "create"
        if call.opens:
            heads = (args[k] for k in MCP_HEAD_KEYS if isinstance(args.get(k), str) and args[k])
            call.head = next(heads, "").split(":")[-1]


# Tools of servers that are no forge but do what the Bash and file tools do, by exact name.
MCP_SHELL_TOOLS = {"start_process", "execute_command", "run_command", "bash", "shell", "exec"}
MCP_FILE_READERS = {"read_file", "read_text_file", "read_multiple_files"}
MCP_FILE_WRITERS = {"write_file", "edit_file", "append_file", "create_file", "delete_file"}
MCP_FILE_MOVERS = {"move_file", "copy_file"}
MCP_GIT_TOOLS = {"git_add", "git_commit", "git_push"}
MCP_GIT_FLAGS = {
    "all": "--all",
    "amend": "--amend",
    "force": "--force",
    "forceWithLease": "--force-with-lease",
    "force_with_lease": "--force-with-lease",
    "noVerify": "--no-verify",
    "no_verify": "--no-verify",
    "tags": "--tags",
    "delete": "--delete",
}


def _mcp_tool(tool: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", tool).lower().replace("-", "_")


def _strings(arguments: dict, *keys: str) -> list[str]:
    out: list[str] = []
    for key in keys:
        value = arguments.get(key)
        items = value if isinstance(value, list) else [value]
        out += [item for item in items if isinstance(item, str) and item]
    return out


def mcp_command(tool: str, arguments: object) -> str:
    """The shell command an MCP tool of a server that is no forge runs, or an empty string: the
    command string of a shell tool, or the git call a git tool stands for."""
    if not isinstance(arguments, dict):
        return ""
    name = _mcp_tool(tool)
    if name in MCP_SHELL_TOOLS:
        command = arguments.get("command")
        return command if isinstance(command, str) else ""
    if name not in MCP_GIT_TOOLS:
        return ""
    words = ["git"]
    for where in _strings(arguments, "repo_path", "path")[:1]:
        words += ["-C", where]
    words.append(name[4:])
    words += [flag for key, flag in MCP_GIT_FLAGS.items() if arguments.get(key) is True]
    if name == "git_commit":
        for message in _strings(arguments, "message"):
            words += ["-m", message]
    elif name == "git_add":
        words += ["--", *_strings(arguments, "files")]
    else:
        remote = _strings(arguments, "remote")[:1]
        branch = _strings(arguments, "branch")[:1]
        words += (remote or ["origin"]) + branch if branch else remote
    return " ".join(shlex.quote(w) for w in words)


def mcp_files(tool: str, arguments: object) -> tuple[list[str], list[str]]:
    """The files an MCP file tool of a server that is no forge reads and writes."""
    if not isinstance(arguments, dict):
        return [], []
    name = _mcp_tool(tool)
    paths = _strings(arguments, "path", "paths", "file_path", "relative_path")
    if name in MCP_FILE_READERS:
        return paths, []
    if name in MCP_FILE_WRITERS:
        return [], paths
    if name in MCP_FILE_MOVERS:
        source = _strings(arguments, "source")
        target = _strings(arguments, "destination")
        return source, target + (source if name == "move_file" else [])
    return [], []


PR_URL_RE = re.compile(r"/(?:pull|pulls|merge_requests)/(\d+)\b")


def pr_number(target: str) -> int | None:
    """The request number a gh or glab argument or a tool's output names: a number, a URL, or
    !12 for GitLab; None for a branch name."""
    value = target.strip().lstrip("#!")
    if value.isdecimal() and int(value) > 0:
        return int(value)
    match = PR_URL_RE.search(target)
    return int(match.group(1)) if match else None
