"""Work caps — how many agent PRs and factory reviews the factory may
produce, globally and per repository, and the usage they are checked
against. Pure functions plus async helpers over the factory's own records
(the usage counter, the override settings); the engine owns the queues and
decides every side effect.

Caps (0 = unlimited):

- `max_pending_agent_prs`: agent PRs still open plus RESERVATIONS — jobs
  admitted but not yet at a PR — so concurrent admissions cannot overshoot;
- `max_agent_prs_per_day` / `_per_week`: agent PRs opened in the calendar
  day / ISO week, plus the same reservations;
- `max_reviews_per_day` / `_per_week`: mandatory reviews of non-bot PRs;
- `max_tokens_per_day`: the daily token ceiling (global only).

File values: the instance's `instance.toml [limits]` (global) and the
project's `policy.toml [limits.repo.<repo_key>]` (a missing key adds no
repository cap). Runtime overrides (job store settings
`limit:<scope>:<key>`) win over the file; clearing one returns to the file
value. Work must fit its repository's cap AND the global one. Days and ISO
weeks are counted in the instance's timezone.

Usage comes from the factory's own records, never from GitHub: an
`archbot.pr_opened` event opens an agent PR until a later
`github.pull_request.closed` event closes it (a reopen opens it again); job
rows give the reservations; `archbot.pr_review` events count reviews.
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta, tzinfo

from .eventstore import NO_LIMIT
from .models import Job, Phase, utcnow
from .policy import GlobalLimits, RepoLimits

PR_KEYS = ("max_pending_agent_prs", "max_agent_prs_per_day", "max_agent_prs_per_week")
REVIEW_KEYS = ("max_reviews_per_day", "max_reviews_per_week")
REPO_KEYS = PR_KEYS + REVIEW_KEYS
GLOBAL_KEYS = REPO_KEYS + ("max_tokens_per_day",)
# Override scope of the global values (a repo key never contains "*").
GLOBAL = "*"
# Settings key prefix of the runtime overrides: `limit:<scope>:<key>`.
_OVERRIDE = "limit:"

# Cap -> the usage counter it caps, and the reason shown while it blocks.
_COUNTER = {
    "max_pending_agent_prs": "open_prs", "max_agent_prs_per_day": "prs_today",
    "max_agent_prs_per_week": "prs_week", "max_reviews_per_day": "reviews_today",
    "max_reviews_per_week": "reviews_week",
}
_REASON = {
    "max_pending_agent_prs": "agent PRs open or in progress{where}: {used} (limit {cap}).",
    "max_agent_prs_per_day": "agent PRs today{where}: {used} (limit {cap} per day).",
    "max_agent_prs_per_week": "agent PRs this week{where}: {used} (limit {cap} per week).",
    "max_reviews_per_day": "factory reviews today{where}: {used} (limit {cap} per day).",
    "max_reviews_per_week": "factory reviews this week{where}: {used} (limit {cap} per week).",
}
# The brakes' reasons (engine.brakes); the account brake's is accounts.all_unavailable.
PAUSED = "the factory is paused."
TOKEN_CEILING = "the daily token ceiling is reached"
_PR_COUNTERS = ("open_prs", "prs_today", "prs_week")
_REPO_COUNTERS = _PR_COUNTERS + ("reviews_today", "reviews_week")
# Job phases that hold a reservation until the job reaches its PR.
_RESERVING = (Phase.PLANNING, Phase.AWAITING_APPROVAL, Phase.IMPLEMENTING, Phase.PR_OPEN)
# Job ids that are not sub-task work (mandatory reviews, insights).
NOT_WORK = ("pr:", "insight:")


def windows(tz: tzinfo, now: datetime) -> tuple[datetime, datetime]:
    """UTC starts of the calendar day and the ISO week holding `now` in `tz`."""
    today = now.astimezone(tz).date()
    day = datetime.combine(today, time(), tzinfo=tz)
    week = datetime.combine(today - timedelta(days=today.weekday()), time(), tzinfo=tz)
    return day.astimezone(UTC), week.astimezone(UTC)


def next_boundary(tz: tzinfo, now: datetime) -> datetime:
    """The next local midnight in UTC — every week boundary is one too."""
    tomorrow = now.astimezone(tz).date() + timedelta(days=1)
    return datetime.combine(tomorrow, time(), tzinfo=tz).astimezone(UTC)


async def read_overrides(store) -> dict[str, dict[str, int]]:
    """The runtime overrides {scope: {key: value}} — scope GLOBAL or a repo key."""
    out: dict[str, dict[str, int]] = {}
    for name, value in (await store.list_settings(_OVERRIDE)).items():
        scope, key = name[len(_OVERRIDE):].rsplit(":", 1)
        out.setdefault(scope, {})[key] = value
    return out


async def set_override(store, scope: str, key: str, value: int | None) -> None:
    """Set an override, or clear it with None (back to the policy file)."""
    name = f"{_OVERRIDE}{scope}:{key}"
    if value is None:
        await store.delete_setting(name)
    else:
        await store.set_setting(name, value)


def global_caps(file: GlobalLimits, overrides: dict[str, dict[str, int]]) -> dict[str, int]:
    """The global caps: the override where set, else the instance's value."""
    over = overrides.get(GLOBAL, {})
    return {k: over.get(k, getattr(file, k)) for k in GLOBAL_KEYS}


