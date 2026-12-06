"""An analyst run of the factory's own loops — the intelligence loops
(insights.py), the repository maps, the Slack answers and channel notes, the
intake's look, the Assistant's memory compaction: its loop job, its scratch
working directory and the run itself, recorded like every other agent run."""

from __future__ import annotations

from pathlib import Path

from .models import LOOP_JOB_PREFIX, IssueContext, Job, Phase
from .project_scope import INSTANCE, scoped


def workdir(engine, name: str) -> str:
    d = Path(engine.settings.workspaces_root) / "_insights" / name
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


def loop_job(name: str, title: str, repo_key: str | None = None) -> Job:
    """A loop's job — `insight:<name>@<project>` in a project's scope (the
    instance's runs have none); `repo_key` for the ones about one
    repository, so they count among that repo's jobs."""
    key = scoped()
    jid = f"{LOOP_JOB_PREFIX}{name}" + (f"@{key}" if key and key != INSTANCE else "")
    return Job(id=jid, issue_id=jid, issue_identifier=name, title=title, repo_key=repo_key,
               phase=Phase.PLANNING)


async def run(engine, job: Job, role: str, system: str, prompt: str, workdir: str,
              related: dict | None = None, effort: str = "medium", phase: str | None = None,
              **opts):
    """One analyst run, recorded like every other agent run (`phase`: the
    recorded phase name when the role's own does not fit; `opts`: the
    runner's `knowledge`). Its answer (or error) becomes the job's summary,
    the note its job page shows; the caller saves the job."""
    issue = IssueContext(id=job.id, identifier=job.issue_identifier, title=job.title)
    phase_name = phase or {"scanner": "scan", "deep_analyst": "deep_analysis", "insight": "insight",
                           "slack": "slack_answer", "mapper": "repo_map"}[role]
    result = await engine.steered_run(
        issue, job, Phase.PLANNING, phase_name, workdir,
        lambda h, on_step, home: engine.runner.analyst(
            role, system, prompt, workdir, related=related, effort=effort,
            agent_home=home, on_step=on_step, handle=h, **opts,
        ),
    )
    job.summary = ((result.text if result.ok else result.error) or "")[:4000] or None
    return result
