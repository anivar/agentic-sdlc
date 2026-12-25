---
name: setup-conventions
description: >
  One-time repository setup for the agentic-sdlc skills: explore what the repository already
  has, confirm the choices with the decider, then write one "Rules that bind" block into
  AGENTS.md with an @AGENTS.md line in CLAUDE.md, docs/agents/tracker.md and
  docs/agents/conventions.md, and .agentic-sdlc.json with the hook settings, and prepare the
  forge's check (the reusable workflow and the ruleset on GitHub, the CI job on GitLab) as a
  pull request. Run once per repository, by the person who owns it.
license: MIT
disable-model-invocation: true
argument-hint: "[repository root]"
compatibility: Any git repository; GitHub gets the workflow and the ruleset, GitLab the CI job, any other forge the git hooks. Claude Code and Codex both read the rules block. The tracker section records GitHub, GitLab, local markdown or another tracker.
metadata:
  author: Anivar Aravind
  author_url: https://anivar.net
  version: 2.3.0
  tags: setup, conventions, agents-md, tracker, configuration
  derived_from: setup-matt-pocock-skills (mattpocock/skills, MIT) for the explore-confirm-write shape and the tracker templates; the configuration, workflow and ruleset steps are the author's own
  rules: SETUP-1 SETUP-2 SETUP-3 ASK-1 ASK-2 ASK-3 AGENT-1 DECIDE-5 EVID-8 GUARD-2 REVIEW-14 REVIEW-15
---

# Set up conventions

A prompt-driven setup, not a script. Explore, present what was found, confirm, then write.
Each commit, push and import is decided on its own (ASK-1, ASK-2, ASK-3). In agent mode, the
default, the agent decides and the decision record keeps the rule (AGENT-1); in confirm mode each
waits for the decider's go-ahead. Setup itself confirms its choices with the decider before it
writes (step 2), in either mode.

## 1. Explore

Read what exists; assume nothing (EVID-8):

- `git remote -v`: which forge, which repository.
- `AGENTS.md` and `CLAUDE.md` at the root: which exists, where a "Rules that bind" block is
  already, and whether `CLAUDE.md` already imports `@AGENTS.md`.
- `docs/agents/`, `.agentic-sdlc.json`, `GLOSSARY.md`, `docs/adr/`, `.scratch/`.
- `.github/workflows/`: an existing CI gate the ruleset should require.
- Rulesets and branch protection already applied (`gh ruleset list` on GitHub; the protected
  branches of the project on GitLab).
- Monorepo signals: a workspace file, several packages with their own source.

## 2. Present and confirm

Lead each section with the recommended answer so the decider can accept it in a word.

- **Tracker**: GitHub issues when the remote is GitHub; GitLab when it is GitLab; local markdown
  under `.scratch/` for a repository without a remote; "other" recorded as a paragraph. Labels
  default to `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`.
- **Protected branches**: `main` plus any release branch.
- **Attribution mode**: `patterns` (the default) or `strict`.
- **Decision records**: `docs/adr/` in the repository, or a private path the repository's
  `docs/agents/conventions.md` names.
- **Mechanisms**: the reusable workflow as a required check, and the ruleset import.
- **Release-age window**: seven days, in the package manager the repository uses (`min-release-age`
  in npm, `minimumReleaseAge` in pnpm and Bun, `exclude-newer` in uv) and as `cooldown` in
  `.github/dependabot.yml`, whose security updates are exempt (REVIEW-15).
- **Session**: run the writes in a session started with `AGENTIC_SDLC_MODE=confirm`. In agent
  mode the guard refuses an agent's write to `.agentic-sdlc.json` (GUARD-2), so step 4 would
  stop there.

## 3. Write

In this order, each shown before it is written and each path checked first (DECIDE-5):

1. The "Rules that bind" block into `AGENTS.md`, in place if a block is already there
   (SETUP-1), because Codex and most agents read `AGENTS.md`. Template: `assets/AGENTS-block.md`
   beside this skill. Claude Code reads `CLAUDE.md`, so a `CLAUDE.md` gets one `@AGENTS.md` line
   and never a second copy of the block. A block found only in `CLAUDE.md` moves to `AGENTS.md`
   when the decider says yes; until then it stays and the import is not added.
2. `docs/agents/tracker.md` (SETUP-2) from `assets/docs-agents/tracker.md`.
3. `docs/agents/conventions.md` from `assets/docs-agents/conventions.md`.
4. `.agentic-sdlc.json` from `assets/agentic-sdlc.json`, with the confirmed branches and
   mode. `agentic-sdlc validate` passes on it.
5. If the tracker is local markdown: `.scratch/` in `.gitignore`.
6. On GitHub: a workflow file that calls `anivar/agentic-sdlc/.github/workflows/conventions.yml`
   at a pinned tag or commit sha, and the import command for `rulesets/main-protected.json` with the required
   check names adjusted to this repository's gate. On GitLab: the job from `assets/gitlab-ci.yml`
   in `.gitlab-ci.yml`. Elsewhere: the native git hooks (`agentic-sdlc hooks install`).
   Every install line the setup writes down names a tag or a sha: `uvx --from
   git+https://github.com/anivar/agentic-sdlc@<tag>`, `npx skills add <owner>/<repo>#<tag>`. The
   skills CLI reads `#`; before 1.11.0 it ignored an `@<sha>` or `@<tag>` and installed the newest
   commit (REVIEW-14).

All of it lands as one reviewed pull request (SETUP-3). The ruleset import is run by the
decider after the merge, since it changes the forge's settings.

## 4. Done

Say which skills now read from these files, and that re-running the setup is only needed to
switch trackers or change the mode. Editing `docs/agents/*.md` and `.agentic-sdlc.json` by hand
is the normal path afterwards. An edit to `.agentic-sdlc.json`, a git hook, `.claude/settings.json`, `.mcp.json`
or `.pre-commit-config.yaml` changes what the guard does, so it is described and agreed before it
is written (GUARD-2).

## Companion skills

| Need | Skill |
|---|---|
| The tickets the tracker file enables | cut-tickets |
| The records the conventions file points at | decision-records |
| Landing the setup pull request | thin-slices |
