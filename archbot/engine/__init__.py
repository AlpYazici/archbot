"""Orchestration state machine.

The bot's unit of work is a Jira SUB-TASK — never its parent. Flow per
sub-task:

    trigger (the sub-task assigned to the bot's own Jira account)
        -> QUEUED            : only while the pause switch, the daily token
                               ceiling or a work cap (limits.py) blocks — the
                               job then starts planning by itself
        -> PLANNING          : read-only agent pass -> post plan comment
        -> AWAITING_APPROVAL : (require_approval, default) wait for an approval
                               comment (an approval word from the profile); with
                               require_approval=False continue immediately
        -> IMPLEMENTING      : "Start" transition, branch from latest base,
                               (per policy, high-risk plans: a separate test
                               writer first), the agent edits, commit, push
        -> PR_OPEN           : open draft PR, "Review" transition, one-line
                               pointer comment on the PARENT
        -> DONE

    @mention comment         : read-only reply, OR — once a PR exists — a revision
                               applied to the same branch/session (updates the PR).

When the bot needs a human answer it mentions the parent's reporter (see
`ask_whom`): a closed analysis gate lists what is missing and re-checks on the
next comment; planner questions (`<questions>`) hold the plan at the approval
gate whatever the tier, and the answers re-plan the same session.

A sub-task carrying several Jira COMPONENTS fans out into one sub-job PER
repo (`Job.id = "{issue_id}:{repo_key}"`): planning and implementation run in
parallel across repos, each opening its own draft PR, behind ONE shared
approval gate. The single-repo path is the common case.
A sub-task with no components of its own inherits its parent's (one extra
read — see `parent_context`); the parent's STATUS, FIELDS and ESTIMATE are
never touched, in any case.

The bot's job ends at opening the draft PR; the human reviews and merges. All
Jira/GitHub writes honor dry_run. The bot never sets a human assignee and
never touches a protected branch — those guarantees live in jira_client and
git_ops respectively, and are exercised on every path here.

One engine serves every project: each entry point (`handle`,
`handle_github`, `handle_deploy`, the dashboard controls, the review queue,
recovery, the gate sweep) runs in the project of its work
(`project_scope.scope`) — a tracker issue's by its jobs, else by its key
(`projects.for_issue`; an issue no project lists is recorded as
`tracker.unrouted` and ignored), a GitHub / deploy event's by its repo — so
`self.profile` / `self.policy` and the harness are that project's. Repos,
linked issues and related repos stay inside the project; the work queue and
the global caps are the installation's.
"""

from __future__ import annotations

from .controls import AskRefused, ControlsPart
from .deploy import DeployPart
from .reminders import RemindersPart
from .roles import ROLE_HOMES

__all__ = ["ROLE_HOMES", "AskRefused", "Engine"]


class Engine(ControlsPart, DeployPart, RemindersPart):
    """The SDLC state machine: one object, composed of its parts."""
