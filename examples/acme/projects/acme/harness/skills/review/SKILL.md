---
name: review
description: The factory's code-review checklist for Acme repositories. The reviewer applies it under the three lenses (correctness, consistency, security); the output contract is defined by the reviewer's own instructions, not here.
---

# Review checklist

Apply every item that the diff touches. Report only findings a reviewer
would insist on before merge; style nits are out of scope.

## Correctness
- Every acceptance criterion (`AC-n`) of the issue is met by the diff; each
  one gets its own verdict (`met` / `not_met` / `unclear`) with one line of
  evidence. Where the repository has a test suite, a test whose name carries
  the id is the best evidence; never ask for new test infrastructure in a
  repository without tests.
- Error paths: what the user sees on invalid input, missing data, an
  unauthorized role, an external service being down.
- Migrations: forward-only, unique generator timestamps, non-transactional
  statements handled, the right database (repos with two databases keep
  entities, data sources and migration directories in pairs).

## Consistency
- Follows the repository's CLAUDE.md, existing patterns and layers; no
  duplicated helper where one exists; no change in the wrong layer.
- PR size and split rules (rules/pull-requests.md); the migration banner
  when a migration is present.
- User-facing text in the repository's language (rules/documentation.md).

## Security
- Input validation, authorization on every new endpoint (the repo's
  authenticate → authorize → validate chain), permission catalog changes.
- Secrets: sops only, nothing printed or hard-coded.
- Personal data: no personal data in logs, no document content to cloud paths that
  are on-premise by design; payment fields are high risk.
- Service boundaries: signed service tokens between services, user JWTs never forwarded.
- Cryptographic code: no home-grown primitives; its tests re-run.
