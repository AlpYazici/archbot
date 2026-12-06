# Contributing to archbot

Thanks for helping. Bug reports, fixes, documentation and features are all
welcome. For anything larger than a small fix, open an issue first so the
approach can be agreed on before you write the code.

Security problems are not reported in public: see [SECURITY.md](SECURITY.md).

## Development setup

You need Python 3.11+, [uv](https://docs.astral.sh/uv/) and Docker (for the
sandbox image); the dashboard needs Node.js 20.

```bash
uv sync --extra dev               # backend deps, as pinned in uv.lock (update: uv lock --upgrade)
uv run pytest                     # tests
uv run archbot simulate --factory # the whole factory offline, end to end
cd ui && npm ci && npm run build  # dashboard static export -> ui/out
```

[docs/DEPLOY.md](docs/DEPLOY.md) "Running locally" shows how to drive one
synthetic sub-task through the real engine against a real repository, with
no tracker and no live writes.

## Before you open a pull request

- **Read [CLAUDE.md](CLAUDE.md).** It is the guide for contributors (human
  or agent): where shared code lives (DRY), the frontend conventions, the
  safety invariants and the verification contract.
- **Tests are green.** `uv run pytest` passes. New behavior comes with
  focused tests; a bug fix comes with a test that fails without it. Never
  skip, delete or weaken a test to get the suite green.
- **Lint is clean.** `ruff check archbot tests` passes (CI runs the same
  check). No dead code: remove what your change leaves unused.
- **The safety invariants do not regress.** The bot only pushes `arch-bot/…`
  branches and opens pull requests, never merges, never touches a protected
  branch, never sets a human assignee, keeps `dry_run` on by default, takes
  secrets only from the environment and keeps every sandbox container
  hardened. A change that touches one of these says so in the pull request
  and comes with tests.
- **The package stays organization-free and English-only.** Organization
  data belongs in a profile directory (`examples/acme` shows the layout),
  never in `archbot/`; `tests/test_profile.py` checks it.
- **User-visible dashboard strings go through `t()`**, with a key in every
  dictionary under `ui/locales/`.
- **Documentation follows the code.** A new setting gets its row in
  [docs/CONFIG.md](docs/CONFIG.md); a changed flow, its section in
  [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Commit messages and pull requests

Commit messages and pull request descriptions are purely technical: what
changed and why. No attribution lines, no links to chat sessions, no
personal names. Keep a pull request to one concern; the template asks for
the tests you ran and the safety invariants you touched.

## License

archbot is licensed under the [Apache License 2.0](LICENSE). By submitting
a contribution you agree that it is licensed under the same terms, as
section 5 of the license provides.

## Code of conduct

Everyone taking part in this project follows the
[code of conduct](CODE_OF_CONDUCT.md).
