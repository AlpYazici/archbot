# Pull requests and branches (all Acme repositories)

- One branch per sub-task, cut from the latest base, named with the sub-task's
  tracker key (`<prefix>/ACME-123-topic`). Never rename a branch with an open PR:
  GitHub closes the PR.
- The PR title carries the sub-task key; the description names the sub-task
  AND its parent so tracker shows the PR on both.
- At most 400 changed lines and 15 files per PR (policy `[limits]`; every
  changed line counts, lock files and generated code too — a larger diff
  never becomes a PR). Larger work is split into sequential PRs titled
  `Part 1: <Topic>`, `Part 2: <Topic>` with an explicit merge order.
- The description follows the repository's PR template. A PR that contains a
  migration starts with the exact banner `**CONTAINS A MIGRATION**`.
- UI changes: screenshots of the changed screens are attached to the tracker
  sub-task (by the factory's screenshotter when the profile's
  `[pr] screenshots` is on).
- Protected branches (`main`, `master`, `test`, `production`, `staging`) never
  receive a direct commit or push.
