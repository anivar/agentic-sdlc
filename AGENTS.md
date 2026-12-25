# agentic-sdlc: rules that bind

For agents working in or on this repository. The skills under `skills/` are the product; this
file is about changing the product.

## How to work

- One plan step at a time. A change says which rule ids it touches.
- Commit only when `just check` exits 0: ruff, the test suite, `agentic-sdlc validate`,
  `agentic-sdlc check-skills`, `agentic-sdlc lint-voice`, `agentic-sdlc coverage --check` and
  `claude plugin validate --strict .` (TEST-5).
- Every commit, push and post waits for its own go-ahead (ASK-1, ASK-2, ASK-3). Stage by path
  (STAGE-1). No tool attribution in commit or pull request text (ATTR-1). Never `--no-verify`
  (GUARD-1).

## Rules

1. `rules/registry.json` is the single source of rules. A new rule gets the next id in its
   prefix, a statement with an RFC 2119 word, a mechanism list, an owner skill and `since`. An
   id is never reused or renumbered; a retired rule is marked deprecated with `replaced_by`.
2. Every rule with `hook` in its mechanisms carries `examples` in the registry, which
   `tests/test_operability.py` runs through the guard, and a case in `tests/test_hook.py` or
   `tests/test_operability.py` when it changes the hook contract.
3. The hook stays standard-library Python that runs on 3.9. No dependency is added to the
   runtime path. `tests/` run on 3.9 and 3.14 in CI and on the stock macOS interpreter.
4. `command.py` parses; `guard.py` decides; `text.py` matches; `hook.py` and `cli.py` adapt;
   `runs.py` launches and supervises runs and decides nothing; `native.py` renders refusals the
   guard already makes in each agent's own policy format and decides nothing; `gitcall.py` makes
   every git read the guard needs, with a repository's own programs switched off. A new mechanism
   goes into the first three modules, not into the adapters, the launcher or the export.
5. `docs/coverage.md` is generated. Run `agentic-sdlc coverage` after a registry change; CI
   fails when it is stale.
6. Every `skills/*/SKILL.md` cites existing rule ids, lists in `metadata.rules` exactly the ids its
   body cites, and has a license line. Its frontmatter follows the Agent Skills specification:
   `name` equals its folder and uses lowercase letters, digits and single hyphens, with no hyphen
   at either end; the description is 1 to 1024 characters; `compatibility`, when present, is 1 to
   500; `metadata` maps strings to strings; and no key falls outside the specification except the
   plugin keys `argument-hint` and `disable-model-invocation`. SKILL.md stays under 500 lines, a
   reference over 100 lines carries a contents list, and an example that holds a fenced block
   opens with a longer fence than the block it holds. A skill rewritten from another carries a
   `NOTICE` with the source's copyright line. `check-skills` enforces all of this rule except the
   `NOTICE`.
7. The repository tree carries no attribution patterns and no key-shaped literals;
   `check-skills` scans for both. It also refuses any token the maintainer lists in
   `AGENTIC_SDLC_FORBIDDEN` (CI) or `.agentic-sdlc-forbidden.txt` (local, gitignored).
8. Text in `README.md`, `docs/` and `skills/` passes `lint-voice --fail-on fail`.
   A line that must quote a banned word carries `voice-lint: skip` in an HTML comment.
9. Actions in workflows are pinned by commit sha with `persist-credentials: false`, and every
   workflow declares `permissions`.
10. A tag-triggered workflow, when one is added, carries `if: github.event.created` so a moved
    tag cannot run it again.