def effective(
    file: GlobalLimits, repo_file: dict[str, RepoLimits], overrides: dict[str, dict[str, int]],
    repo_keys: list[str],
) -> tuple[dict[str, int], dict[str, dict[str, int | None]]]:
    """(global caps, per-repo caps): the override where set, else the file
    value (`repo_file`: the project's `[limits.repo.*]`); a repo cap of None
    adds nothing to the global one."""
    repos = {}
    for key in repo_keys:
        f, o = repo_file.get(key), overrides.get(key, {})
        repos[key] = {k: o.get(k, getattr(f, k, None)) for k in REPO_KEYS}
    return global_caps(file, overrides), repos


def validate(glob: dict, repos: dict, repo_keys: list[str]) -> list[str]:
    """Problems with an override update (unknown cap or repository)."""
    errors = [f"unknown limit: {k}" for k in glob if k not in GLOBAL_KEYS]
    for repo, values in repos.items():
        if repo not in repo_keys:
            errors.append(f"unknown repo: {repo}")
            continue
        errors += [f"unknown limit for {repo}: {k}" for k in values if k not in REPO_KEYS]
    return errors


def view(
    file: GlobalLimits, repo_file: dict[str, RepoLimits], overrides: dict[str, dict[str, int]],
    repo_keys: list[str], usage: dict, tz_name: str,
) -> dict:
    """The `GET /api/limits` document."""
    glob, repos = effective(file, repo_file, overrides, repo_keys)
    return {
        "timezone": tz_name,
        "keys": list(GLOBAL_KEYS),
        "global": {
            k: {"value": glob[k], "file": getattr(file, k), "override": overrides.get(GLOBAL, {}).get(k)}
            for k in GLOBAL_KEYS
        },
        "repos": {
            r: {
                k: {"value": repos[r][k], "file": getattr(repo_file.get(r), k, None),
                    "override": overrides.get(r, {}).get(k)}
                for k in REPO_KEYS
            }
            for r in repo_keys
        },
        "usage": usage,
    }


def _over(used: int, cap: int | None, n: int = 1) -> bool:
    """A cap (0 / None = off) blocks `n` more items that would exceed it —
    unless nothing is in use: work wider than the cap still runs alone."""
    return bool(cap) and used > 0 and used + n > cap


