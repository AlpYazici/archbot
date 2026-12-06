"""Factory metrics, computed by code from the event store: the plan
metrics, then the field metrics — what published agent-PR studies report
(merge rate, reverts, rework, time to merge split into agent time and review
wait, cost per merged and per closed PR). Nothing is estimated: a metric
whose signal is not recorded is `None` with a `note` naming the missing
signal.

Sources (all in the event store):

- GitHub events (`github.<event>.<action>`, `pr` = PR URL, `origin` = the
  PR's origin agent/human/tool, payload = `GitHubEvent` dump: `merged`,
  `additions`, `deletions`, `conclusion`, `title`, `head_ref`, `actor`). A
  merge is a `github.pull_request.closed` whose payload has `merged: true`;
  without it the PR was closed unmerged. Payloads are dropped after
  `events_retention_days`, so windows longer than the retention period lose
  merges and CI conclusions.
- `job_outcomes` (agent jobs only, so their origin is always `agent`; also
  split by `risk_class` when set; `tier`), `runs` (tokens, cost, duration),
  `learnings`, and `archbot.ci_fix` events.
- `archbot.finding_resolution` events (engine, at a merge; origin = the
  PR's): each finding of the PR's last review — the mandatory review's on a
  human / tool PR, the self-review's unresolved ones on a bot PR — with its
  severity and whether the merged head changed it.

Splits: `by_origin`; `by_risk` and `by_rev` (the harness revision of the
attempt's last run) for job outcomes; `by_size` (changed-line
band, `SIZE_BANDS`) and `by_tier` (the job's tier) for the agent-PR metrics;
`by_phase_model` ("<phase>/<model>") for the run metrics (pass rate and
cost per run); `by_severity` for the finding resolution.

The window is `[now - days, now]` on each row's own timestamp (merge or close
time for finished PRs, open time for opened PRs).

Not produced, for want of a signal source:
change-failure rate, escaped defects per deploy, criteria verdict vs UAT
agreement.

The weekly retro (`retro`, `archbot retro`) puts these metrics next to the
night observer's report (observer.py) over the same window.
"""

from __future__ import annotations

import json
import math
import re
import statistics
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

from .eventstore import NO_LIMIT, EventStore
from .models import has_tracker_issue, utcnow
from .observer import observe, outcome_classes

SIZE_BANDS = (100, 400)     # changed-line bands 0-100, 101-400, 401+ (400 = default max_diff_lines)
SIZE_LIMIT = SIZE_BANDS[1]  # changed lines above which a merged PR is a size violation
MIN_MERGES = 30             # sample needed before the loop can be called closed (a hypothesis)
# GitHub's revert button: branch `revert-<number>-<branch>`, title `Revert "<title>"`.
_REVERT_TITLE = re.compile(r'^Revert "(.+)"$')
_REVERT_REF = re.compile(r"^revert-(\d+)-")
_CI_RED = {"failure", "timed_out", "startup_failure"}


@dataclass
class Metric:
    key: str
    title: str
    value: float | None
    unit: str
    by_origin: dict[str, float | None] = field(default_factory=dict)
    sample: int = 0
    note: str = ""
    by_risk: dict[str, float | None] = field(default_factory=dict)
    by_size: dict[str, float | None] = field(default_factory=dict)
    by_tier: dict[str, float | None] = field(default_factory=dict)
    by_phase_model: dict[str, float | None] = field(default_factory=dict)
    by_severity: dict[str, float | None] = field(default_factory=dict)
    by_rev: dict[str, float | None] = field(default_factory=dict)


