"""Everything served under /api, for the dashboard and the CLI: one module
per resource, each with its own router; `router` holds them all.

Powerful (clones / deletes repos, edits config, manages jobs), so it must
NEVER be exposed on a public route: reached over an internal network / a
VPN only, behind the token guard (auth.py). Every filesystem operation is
confined to settings.repo_clones_root.

`?project=<key>` narrows the lists and aggregates (jobs, status, queue, PRs,
repos, usage, the repo part of the limits, connections) to one project;
without it they cover the whole installation; an unknown key is a 404. Job
and repo payloads carry their `project`; the job controls take the project
from the job.
"""

from __future__ import annotations

from fastapi import APIRouter

from . import (
    assistant,
    auth,
    capacity,
    event_stream,
    factory,
    harness,
    inbox,
    jobs,
    nightly,
    projects,
    repos,
    status,
    usage,
)

# Requests match routes in the order they are included: a `{job_id:path}`
# route would swallow a longer path registered after it (jobs.py keeps all
# of them in one router, in their order).
router = APIRouter()
router.include_router(auth.router)
router.include_router(event_stream.router)
router.include_router(status.router)
router.include_router(usage.router)
router.include_router(repos.router)
router.include_router(jobs.router)
router.include_router(assistant.router)
router.include_router(capacity.router)
router.include_router(factory.router)
router.include_router(harness.router)
router.include_router(inbox.router)
router.include_router(nightly.router)
router.include_router(projects.projects_router)
