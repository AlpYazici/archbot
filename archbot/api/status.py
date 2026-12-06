"""GET /api/status (the installation at a glance, the dashboard header's)
and GET /api/connections (the external services and how the bot last got
on with each)."""

from __future__ import annotations

from fastapi import APIRouter, Request

from .. import accounts, github_auth, knowledge, slack
from ..models import utcnow
from .repos import github_orgs, repos_in_view
from .request_context import engine_of, known_project, projects_of, settings_of
from .usage import runs_in_view

router = APIRouter(prefix="/api")


@router.get("/status")
async def status(request: Request, project: str | None = None) -> dict:
    s, project = settings_of(request), known_project(request, project)
    engine = engine_of(request)
    jobs = await engine.store.list_all(project=project)
    midnight = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    today = [run for run, _ in await runs_in_view(engine, project, midnight)]
    return {
        # the product's display name (instance.toml)
        "name": projects_of(request).instance_config.name,
        "dry_run": s.dry_run,
        "backend": "container" if s.run_agent_in_container else "host",
        "base_branch": s.base_branch,
        "repos": len(repos_in_view(request, project)),
        "jobs": len(jobs),
        "repo_clones_root": s.repo_clones_root,
        # The account pool by label and credential kind (claude: oauth |
        # api-key, openai: openai; None = the host login) — never a credential.
        "accounts": [{"label": label, "kind": accounts.kind(label, s.runtime)}
                     for label in accounts.configured(s.runtime)],
        # The agent runtime and the models its Assistant offers (empty: no
        # choice, the configured model answers).
        "runtime": s.runtime.name,
        "assistant_models": list(s.runtime.models),
        # Light summary so the header needs no second fetch; the full breakdown
        # lives in GET /usage.
        "usage_today": {
            "cost_usd": round(sum(r["cost_usd"] or 0.0 for r in today), 6),
            "runs": len(today),
        },
    }


def _service(sid: str, configured: bool, connected: bool | None, last_contact: str | None = None,
             last_error: str | None = None, last_error_at: str | None = None, **details) -> dict:
    """One `/connections` row; `connected` is None (unknown) when not configured."""
    return {"id": sid, "configured": configured, "connected": connected if configured else None,
            "last_contact": last_contact, "last_error": last_error, "last_error_at": last_error_at,
            "details": details}


def _polled(st: dict | None) -> dict:
    """A polled source's contact (Poller.status): connected once a poll went
    through and no error came after it; None before any poll (or polling off)."""
    st = st or {}
    ok, err_at = st.get("last_ok"), st.get("last_error_at")
    return {"connected": bool(ok and (not err_at or err_at < ok)) if ok or err_at else None,
            "last_contact": ok, "last_error": st.get("last_error"), "last_error_at": err_at}


@router.get("/connections")
async def connections(request: Request, project: str | None = None) -> dict:
    """The external services and how the bot last got on with each — from
    in-process and database state only, nothing is called: `configured`,
    `connected` (true / false / null = unknown: not configured or no contact
    yet), the last contact and error, and per-service details. The agent
    accounts by label only, never a token. The project details (tracker
    keys, spaces, repos, the Slack channel) are `project`'s, or every
    project's."""
    s, engine, state = settings_of(request), engine_of(request), request.app.state
    project = known_project(request, project)
    projects = projects_of(request)
    profiles = [projects.get(key).active() for key in ([project] if project else projects.keys())]
    poll = state.poller.status()
    atlassian = bool(s.jira_base_url and s.jira_bot_email and s.jira_bot_api_token)
    cursor = (await engine.store.get_setting("poll.jira") or {}).get("cursor")

    # Confluence: the last knowledge sync. Its errors are "<KEY>: …" (a
    # space), "<KEY>/<page>: …" (a page of it) or name no space (all of them).
    k = await knowledge.status(engine, project)
    last = k["last_sync"]
    conf = last["result"].get("confluence") if last else None
    errors = list((conf or {}).get("errors") or [])
    keys = k["sources"]["confluence"]["configured"]
    generic = next((e for e in errors if not e.startswith(tuple(f"{key}{c}" for key in keys
                                                                for c in ":/"))), None)

    def space_error(key: str) -> str | None:
        own = next((e for e in errors if e.startswith((f"{key}:", f"{key}/"))), None)
        return own[len(key) + 1:].strip() if own else generic

    # A sync with no space configured and no error reached nothing.
    synced = bool(conf and (conf.get("spaces") or errors))

    has_token = any(accounts.credential(label, s.runtime)
                    for label in accounts.configured(s.runtime))
    pool = [{"label": a["label"], "kind": a["kind"], "state": a["state"], "active": a["active"]}
            for a in await engine.accounts.snapshot()]
    last_run = await engine.events.last_run_ts()

    sock = state.slack.status()
    return {"dry_run": s.dry_run, "services": [
        _service("jira", atlassian, **_polled(poll.get("jira")),
                 site=s.jira_base_url, cursor=cursor,
                 projects=list(dict.fromkeys(k for r in profiles for k in r.profile.tracker.project_keys)),
                 bot_account=bool(getattr(state, "bot_account_id", None))),
        _service("confluence", atlassian, (not errors) if synced else None,
                 last["ts"] if synced else None, errors[0] if errors else None,
                 last["ts"] if errors else None,
                 spaces=[{"key": key, "pages": k["sources"]["confluence"]["spaces"].get(key, 0),
                          "error": space_error(key)} for key in keys],
                 last_sync=last["ts"] if last else None,
                 writes_analysis=any(r.policy.flow.technical_analysis == "agent" for r in profiles)),
        _service("github", True, **_polled(poll.get("github")),
                 auth="app" if github_auth.enabled() else "host", app_id=s.github_app_id or None,
                 orgs=github_orgs(s), repos=len(repos_in_view(request, project))),
        _service("claude", has_token, any(a["state"] == "ok" for a in pool), last_run,
                 runtime=s.runtime.title, accounts=pool, in_container=s.run_agent_in_container,
                 last_run=last_run),
        _service("slack", slack.enabled(s), sock["connected"], sock["last_event"],
                 sock["last_error"], sock["last_error_at"],
                 # The alert channel(s), comma-separated when several projects have one.
                 channel=", ".join(dict.fromkeys(c for r in profiles if (c := r.profile.slack.channel))),
                 socket=sock["connected"],
                 channels_recorded=await engine.events.slack_channel_count(),
                 last_event=sock["last_event"], reconnects=sock["reconnects"]),
    ]}
