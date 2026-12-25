---
name: test-first
description: >
  Build and fix test-first at seams agreed in advance: write the failing test, write only enough
  code to pass it, take expected values from an independent source rather than from the code,
  mock only at system boundaries, gate every commit on exit codes, run suites one at a time
  against shared state, and enumerate the branches before repairing a failing test.
  Triggers on: "TDD", "test first", "red green", "write a failing test", "add tests",
  "integration test", "fix the test", "the test is flaky", "coverage", "what should we test".
license: MIT
compatibility: Any language with a test runner the repository already defines.
metadata:
  author: Anivar Aravind
  author_url: https://anivar.net
  version: 2.2.0
  tags: tdd, testing, seams, mocking, integration-tests
  derived_from: tdd (mattpocock/skills, MIT) for the seam-first loop, the pre-agreed seams, the independent source of expected values and the good-and-bad-tests catalogue; the gating, shared-state and repair rules (TEST-5 to TEST-7) are the author's own
  rules: TEST-1 TEST-2 TEST-3 TEST-4 TEST-5 TEST-6 TEST-7 TEST-8 TEST-9 TEST-10 TEST-11 TEST-12 REVIEW-4 DESIGN-2 EVID-5 SLICE-3 SLICE-4
---

# Test first

The loop is red then green. These rules make the loop produce tests worth keeping. Every
section applies on every cycle. Read the glossary first so test names use the project's words.

## The rules

| Id | Rule | In practice |
|---|---|---|
| TEST-1 | Seams agreed before tests | Write down the seams under test and confirm them with the decider. Each proposed seam gets one line on what it catches and what it misses. No test at an unconfirmed seam. |
| TEST-2 | Red before green | The failing test first, then only enough code to pass it. One seam, one test, one minimal implementation per cycle. No speculative features. A refactor is its own slice after green (SLICE-3), not part of the loop. |
| TEST-3 | Expected values from an independent source | A known-good literal, a worked example, the specification, with the derivation in the test. Never `expect(add(a, b)).toBe(a + b)`. A test that asserts only a range or a sign is the class that let wrong figures through a passing suite. |
| TEST-4 | Mock only at system boundaries | External services, time, randomness, the file system. Never the code under test, pure functions, value objects or internal collaborators. Inject boundaries; prefer one function per external operation over a generic fetcher. |
| TEST-5 | Gate on exit codes | `check && test` first; the commit follows on its own go-ahead, gated on the exit codes (`just check && git commit` once the yes is given). A check whose failure is printed and ignored gates nothing. After a pass on unchanged code, do not re-run for reassurance (SLICE-4). |
| TEST-6 | Suites one at a time against shared state | A number that moves between identical runs is a harness artefact (EVID-5). Run suites that share a database one at a time; compare named failures, not counts. |
| TEST-7 | Enumerate branches before repairing | List the branches the code takes before touching a failing test. A better-shaped test often beats a patched one. Confirm with the mutation check (REVIEW-4). |
| TEST-8 | A check that could not run is not a pass | Exit 1 for a finding, 2 for "could not check": no `jq`, an unset secret, an empty term list, a pattern that does not compile. A skipped CI job is not a passing one; make the required job fail on a missing input. |
| TEST-9 | A missing value fails its assertion | `IF a <> b THEN RAISE` does not raise when either side is NULL; write `IS DISTINCT FROM`. The same hole is a NaN comparison or a lookup that returns nothing. Switch off the code that sets the value: the test must fail. |
| TEST-10 | One run reports every failure | Record the failure, undo its side effects, go on. The runner fails on a recorded failure as well as on a non-zero exit, and a file that fails twice on purpose proves both are seen. In a cloud session each extra round costs a full setup. |
| TEST-11 | A guard is tested by an attempt to get round it | Run as the restrained role, not as an owner or a superuser. Try to forge the guard's state, run its check early, and change the context after it passed. A test that only shows the honest path passes on a guard anyone can skip. |
| TEST-12 | A check derives what it covers | "Every table with an event-time column has the guard", read from the catalogue, not a list of tables someone adds to. Add an uncovered member once and see the check fail. |

## What a good test is

It verifies behaviour through the public interface (DESIGN-2). It reads like a specification:
"user can check out with a valid cart" says what capability exists, and survives refactors
because it does not care about internal structure. Examples and anti-patterns are in
`references/good-and-bad-tests.md`. Where a rule holds for every input, write a property test;
how, and the library for each language, are in `references/property-tests.md`.

## Anti-patterns

- Implementation-coupled: mocks internal collaborators, tests private methods, verifies through
  a side channel. The tell: it breaks on a refactor that changed no behaviour.
- Tautological: the assertion recomputes the expected value the way the code does.
- Horizontal slicing: all tests first, then all implementation. Tests of imagined behaviour go
  insensitive to real changes. Work in vertical slices: one test, one implementation, repeat.

## Companion skills

| Need | Skill |
|---|---|
| Where the seam belongs | invoke `deep-modules` first when the interface is in question |
| The mutation check and the review of tests | review-change |
| Landing each cycle as a reviewable piece | thin-slices |
