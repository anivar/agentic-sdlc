# What did the delivery repositories teach that a cloud session needs?

Date: 2026-12-25 · Topic: cloud sessions · Calibration: see each finding

## Question

Which lessons in two delivery repositories are backed by a commit, a file or a review, are not yet
a rule here, and how does a Claude Code cloud session load them?

## Sources

Repositories A and B are private, so this document names neither. A short sha or a pull request
number identifies the evidence for a reader who has access, and tells no one else what is built.

| Source | Read | Where |
|---|---|---|
| Repository A, a database schema with its tests and pipelines | in part: agent instructions, CI workflow, decision records 0012, 0027, 0028 and 0030, all commit subjects on the default branch, 16 commit messages, the pull request descriptions except 1 to 3, 7 to 9 and the dependency bot's, all comments | private |
| Repository B, a shared business-rules kernel and its apps | in part: README, specification guide, CI workflow, the messages of its commits and open pull requests, the pull request descriptions, of which the longest were read in part | private |
| This repository | in part: registry, skills, decision record 0009, pull requests 15 and 16 (descriptions, changelog, README changes) | https://github.com/anivar/agentic-sdlc/pull/15, https://github.com/anivar/agentic-sdlc/pull/16 |
| Claude Code documentation | in part: the sections on what carries over, setup scripts, settings in cloud sessions, repository plugins and project threads | https://code.claude.com/docs/en/cloud-environments, https://code.claude.com/docs/en/settings, https://code.claude.com/docs/en/plugins/loading, https://code.claude.com/docs/en/claude-projects |

Neither private repository has a review or an inline review comment. The evidence is in commits, pull request
descriptions and seven pull request comments.

## Method

```bash
git log origin/main --format='%h %ad %s' --date=short
git show -s --format='%s%n%b' <sha>
gh api 'repos/<owner>/<repo>/pulls?state=all&per_page=100'
gh api 'repos/<owner>/<repo>/issues/comments?per_page=100'
gh api 'repos/<owner>/<repo>/commits/<head sha>/check-runs'
CLAUDE_CONFIG_DIR="$(mktemp -d)" claude plugin install agentic-sdlc --marketplace anivar/agentic-sdlc
```

A lesson was kept when a source shows the failure or the fix, and no rule in the registry or in
pull requests 15 and 16 already says it.

## Findings

"Reported" means the commit or pull request says so and the run was not repeated here.

| # | Finding | Evidence | Rule | Calibration |
|---|---|---|---|---|
| 1 | Gates passed when they could not check: a missing tool, an invalid pattern, a failed deploy | A `9e2364a` gives them exit 2 or 1; A `fb404c6` makes the CI step fail when its secret is unset | TEST-8 | Verified in the commit messages |
| 2 | A test written `IF a <> b` passes when either side is NULL. With the code that sets a value switched off, two tests named for that value still passed | A `9d5ae44`, 461 comparisons in 48 files changed to the null-safe form | TEST-9 | Reported |
| 3 | A suite that stopped at the first failure printed one failure where the same tree gives three | A `1f4f5e5` and the closed A pull request 10 | TEST-10 | Reported |
| 4 | Two guards could be bypassed by the caller they restrained. One kept its memo in a setting any client can write; the other could be made to run early, before the context changed | A pull requests 5 and 6, closed with the reproduced bypass; 29 and 30 replace them and replay the attack | TEST-11 | Reported |
| 5 | A hand-kept list of tables in a check accepted tables whose rows could still be changed or deleted; deriving the list from a naming convention found them | A `646c9d2` | TEST-12 | Reported |
| 6 | Parallel changes took the same decision record number. Two were renumbered to 0006 to avoid other collisions, and now collide with each other | B `b12e902`, `74ade16`, `c44773a`; the files added by B pull requests 5 and 8 | SLICE-9 | Verified in the file lists |
| 7 | Stacked pull requests ran no checks, because the workflow starts only for pull requests into the default branch | A `.github/workflows/suites.yml`; no check runs at the heads of A pull requests 12, 13, 14, 26, 27 and 30 | SLICE-10 | Verified |
| 8 | Two branches that each replaced one function in a new file merged with no conflict, and one rule was lost with no failing test | A decision record 0028, status proposed, from a probe | DESIGN-6 | Reported |
| 9 | Cloud sessions could not run one gate, because its private term list was not in the container. Each reported it as not run; on one change CI then failed on that gate | A pull requests 11 to 14 and 24 to 30; the comment on 24 | CLOUD-2 | Verified in the descriptions |
| 10 | A one-word fix was ready and waited for a yes, because the agent file asks for one for each commit and push | the comment on A pull request 24 | CLOUD-3 | Verified in the comment |
| 11 | One of the two repositories has no agent file at its root, so a session there starts with no project rules | B, `git ls-files` at `23549fc` | CLOUD-1 | Verified |
| 12 | A cloud session on 2026-12-25 with this repository attached had none of its skills in the skill list | the session that wrote this document | CLOUD-1 | Verified |
| 13 | A hosted cloud session does not add the marketplaces a repository's settings name, and a project's cloud threads run no hooks from those settings | Claude Code documentation, "What carries over from your setup" | CLOUD-1 | Verified in the documentation |
| 14 | The setup script's install command works in a cloud container: version 2.1.0, 13 skills, two hooks | the last command in Method | CLOUD-1 | Verified for the install; the load in a new session is inferred |

## Left out

| Lesson | Why |
|---|---|
| Rules in one registry with stable ids; mutation checks; gating on exit codes; a pull request closed because its change is already on the default branch | already rules here: the registry, REVIEW-4, TEST-5, REVIEW-6 |
| Checking out a SHA-256 git repository in CI (B `dd2918a`) | specific to one repository's object format |
| Fixed calendar dates that would make a test fail later (A pull request 24) | one case, not merged when read |
| Domain, schema and money rules | they belong to the product, not to the process |

## Open questions

| # | Question | Who can answer | By |
|---|---|---|---|
| 1 | Does a plugin installed by the setup script load its hook in a project's cloud thread? The check in `skills/cloud-sessions` answers it | the maintainer, in a new session | open |
| 2 | Should repository A's agent file let a cloud session commit and push to its own branch? | the owner of repository A | open |
