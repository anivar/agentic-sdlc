---
name: cloud-sessions
description: >
  Work in a Claude Code cloud session, where the container starts from a fresh clone and nothing
  from a person's computer comes along. Covers how the rules, the skills and the guard get into
  the container, a check at the start of what loaded, gates the container cannot run reported as
  not run, and one ask that releases the work when a person's yes is needed.
  Triggers on: "cloud session", "Claude Code on the web", "cloud environment", "setup script",
  "why did the hook not run", "the plugin is not loaded", "works on my machine but not in the
  cloud", "gate not run", "make the cloud follow our rules".
license: MIT
compatibility: Claude Code cloud sessions and cloud threads in Anthropic-hosted environments, as documented in December 2026.
metadata:
  author: Anivar Aravind
  author_url: https://anivar.net
  version: 2.2.0
  tags: cloud, environment, setup, plugins, checks, unattended
  rules: CLOUD-1 CLOUD-2 CLOUD-3 TEST-8 SETUP-1 AGENT-1 ASK-1 ASK-2 HANDOFF-1 HANDOFF-5 SECRET-1 STAGE-1
---

# Cloud sessions

The container holds the clone, the environment's settings and what the claude.ai account carries.
It holds nothing from a laptop. A rule that lives only on the laptop is absent, and nothing
reports that.

## The rules

| Id | Rule | In practice |
|---|---|---|
| CLOUD-1 | A cloud session checks what it loaded | Before the first change: is the rules block in context, are the `agentic-sdlc:` skills listed, does the guard answer. Name what is missing in the first message, then follow the rules by hand. |
| CLOUD-2 | What the container cannot check is reported as not run | "Gate 7: not run, the term list is not in the container; CI runs it from a secret." Then read that CI result before calling the change done. An empty result is not a pass (TEST-8). |
| CLOUD-3 | The agent file says what a session decides alone | One line in `AGENTS.md`: may a session commit and push to its own branch. In agent mode the guard allows both and records them (AGENT-1); an agent file that says each one waits for a yes (ASK-1, ASK-2) still holds. Then finish everything else first and ask once, with the diff. |

## How the rules get into the container

| Part | Route | Reaches a cloud session | Reaches a cloud thread in a project |
|---|---|---|---|
| The rules block | `AGENTS.md` at the root, with an `@AGENTS.md` line in `CLAUDE.md` (SETUP-1), committed | yes | yes, for each repository of the project |
| Skills and guard | the plugin, turned on for the claude.ai account | yes | yes |
| Skills and guard | the plugin, installed by the environment's setup script | yes | yes, inferred from the documentation |
| Skills only | copied into the repository's `.claude/skills/` | yes | yes, with the exceptions the documentation lists |
| The marketplace named in the repository's `.claude/settings.json` | `extraKnownMarketplaces` | no | no |
| Hooks in the repository's `.claude/settings.json` | committed | only when the session started with that one repository | no |
| The plugin or hooks in `~/.claude/` on a computer | none | no | no |

Use the rules block always, because it needs no installation, and one of the two plugin routes
for the skills and the guard:

1. **Account.** At claude.ai/customize/plugins, add the marketplace `anivar/agentic-sdlc`, turn the
   plugin on, and start a new session. It covers every environment of that account.
2. **Setup script.** In the cloud environment's settings, for one environment:

   ```bash
   #!/bin/bash
   claude plugin install agentic-sdlc --marketplace anivar/agentic-sdlc ||
     echo "agentic-sdlc did not install; the session check will name it" >&2
   ```

   The script does not stop the session when the install fails, so the check below is what
   catches it. The environment keeps a snapshot of the result; a changed script takes effect in a
   new session.

Pick one. When two copies of a plugin are present, Claude Code leaves one out, and the one that
loads can be the older.

## The check at the start

1. The rules block: the ids (`ASK-1`, `STAGE-1`) are in the instructions already loaded. If not,
   read `AGENTS.md` at the root of each repository. No such file: say so, and propose one.
2. The skills: `agentic-sdlc:` names are in the skill list, or `claude plugin list` shows the
   plugin enabled.
3. The guard: `git add --dry-run -A` is refused with STAGE-1 when the hook is live, and only lists
   files when it is not. It stages nothing either way.
4. The repository's own gates: which of them need something the container lacks (CLOUD-2).

Say the result in one line: "Rules loaded; skills and guard not loaded; gate 7 cannot run here."

## Give the container what a gate needs

- A tool: the setup script installs it, at the version CI uses.
- A private input (a list of names, a licence): the environment supplies it, never a commit. When
  its text may not enter the container, CI is the place that runs the gate, and the agent file
  says so beside the gate.
- A device, a display or a paid runner: name the person's step and what a pass looks like. A
  build that compiles is not a run on the device.
- A secret goes in the environment's secret store, never in its variables or setup script, which
  everyone who uses the environment can read, and never in the repository (SECRET-1).

## Before the session ends

The container goes away. Push the working branch or say that nothing was pushed, and keep state a
later session needs in files on that branch (HANDOFF-1). A lesson worth keeping goes to the
repository's agent file or a record, not to the conversation (HANDOFF-5).

## Companion skills

| Need | Skill |
|---|---|
| Writing the rules block into a repository | setup-conventions |
| A run nobody watches | unattended-runs |
| State across sessions | session-handoff |
| Checks that cannot pass by accident | test-first |

## Sources

Claude Code documentation, read on 2026-12-25: "Configure cloud environments", "Settings in cloud
sessions", "Let Claude coordinate ongoing work with Projects" and "Plugin loading reference". The evidence for each rule is in
[`docs/research/2026-12-25-cloud-session-lessons.md`](https://github.com/anivar/agentic-sdlc/blob/main/docs/research/2026-12-25-cloud-session-lessons.md).
