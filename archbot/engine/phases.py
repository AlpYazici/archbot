"""The error markers the state machine reads: the stopped and repo-wait
markers, and the repo jobs an issue's run left cut short.
"""

from __future__ import annotations

from ..models import Job, Phase

# How the error of a job stopped from the dashboard, or by taking the bot off
# its sub-task, begins (`_stop_job`): never retried or implemented by a later approval.
STOPPED = "stopped "


def cut_short(jobs: list[Job]) -> list[Job]:
    """The repo jobs of a multi-repo issue that failed after their approved
    plan went to implementation (`started`) while a sibling opened its PR —
    the ones a re-assign or an approval retries (a stop stays)."""
    if not any(j.pr_url for j in jobs):
        return []
    return [j for j in jobs if j.phase == Phase.ERROR and j.started and j.plan_text
            and not j.pr_url and not (j.error or "").startswith(STOPPED)]


# Job.error marker for "triggered but no component resolves a repo yet" — a
# re-trigger or an approval comment re-plans once a component arrives.
REPO_WAIT = "repo unresolved — waiting for component"
