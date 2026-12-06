# Schema changes (all Acme repositories)

- The schema changes only through migrations; entity changes alone never
  reach the database.
- Forward only: no runner calls `down()`; a fix is a new migration.
- Create migrations with the tool's generator (never hand-written round
  timestamps); timestamps must be unique — CI checks them.
- Statements that cannot run in a transaction (`CREATE INDEX CONCURRENTLY`,
  enum values used in the same migration) need a non-transactional migration
  with idempotent DDL.
- Every migration is announced at the top of the PR (see pull-requests.md)
  with what changed, where, and any backfill or downtime.
