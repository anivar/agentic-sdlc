## Rules that bind

This repository runs with the agentic-sdlc skills and hook (https://github.com/anivar/agentic-sdlc).
The rule ids below are stable and defined in that repository's `rules/registry.json`.

- Each commit, push and post is decided on its own (ASK-1, ASK-2, ASK-3). In agent mode, the
  default, the agent decides, nothing waits on a person, and the decision record keeps the rule
  (AGENT-1). A secret-file read or print, an edit of the guard's configuration and a production
  write (PROD-1) are refused in agent mode; a person does them, or starts a session with
  `AGENTIC_SDLC_MODE=confirm` to be asked. A plain push to a protected branch is stopped by the
  branch ruleset, not by the guard.
  With `"mode": "confirm"` in `.agentic-sdlc.json`, each waits for a person's go-ahead and a
  draft is shown in the conversation first.
- Stage by path; never `git add -A` (STAGE-1). No force push to a protected branch (PUSH-1).
- No tool attribution in commits, pull requests or issues (ATTR-1). The signer is the operator
  of record for the change.
- No key-shaped literals anywhere, not in tests, fixtures or samples (SECRET-1). Never print a
  secret (SECRET-2).
- Commits are gated on exit codes (TEST-5). One pull request per plan step, complete or not at
  all (SLICE-1, SLICE-2).
- A check that could not run is reported as not run, with the reason, never as a pass (TEST-8,
  CLOUD-2). A cloud session first says whether these rules, the skills and the guard loaded
  (CLOUD-1).
- Every factual claim carries Verified, Measured, Inferred or Planned (EVID-1).
- Before exploring an area, read `GLOSSARY.md` and the records under `docs/adr/` that touch it;
  output that contradicts a record says so (DECIDE-6).

Where things live: tickets and labels in `docs/agents/tracker.md`; decision records, glossary
and voice settings in `docs/agents/conventions.md`; hook settings in `.agentic-sdlc.json`.
