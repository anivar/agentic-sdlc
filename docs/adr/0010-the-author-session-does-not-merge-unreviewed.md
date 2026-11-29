# The author's session does not merge its own change unreviewed

Status: proposed · Date: 2026-11-29 · Decides: the maintainer · Extends: [ADR 0008](0008-the-agent-decides-and-the-guard-records.md), [ADR 0009](0009-agent-mode-never-asks.md)

This adds a refusal to agent mode, behind a setting that is off by default. With
`review.separate_sessions` on, a merge is refused until a session other than the one that opened
the pull request has recorded a review of it (REVIEW-13). Nothing changes for a repository that
does not set it, or in confirm mode, where a person answers the merge.

## Context

In agent mode the agent decides its own commits, pushes and posts, a merge included (ASK-3 with
AGENT-1). The same session can therefore write a change, open the pull request and merge it
with no second reader. REVIEW-11 asks for a fresh-context reader of a draft, and `review-change`
asks for an adversarial read of one's own work, but both are instructions: a session that
skips them still merges. Separation of duties is the control a team relies on for people, and the
hook already sees every merge (`gh pr merge`, `glab mr merge`, a forge MCP merge tool) and
receives a session id with each call.

Every agent session in a repository usually acts through one forge account, so a forge
approval cannot tell two sessions apart: GitHub refuses an approval of a pull request by its own
author. The record of who reviewed has to live where the sessions are, in the clone.

## Decision

- `review.separate_sessions` in `.agentic-sdlc.json`, `false` by default.
- With it on, after a call ran (PostToolUse), the hook appends to
  `<git common dir>/agentic-sdlc/reviews.jsonl` the session that opened a pull or merge request
  (`gh pr create`, `glab mr create`, a forge MCP create tool; the number is read from the URL in
  the tool's output) and the session that reviewed one (`gh pr review`, `glab mr approve`,
  `glab mr note`, a forge MCP review tool). An entry holds the act, the number or branch, the
  session id and the time.
- In agent mode, a merge is refused (REVIEW-13) unless the file holds a review of that request
  from a session other than every session that opened it; when no session here opened it, from a
  session other than the one merging. A self-review does not count.
- A merge that names no number the file can resolve (a branch nobody opened here), or that arrives
  without a session id, is refused: the check cannot run, and a merge is the step it guards.
- Confirm mode is unchanged: the person who answers the ASK-3 prompt is the second reader.

## Alternatives

| Alternative | Why it lost |
|---|---|
| On by default | It refuses every agent-mode merge in a repository whose review happens outside the clone (a person on the forge, another machine); the operator turns it on where sessions share a clone |
| Require a forge approval (`reviewDecision: APPROVED`) | Agent sessions share one forge account, which cannot approve its own pull request; it also puts a network call in the hook |
| Track authorship by pushes instead of by the create | Any session may push a fix to a branch; the create names one author and its output carries the number |
| Keep it a skill rule | REVIEW-11 is one already; a session that skips it still merges |

## Failure modes

| Failure | Allowed impact | Mechanism | Test |
|---|---|---|---|
| The author merges with no other review | none: refused | `separate_sessions` in the guard | `tests/test_separate_sessions.py::test_the_author_cannot_merge_unreviewed` |
| The author reviews its own pull request and merges | none: a self-review does not count | reviewers minus authors | `test_a_self_review_does_not_count` |
| Sessions on different machines | the merge is refused until a session in this clone reviews, or a person merges on the forge | the file lives in the git common dir | stated in REVIEW-13's notes |
| A session forges another session's id | the check passes | none in the hook; the file is local state, like the decision record | the branch ruleset's required review, when the team sets one |
| The setting is off | merges run as in 2.1 | default `false` | `test_off_by_default_and_in_confirm_mode` |

## Consequences

- An unattended run that ends in a merge needs a second run to review first; the run report
  lists the refused merge as a held call.
- `reviews.jsonl` holds session ids and request numbers, never titles, bodies or command text.

Confirmation: `tests/test_separate_sessions.py` (10 cases) runs on every `just check`.
