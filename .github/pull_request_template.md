## What changed and why

<!-- Purely technical: what this changes and the reason. Link the issue it
resolves, if any. -->

## Tests

- [ ] `uv run pytest` is green
- [ ] New or changed behavior has focused tests (a fix: a test that fails without it)
- [ ] `ruff check archbot tests` passes
- [ ] Docs updated where behavior or settings changed (`docs/CONFIG.md`, `docs/ARCHITECTURE.md`, ...)

<!-- Anything else you ran, e.g. `uv run archbot simulate --factory`, the
dashboard build, a `local-run` against a real repository. -->

## Safety invariants touched

<!-- CLAUDE.md "Safety invariants" and "The verification contract". -->

- [ ] None
- [ ] Yes: <!-- which one (protected branches / push / merge, assignee,
  dry_run, secrets and the environment scrub, sandbox flags, package cache,
  verification contract) and how the tests prove it still holds -->