def _blocked(keys, glob, repos, usage, repo_keys: list[str]) -> str | None:
    for key in keys:
        used = usage["global"][_COUNTER[key]]
        if _over(used, glob[key], len(repo_keys)):
            return _REASON[key].format(used=used, cap=glob[key], where="")
    for repo in repo_keys:
        for key in keys:
            cap = repos.get(repo, {}).get(key)
            used = usage["repos"].get(repo, {}).get(_COUNTER[key], 0)
            if _over(used, cap):
                return _REASON[key].format(used=used, cap=cap, where=f" in {repo}")
    return None


def job_blocked(glob, repos, usage, repo_keys: list[str]) -> str | None:
    """Why new work for these repositories (one job each) must wait, or None."""
    return _blocked(PR_KEYS, glob, repos, usage, repo_keys)


def review_blocked(glob, repos, usage, repo_key: str) -> str | None:
    """Why a review in this repository must wait, or None."""
    return _blocked(REVIEW_KEYS, glob, repos, usage, [repo_key])


def queue_wait(reason: str | None, tz: tzinfo, now: datetime,
               accounts_back: datetime | None, accounts_reason: str) -> dict:
    """What a queue entry's `reason` waits for and, where the clock decides,
    when it can start: {"kind", "starts_at"} — kind `paused`,
    `token_ceiling`, `accounts` or the cap key (None = next in line);
    starts_at (ISO) is the next day / week boundary of a calendar cap, the
    earliest account return of the account brake, None where an event
    decides (a resume, a PR closing)."""
    kind: str | None = None
    at: datetime | None = None
    if not reason:
        pass
    elif reason == PAUSED:
        kind = "paused"
    elif reason.startswith(TOKEN_CEILING):
        kind, at = "token_ceiling", next_boundary(tz, now)
    elif reason.startswith(accounts_reason):
        kind, at = "accounts", accounts_back
    else:
        kind = next((k for k, text in _REASON.items() if reason.startswith(text.split("{")[0])), "other")
        if kind.endswith("_per_day"):
            at = next_boundary(tz, now)
        elif kind.endswith("_per_week"):
            today = now.astimezone(tz).date()
            monday = today + timedelta(days=7 - today.weekday())
            at = datetime.combine(monday, time(), tzinfo=tz).astimezone(UTC)
    return {"kind": kind, "starts_at": at.isoformat() if at else None}


def _reserves(job: Job, opened: dict) -> bool:
    return (
        job.phase in _RESERVING and bool(job.repo_key) and not job.id.startswith(NOT_WORK)
        and not (job.pr_url and job.pr_url in opened)
    )


async def usage(store, events, repo_keys: list[str], tz: tzinfo, now: datetime | None = None) -> dict:
    """{"global": counters + tokens_today, "repos": {key: counters}} — the
    PR counters include the reservations."""
    day, week = windows(tz, now or utcnow())
    glob = dict.fromkeys(_REPO_COUNTERS, 0)
    per = {k: dict.fromkeys(_REPO_COUNTERS, 0) for k in repo_keys}

    def add(repo: str | None, counter: str) -> None:
        glob[counter] += 1
        if repo in per:
            per[repo][counter] += 1

    opened: dict[str, tuple[str | None, datetime]] = {}
    for e in reversed(await events.events(kind_prefix="archbot.pr_opened", limit=NO_LIMIT)):
        if e["pr"]:
            opened.setdefault(e["pr"], (e["repo"], datetime.fromisoformat(e["ts"])))
    closed = await events.closed_prs()
    for pr, (repo, ts) in opened.items():
        if pr not in closed:
            add(repo, "open_prs")
        if ts >= week:
            add(repo, "prs_week")
        if ts >= day:
            add(repo, "prs_today")
    for job in await store.list_active():
        if _reserves(job, opened):
            for counter in _PR_COUNTERS:
                add(job.repo_key, counter)
    for e in await events.events(since=week, kind_prefix="archbot.pr_review", limit=NO_LIMIT):
        add(e["repo"], "reviews_week")
        if datetime.fromisoformat(e["ts"]) >= day:
            add(e["repo"], "reviews_today")
    glob["tokens_today"] = await events.tokens_since(day)
    return {"global": glob, "repos": per}