@dataclass
class MetricsReport:
    days: int
    generated_at: datetime
    metrics: list[Metric]

    def get(self, key: str) -> Metric:
        return next(m for m in self.metrics if m.key == key)

    def as_dict(self) -> dict:
        closed, reasons = loop_closed(self)
        return {
            "days": self.days,
            "generated_at": self.generated_at.isoformat(),
            "metrics": [asdict(m) for m in self.metrics],
            "loop_closed": {"closed": closed, "reasons": reasons},
        }

    def to_markdown(self) -> str:
        lines = [
            f"Metrics, last {self.days} days (generated {self.generated_at.isoformat(timespec='seconds')})",
            "",
            "| # | Metric | Value | Agent | Human | Tool | Sample | Note |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for i, m in enumerate(self.metrics, 1):
            o = m.by_origin
            lines.append(
                f"| {i} | {m.title} | {_fmt(m.value, m.unit)} | {_fmt(o.get('agent'))} | "
                f"{_fmt(o.get('human'))} | {_fmt(o.get('tool'))} | {m.sample} | {_note(m)} |"
            )
        closed, reasons = loop_closed(self)
        lines += ["", f"Loop closed: {'yes' if closed else 'no'}"]
        lines += [f"- {r}" for r in reasons]
        return "\n".join(lines)


def _fmt(v: float | None, unit: str = "") -> str:
    if v is None:
        return "n/a"
    text = f"{v:.0f}" if float(v).is_integer() else f"{v:.2f}"
    return f"{text} {unit}".strip()


def _note(m: Metric) -> str:
    """The note plus the size-band, tier, phase × model and severity splits
    (markdown only)."""
    splits = [f"{name} " + ", ".join(f"{k}: {_fmt(v)}" for k, v in split.items())
              for name, split in (("size", m.by_size), ("tier", m.by_tier),
                                  ("phase/model", m.by_phase_model),
                                  ("severity", m.by_severity)) if split]
    return "; ".join([m.note, *splits] if m.note else splits)


# ---------------- helpers ----------------

def _ts(row: dict) -> datetime:
    return datetime.fromisoformat(row["ts"])


def _payload(row: dict) -> dict:
    return json.loads(row["payload"]) if row.get("payload") else {}


def _p90(values: list[float]) -> float:
    s = sorted(values)
    return s[math.ceil(0.9 * len(s)) - 1]


def _by(items: list, key, agg) -> dict[str, float | None]:
    """Group `items` by `key(item)` (None keys dropped) and aggregate each group."""
    groups: dict[str, list] = defaultdict(list)
    for it in items:
        k = key(it)
        if k is not None:
            groups[k].append(it)
    return {k: agg(v) for k, v in sorted(groups.items())}


def _share(rows: list, pred) -> float | None:
    return sum(1 for r in rows if pred(r)) / len(rows) if rows else None


@dataclass
class _PR:
    url: str
    origin: str = "unknown"
    opened: datetime | None = None
    merged: datetime | None = None
    closed: datetime | None = None   # closed without a merge
    size: int | None = None
    reviews: list[datetime] = field(default_factory=list)
    author: str | None = None
    title: str | None = None
    head_ref: str | None = None
    pushes: int = 0           # pushes after the PR opened (`synchronize`)
    foreign_pushes: int = 0   # of them, pushes by someone other than the PR author


def _pull_requests(events: list[dict]) -> dict[str, _PR]:
    prs: dict[str, _PR] = {}
    for e in sorted(events, key=lambda r: r["id"]):
        if not e["pr"] or not e["kind"].startswith("github.pull_request"):
            continue
        pr = prs.setdefault(e["pr"], _PR(e["pr"], origin=e["origin"]))
        p = _payload(e)
        pr.title = p.get("title") or pr.title
        pr.head_ref = p.get("head_ref") or pr.head_ref
        if e["kind"] == "github.pull_request.opened":
            pr.opened = pr.opened or _ts(e)
            pr.origin = e["origin"]
            pr.author = p.get("author") or pr.author
        elif e["kind"] == "github.pull_request.synchronize":
            pr.pushes += 1
            actor = p.get("actor")
            if actor and pr.author and actor != pr.author:
                pr.foreign_pushes += 1
        elif e["kind"] == "github.pull_request.reopened":
            pr.closed = None
        elif e["kind"] == "github.pull_request.closed":
            if p.get("additions") is not None and p.get("deletions") is not None:
                pr.size = p["additions"] + p["deletions"]
            if p.get("merged"):
                pr.merged = _ts(e)
            else:
                pr.closed = _ts(e)
        elif e["kind"] == "github.pull_request_review.submitted":
            pr.reviews.append(_ts(e))
    return prs


def _band(size: int | None) -> str | None:
    if size is None:
        return None
    lo, hi = SIZE_BANDS
    return f"0-{lo}" if size <= lo else f"{lo + 1}-{hi}" if size <= hi else f"{hi + 1}+"


def _strata(m: Metric, agent: list[_PR], job_by_pr: dict[str, dict], agg) -> Metric:
    """The size-band and tier splits of `m` over its agent PRs."""
    m.by_size = _by(agent, lambda p: _band(p.size), agg)
    m.by_tier = _by(agent, lambda p: (job_by_pr.get(p.url) or {}).get("tier"), agg)
    return m


def _pr_metric(key, title, unit, prs: list[_PR], agg, job_by_pr, note, empty_note) -> Metric:
    """A metric over `prs`: the value over the agent PRs (the factory's own
    work), `by_origin` over every origin for comparison, the strata over the
    agent PRs."""
    agent = [p for p in prs if p.origin == "agent"]
    m = Metric(key, title, None, unit, sample=len(agent),
               by_origin=_by(prs, lambda p: p.origin, agg), note=note if agent else empty_note)
    if agent:
        m.value = agg(agent)
        _strata(m, agent, job_by_pr, agg)
    return m


def _human_correction(merged: list[_PR], job_by_pr: dict[str, dict]) -> Metric:
    """Share of merged AGENT PRs that a human pushed to (a `synchronize`
    whose sender is not the PR's author, i.e. not the bot account).
    Approximation of 'human lines on an agent branch': it counts PRs, not
    lines. Its complement is the field's 'merged without human commits'."""
    agent = [p for p in merged if p.origin == "agent" and p.author]
    if not agent:
        return Metric("human_correction", "Human correction rate", None, "share",
                      note="no merged agent PR with a recorded author")
    share = lambda ps: _share(ps, lambda p: p.foreign_pushes > 0)
    touched = sum(1 for p in agent if p.foreign_pushes)
    m = Metric("human_correction", "Human correction rate", share(agent), "share",
               by_origin={"agent": share(agent)}, sample=len(agent),
               note="share of merged agent PRs with a push by someone other than the bot; "
                    f"merged without human commits: {len(agent) - touched} of {len(agent)}")
    return _strata(m, agent, job_by_pr, share)


# ---------------- compute ----------------

async def compute(es: EventStore, days: int = 30, now: datetime | None = None) -> MetricsReport:
    now = now or utcnow()
    since = now - timedelta(days=days)

    def win(ts: datetime | None) -> bool:
        return ts is not None and since <= ts <= now

    events = await es.events(limit=NO_LIMIT)  # all-time: a PR merged now may have opened long ago
    in_window = [e for e in events if win(_ts(e))]
    prs = _pull_requests(events)
    merged = [p for p in prs.values() if win(p.merged)]
    closed = [p for p in prs.values() if not p.merged and win(p.closed)]
    opened = [p for p in prs.values() if win(p.opened)]
    all_outcomes = await es.outcomes()
    outcomes = [o for o in all_outcomes if win(_ts(o))]
    # A retried job's last attempt; the reviews of humans' PRs are no takeovers.
    latest = list({o["job_id"]: o for o in outcomes if has_tracker_issue(o["job_id"])}.values())
    job_by_pr = {o["pr_url"]: o for o in all_outcomes if o["pr_url"]}
    runs = await es.runs(light=True)
    runs_by_job: dict[str, list[dict]] = defaultdict(list)
    for r in runs:
        runs_by_job[r["job_id"]].append(r)
    for o in all_outcomes:   # the revision of the attempt's last run
        before = [r for r in runs_by_job.get(o["job_id"], []) if r["ts"] <= o["ts"]]
        o["rev"] = before[-1]["harness_rev"] if before else None
    pr_runs = {url: runs_by_job.get(o["job_id"], []) for url, o in job_by_pr.items()}

    metrics = [
        # the plan's metrics, in its order
        _lead_time(merged),
        _first_pass(outcomes),
        _human_correction(merged, job_by_pr),
        _ac_coverage(latest),
        _recurrence(await es.learnings(), outcomes),
        _ci_red(in_window),
        _tokens_per_merge(merged, job_by_pr, runs),
        _size_and_review(merged),
        _takeovers(latest),
        _reviews_per_pr(merged),
        _no_human_start(opened, job_by_pr),
        # the field's
        _merge_rate(merged + closed, job_by_pr),
        _revert_rate(merged, prs, job_by_pr),
        _rework(merged, job_by_pr),
        *_time_split(merged, job_by_pr, pr_runs),
        *_cost(merged, closed, job_by_pr, pr_runs),
        _finding_resolution(in_window),
        # per phase × model, for routing roles to models
        *_runs_by_phase_model([r for r in runs if win(_ts(r))]),
    ]
    return MetricsReport(days=days, generated_at=now, metrics=metrics)


def _lead_time(merged: list[_PR]) -> Metric:
    rows = [p for p in merged if p.opened]
    hours = lambda ps: [(p.merged - p.opened).total_seconds() / 3600 for p in ps]
    m = Metric("pr_lead_time", "PR lead time open to merge (median)", None, "h", sample=len(rows))
    if not rows:
        m.note = "no merged PR with a recorded open event"
        return m
    m.value = statistics.median(hours(rows))
    m.by_origin = _by(rows, lambda p: p.origin, lambda ps: statistics.median(hours(ps)))
    m.note = f"p90 {_p90(hours(rows)):.1f} h"
    return m


def _outcome_metric(key, title, unit, rows, agg, empty_note) -> Metric:
    m = Metric(key, title, None, unit, sample=len(rows))
    if not rows:
        m.note = empty_note
        return m
    m.value = agg(rows)
    m.by_origin = {"agent": m.value}   # job outcomes are agent work by definition
    m.by_risk = _by(rows, lambda o: o["risk_class"], agg)
    # The harness revision the attempt's last run used: did a rule help?
    m.by_rev = _by(rows, lambda o: f"r{o['rev']}" if o.get("rev") else None, agg)
    return m


def _first_pass(outcomes: list[dict]) -> Metric:
    rows = [o for o in outcomes if o["first_pass"] is not None]
    return _outcome_metric(
        "first_pass", "First-attempt verify pass", "share", rows,
        lambda rs: _share(rs, lambda o: o["first_pass"] == 1), "no outcome with a verify result",
    )


def _ac_coverage(outcomes: list[dict]) -> Metric:
    rows = [o for o in outcomes if o["criteria_total"]]
    return _outcome_metric(
        "ac_coverage", "Acceptance-criteria coverage", "share", rows,
        lambda rs: sum(o["criteria_tested"] or 0 for o in rs) / sum(o["criteria_total"] for o in rs),
        "no outcome with acceptance criteria counted",
    )


def _takeovers(outcomes: list[dict]) -> Metric:
    return _outcome_metric(
        "manual_takeovers", "Manual takeovers (failed jobs)", "count", outcomes,
        # A gate waiting for a person (`blocked`: no analysis, a high-risk
        # change at approval) is the design, and the agent's own <blocked>
        # the right answer to a contradiction — neither is a takeover.
        lambda rs: float(sum(1 for o in rs if o["outcome"] == "failed")),
        "no job outcomes",
    )


def _recurrence(learnings: list[dict], outcomes: list[dict]) -> Metric:
    rules = [lr for lr in learnings if lr["status"] == "merged"]
    m = Metric("finding_recurrence", "Recurrence of a finding after its rule", None, "count", sample=len(rules))
    if not rules:
        m.note = "no merged learnings"
        return m
    m.value = float(sum(
        1 for lr in rules for o in outcomes
        if _ts(o) > _ts(lr) and (lr["finding_class"] in outcome_classes(o)
                                 or lr["finding_class"] in (o["reason"] or ""))
    ))
    m.note = "outcomes after the rule of its finding class (the observer's classes, or named in the reason)"
    return m


def _ci_red(events: list[dict]) -> Metric:
    runs = [
        (e, _payload(e).get("conclusion")) for e in events
        if e["kind"] in ("github.check_suite.completed", "github.workflow_run.completed")
    ]
    runs = [(e, c) for e, c in runs if c]
    red = lambda rs: _share(rs, lambda r: r[1] in _CI_RED)
    m = Metric("ci_red_rate", "CI red rate", None, "share", sample=len(runs))
    if runs:
        m.value = red(runs)
        m.by_origin = _by(runs, lambda r: r[0]["origin"], red)
    else:
        m.note = "no CI completions with a conclusion; "
    fixes = [e for e in events if e["kind"] == "archbot.ci_fix"]
    if fixes:
        ok = sum(1 for e in fixes if _payload(e).get("ok"))
        m.note += f"auto-fix success {ok}/{len(fixes)}"
    else:
        m.note += "auto-fix success needs archbot.ci_fix events"
    return m


def _tokens_per_merge(merged: list[_PR], job_by_pr: dict[str, dict], runs: list[dict]) -> Metric:
    jobs = {job_by_pr[p.url]["job_id"] for p in merged if p.origin == "agent" and p.url in job_by_pr}
    m = Metric("tokens_per_merged_pr", "Tokens per merged agent PR", None, "tokens", sample=len(jobs))
    if not jobs:
        m.note = "no merged agent PR with a recorded job"
        return m
    total = sum(
        r["input_tokens"] + r["output_tokens"] + r["cache_creation"]
        for r in runs if r["job_id"] in jobs
    )
    m.value = total / len(jobs)
    m.by_origin = {"agent": m.value}
    m.note = "input + output + cache creation; cache reads excluded"
    return m


def _size_and_review(merged: list[_PR]) -> Metric:
    big = lambda p: p.size is not None and p.size > SIZE_LIMIT
    unreviewed = lambda p: not any(r < p.merged for r in p.reviews)
    bad = lambda ps: float(sum(1 for p in ps if big(p) or unreviewed(p)))
    m = Metric("size_or_unreviewed", "Size violations and unreviewed merges", None, "PRs", sample=len(merged))
    if not merged:
        m.note = "no merged PRs"
        return m
    m.value = bad(merged)
    m.by_origin = _by(merged, lambda p: p.origin, bad)
    m.note = (f"size > {SIZE_LIMIT} lines: {sum(1 for p in merged if big(p))}, "
              f"merged without review: {sum(1 for p in merged if unreviewed(p))}")
    return m


def _reviews_per_pr(merged: list[_PR]) -> Metric:
    avg = lambda ps: sum(len(p.reviews) for p in ps) / len(ps)
    m = Metric("reviews_per_pr", "Human comments per PR", None, "per PR", sample=len(merged))
    if not merged:
        m.note = "no merged PRs"
        return m
    m.value = avg(merged)
    m.by_origin = _by(merged, lambda p: p.origin, avg)
    m.note = "approximation: submitted reviews per merged PR (reviewer identity and line comments not recorded)"
    return m


def _no_human_start(opened: list[_PR], job_by_pr: dict[str, dict]) -> Metric:
    m = Metric("started_without_human", "Share of PRs started without a human", None, "share", sample=len(opened))
    if not opened:
        m.note = "no opened PRs"
        return m
    m.value = _share(opened, lambda p: p.origin == "agent"
                     and (job_by_pr.get(p.url) or {}).get("tier") in ("chore", "hotfix"))
    m.note = "agent PRs whose job tier skipped the approval gate (chore/hotfix)"
    return m


# ---------------- field metrics ----------------

def _merge_rate(done: list[_PR], job_by_pr: dict[str, dict]) -> Metric:
    return _pr_metric(
        "merge_rate", "Merge rate: merged / (merged + closed)", "share", done,
        lambda ps: _share(ps, lambda p: p.merged is not None), job_by_pr,
        "PRs merged or closed unmerged in the window", "no agent PR merged or closed")


def _reverted(prs: dict[str, _PR]) -> set[str]:
    """URLs of merged PRs that a merged revert PR undid: the number from the
    revert branch (`revert-<n>-...`) or a `#<n>` in the quoted title (a
    `git revert` of a squash merge), else the quoted title matched against
    the repository's merged PRs."""
    repo = lambda url: url.rsplit("/pull/", 1)[0]
    by_title = {(repo(p.url), p.title): p.url for p in prs.values() if p.merged and p.title}
    out: set[str] = set()
    for p in prs.values():
        quoted = _REVERT_TITLE.match(p.title or "")
        if not p.merged or not quoted:
            continue
        n = _REVERT_REF.match(p.head_ref or "") or re.search(r"#(\d+)", quoted.group(1))
        target = (f"{repo(p.url)}/pull/{n.group(1)}" if n
                  else by_title.get((repo(p.url), quoted.group(1))))
        if target != p.url and target in prs and prs[target].merged:
            out.add(target)
    return out


def _revert_rate(merged: list[_PR], prs: dict[str, _PR], job_by_pr: dict[str, dict]) -> Metric:
    reverted = _reverted(prs)
    return _pr_metric(
        "revert_rate", "Reverted merged PRs", "share", merged,
        lambda ps: _share(ps, lambda p: p.url in reverted), job_by_pr,
        'merged PRs that a merged `Revert "..."` PR undid', "no merged agent PR")


def _rework(merged: list[_PR], job_by_pr: dict[str, dict]) -> Metric:
    return _pr_metric(
        "rework_rate", "Merged PRs reworked after opening", "share", merged,
        lambda ps: _share(ps, lambda p: p.pushes > 0), job_by_pr,
        "a push after the PR opened: agent revision, CI fix or human commit", "no merged agent PR")


def _time_split(merged: list[_PR], job_by_pr: dict[str, dict],
                pr_runs: dict[str, list[dict]]) -> list[Metric]:
    """Time to merge split in two: the agent's own run time per merged agent
    PR (every run of its job: plan, implement, fix turns, review, revisions)
    and the review wait, open to merge minus the agent runs in between."""
    rows = [p for p in merged if p.origin == "agent" and p.opened and p.url in pr_runs]
    hours = lambda runs: sum(r["duration_ms"] or 0 for r in runs) / 3_600_000
    agent = lambda p: hours(pr_runs[p.url])
    wait = lambda p: max(0.0, (p.merged - p.opened).total_seconds() / 3600 - hours(
        r for r in pr_runs[p.url] if p.opened < _ts(r) <= p.merged))
    median = lambda f: lambda ps: statistics.median(f(p) for p in ps)
    empty = "no merged agent PR with a recorded job"
    return [
        _pr_metric("agent_time", "Agent time per merged PR (median)", "h", rows, median(agent),
                   job_by_pr, "the job's run durations; verify commands and queue time excluded",
                   empty),
        _pr_metric("review_wait", "Review wait open to merge (median)", "h", rows, median(wait),
                   job_by_pr, "open to merge minus the agent's runs in between", empty),
    ]


def _cost(merged: list[_PR], closed: list[_PR], job_by_pr: dict[str, dict],
          pr_runs: dict[str, list[dict]]) -> list[Metric]:
    rows = lambda ps: [p for p in ps if p.origin == "agent" and p.url in pr_runs]
    mean = lambda ps: sum(r["cost_usd"] or 0 for p in ps for r in pr_runs[p.url]) / len(ps)
    note = "the job's run costs as the CLI reports them (notional on a subscription)"
    return [
        _pr_metric("cost_per_merged_pr", "Cost per merged agent PR", "USD", rows(merged), mean,
                   job_by_pr, note, "no merged agent PR with a recorded job"),
        _pr_metric("cost_per_closed_pr", "Cost per closed unmerged agent PR", "USD", rows(closed),
                   mean, job_by_pr, note, "no agent PR closed unmerged with a recorded job"),
    ]


def _finding_resolution(events: list[dict]) -> Metric:
    """Share of review findings acted on before the merge (the field's
    resolution rate, a reviewer-precision signal) over the window's merges:
    `by_origin` splits the bot's self-review (agent) from the mandatory
    review of human / tool PRs."""
    merges = [e for e in events if e["kind"] == "archbot.finding_resolution"]
    rows = [(e["origin"], f) for e in merges for f in _payload(e).get("findings", [])]
    share = lambda rs: _share(rs, lambda r: r[1]["resolved"])
    m = Metric("finding_resolution", "Review findings resolved by merge", None, "share",
               sample=len(rows))
    if not rows:
        m.note = "no merged PR with recorded review findings"
        return m
    m.value = share(rows)
    m.by_origin = _by(rows, lambda r: r[0], share)
    m.by_severity = _by(rows, lambda r: r[1].get("severity"), share)
    m.note = (f"{len(merges)} merged PRs; resolved = the merged head changed the flagged file "
              "at or near the flagged line since the reviewed commit")
    return m


def _runs_by_phase_model(runs: list[dict]) -> list[Metric]:
    """The window's agent runs (`runs` rows) per phase × model: the share the
    CLI reported successful, and the mean cost of the runs that report one.
    Runs interrupted for steering are neither a pass nor a failure."""
    done = [r for r in runs if r["error"] != "steered"]
    costed = [r for r in runs if r["cost_usd"] is not None]
    key = lambda r: f"{r['phase']}/{r['model'] or 'default'}"
    out = []
    for name, title, unit, rows, agg, note in (
        ("run_pass_rate", "Run pass rate by phase and model", "share", done,
         lambda rs: _share(rs, lambda r: r["ok"] == 1),
         "runs the CLI reported successful; runs interrupted for steering excluded"),
        ("run_cost", "Cost per run by phase and model", "USD", costed,
         lambda rs: sum(r["cost_usd"] for r in rs) / len(rs),
         "the CLI's reported cost (notional on a subscription); runs without one excluded"),
    ):
        m = Metric(name, title, None, unit, sample=len(rows), note=note if rows else "no agent runs")
        if rows:
            m.value = agg(rows)
            m.by_origin = {"agent": m.value}
            m.by_phase_model = _by(rows, key, agg)
        out.append(m)
    return out


# ---------------- loop closed ----------------

def loop_closed(report: MetricsReport, baseline: MetricsReport | None = None) -> tuple[bool, list[str]]:
    """The plan's definition with its producer-less parts replaced or dropped:
    the revert rate on agent origin does not exceed human (in place of change
    failure and escaped defects), finding recurrence is falling, lead time and
    human correction are below baseline (the criteria-vs-UAT threshold is
    gone), with a sample of at least `MIN_MERGES` merges — the thresholds are
    hypotheses, not external baselines. Trends and baselines need an earlier
    report (`baseline`). Returns (closed, reasons it is not)."""
    reasons: list[str] = []

    m = report.get("revert_rate")
    agent, human = m.by_origin.get("agent"), m.by_origin.get("human")
    if m.value is None:
        reasons.append(f"{m.title}: no data ({m.note})")
    elif agent is None or human is None:
        reasons.append(f"{m.title}: no agent/human split")
    elif agent > human:
        reasons.append(f"{m.title}: agent {agent:.2f} exceeds human {human:.2f}")

    for key, rule in (("finding_recurrence", "falling"), ("pr_lead_time", "below baseline"),
                      ("human_correction", "below baseline")):
        m = report.get(key)
        if m.value is None:
            reasons.append(f"{m.title}: no data ({m.note})")
        elif baseline is None or baseline.get(key).value is None:
            reasons.append(f"{m.title}: needs a baseline report to check '{rule}'")
        elif m.value >= baseline.get(key).value and not (key == "finding_recurrence" and m.value == 0):
            reasons.append(f"{m.title}: not {rule} ({_fmt(m.value)} vs {_fmt(baseline.get(key).value)})")

    merges = report.get("size_or_unreviewed").sample
    if merges < MIN_MERGES:
        reasons.append(f"sample: {merges} merges, needs {MIN_MERGES}")
    return not reasons, reasons


# ---------------- weekly retro ----------------

async def retro(es, store, instance, days: int = 7) -> str:
    """Weekly retro: these metrics, the observer's report over the same
    window, its learnings, the rules flagged for retirement that still wait
    for a person (the `rule_retire` suggestions, learned_rules.retire_rules) and
    the open work candidates."""
    report = await observe(es, store, instance, days=days)
    metrics = await compute(es, days=days)
    open_c = [c for c in await es.candidates(since=utcnow() - timedelta(days=days))
              if c["status"] == "open"]
    learn = await es.learnings(since=utcnow() - timedelta(days=days))
    out = [f"# Factory retro — last {days} days", "", metrics.to_markdown(), "",
           report.to_markdown(), "## Learnings in the window", ""]
    out += [f"- [{lr['status']}] {lr['finding_class']}: {lr['summary']}"
            for lr in learn] or ["- none"]
    out += ["", "## Rules to consider retiring (open suggestions)", ""]
    out += [f"- #{s['id']} {s['title']} {s['summary']}" for s in await es.suggestions(status="new")
            if s["kind"] == "rule_retire"] or ["- none"]
    out += ["", "## Open work candidates (triage)", ""]
    out += [f"- #{c['id']} {c['title']} ({c['source']})" for c in open_c] or ["- none"]
    return "\n".join(out) + "\n"
