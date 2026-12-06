"""The intelligence loops (policy `[insights]`) — read-only agents that look
across the whole project and fill a suggestion inbox; people decide.

- Nightly scan (`scan`, role `scanner`, a cheap model): every open issue of
  the project, looking ONLY for technical harmony problems the tracker does
  not show by itself — issues that contradict each other, duplicate work,
  cross-repository inconsistencies, architectural risks. Findings become
  suggestions (one per fingerprint per week).
- Deep analysis (`deep_analysis`, role `deep_analyst`, rare, high effort):
  on request from the inbox (or automatically above a severity), a
  read-only dive into the issues involved and the repositories they touch,
  ending in a report with concrete recommendations. Capped per day.
- Weekly insights (`weekly_insights`, role `insight`): hypotheses from the
  metrics, the observer and the PR history ("payment module: 5 hotfixes in
  3 weeks, low test coverage — dig?"), also into the inbox.
- Accepting a suggestion turns it into a tracker issue or a wiki page;
  dismissing it is recorded (both feed the metrics).

Agents only read and report; every write is the orchestrator's, dry-run
gated, and the pause switch / daily token ceiling stop every loop.

Every loop runs per project, in its scope (project_scope.scope: its policy,
roles, tracker keys and repos): loop job ids `insight:<name>@<project>`,
suggestions carry the project. Deep dives and acceptance run in the item's
project — an item without one (an installation-wide suggestion) in the
first project (`item_project`, which learned_rules.py uses for learnings).
The life of a learned rule (drafts, applying, retirement) is learned_rules.py.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta

from . import analyst_run, project_scope, redact
from .analyst_findings import DRAFT_CONTRACT, SEVERITIES, clean_draft, evidence, parse_findings
from .confluence_storage import markdown_to_storage
from .metrics import compute
from .models import Phase, utcnow
from .observer import observe

log = logging.getLogger(__name__)

_REPORT_RE = re.compile(r"<report>\s*(.*?)\s*</report>", re.DOTALL | re.IGNORECASE)
_DRAFT_RE = re.compile(r"<draft>\s*(.*?)\s*</draft>", re.DOTALL | re.IGNORECASE)

SCAN_SYSTEM = (
    "You review the open issues of a software project as its most senior "
    "engineer. Look ONLY for technical harmony problems the issue tracker does "
    "not show by itself: issues that contradict each other, duplicated or "
    "overlapping work, changes in one repository that the issues of another "
    "repository will break or ignore, architectural risks across the system. "
    "Ignore process hygiene (estimates, missing fields, status). Report only "
    "what you can support with the issue texts. Output contract (parsed by a "
    "machine): a <findings> block holding a JSON array; each item "
    '{"kind": "conflict|duplicate|cross_repo|risk", "severity": "low|medium|high", '
    '"title": "...", "issues": ["KEY-1", ...], "repos": ["repo-key", ...], '
    '"why": "two or three sentences",' + DRAFT_CONTRACT + '}. An empty array when nothing stands out.'
)

DEEP_SYSTEM = (
    "You are the deep analyst of a software factory. A finding about several "
    "issues was flagged; investigate it thoroughly before anyone acts: read the "
    "issues, then the code of the repositories involved (mounted read-only, "
    "paths in the prompt). Reason step by step about what is really going on, "
    "what breaks if nothing changes, and what to do. Never modify files. "
    "Answer with a <report> block in markdown: ## Finding, ## Evidence (file "
    "paths, issue keys), ## Impact, ## Recommendation (concrete steps, which "
    "issue/repo each touches), ## Confidence (low|medium|high and why). Then, when your investigation changes "
    "what should be filed, a <draft> block holding the JSON object "
    '{"title": "...", "description": "markdown with the problem, what to do, acceptance '
    'criteria, evidence lines"} that replaces the finding\'s draft.'
)

INSIGHT_SYSTEM = (
    "You are the factory's analyst. From the metrics, the failure classes and "
    "the delivery history below, find the few patterns worth a human's "
    "attention this week: areas that keep breaking, slowing down or escaping "
    "review, and what might be behind it. Hypotheses must cite the numbers "
    "they rest on. Output contract: a <findings> block with a JSON array; each "
    'item {"kind": "trend|risk|quality|speed", "severity": "low|medium|high", '
    '"title": "...", "issues": [], "repos": ["repo-key", ...], "why": "evidence",' + DRAFT_CONTRACT + '}.'
)

CRITICAL_SYSTEM = (
    "You are the software factory's WEEKLY CRITICAL REVIEW. Below is every open finding of "
    "the project. Read them all, A to Z, and check each against the issue tracker with your "
    "live read-only tools (jira_search, jira_issue, confluence_page) and against the "
    "knowledge folder: is it still true, is it already handled, how bad is it. Report ONLY a "
    "finding that is CRITICAL: within days it can cause a production outage, data loss or "
    "corruption, a security or privacy breach, or a money, legal or contractual consequence "
    "— and you verified it with concrete evidence (issue keys and their current state, "
    "file:line, the Slack channel and day). Important, risky, a coordination gap, an open "
    "question: NOT critical. When in doubt it is not critical; most weeks nothing is. "
    "Also name every finding that is no longer valid — the issues it names are done or "
    "cancelled, the problem is fixed, or it is overtaken by later decisions — only with "
    "evidence from the tracker. Output contract (STRICT — parsed by a machine): at most "
    'three blocks <critical id="<finding id>"> with the sections ## What, ## Why critical, '
    "## Evidence, ## Suggested action — short, for a manager — </critical>; one line "
    '<stale id="<finding id>">why, with the issue keys and their state</stale> per finding '
    "no longer valid; or the single word NONE."
)

CRITICAL_CHECK_SYSTEM = (
    "You independently verify ONE claim that a finding is critical. Check it against the "
    "issue tracker with your live read-only tools and against the knowledge folder. "
    "Confirm only when the evidence holds today, nothing already handles it, and it can "
    "within days cause a production outage, data loss, a security or privacy breach, or a "
    "money, legal or contractual consequence. Otherwise refute it — a false alarm to "
    "management costs more than a missed week. Answer "
    "<verdict>confirmed|refuted</verdict> and <reason>one or two sentences</reason>."
)

_CRITICAL_RE = re.compile(r'<critical\s+id="?(\d+)"?\s*>\s*(.*?)\s*</critical>', re.DOTALL | re.IGNORECASE)
_STALE_RE = re.compile(r'<stale\s+id="?(\d+)"?\s*>\s*(.*?)\s*</stale>', re.DOTALL | re.IGNORECASE)
_VERDICT_RE = re.compile(r"<verdict>\s*(confirmed|refuted)\s*</verdict>", re.IGNORECASE)
# The weekly review claims at most this many critical findings.
_CRITICAL_MAX = 3

OVERSEE_SYSTEM = (
    "You are the software factory's NIGHT OVERSEER. Below are yesterday's notes of every "
    "Slack channel the bot is in and the suggestions already open. Check what the team "
    "discussed against the issue tracker with your live read-only tools (jira_search, "
    "jira_issue, confluence_page) — search before you claim an issue is missing. Report "
    "only what a person should act on: missing_issue (a problem, request or decision "
    "discussed in Slack that no open issue covers — its draft is the issue to file), "
    "issue_update (Slack holds information an open issue lacks — name the issue; the "
    "draft's description is what to add), conflict (channels or issues that contradict "
    "each other), forgotten (asked or promised in Slack, no follow-up, no issue). Never "
    "repeat an open suggestion. Output contract (STRICT — parsed by a machine): a "
    "<findings> block holding a JSON array; each item "
    '{"kind": "missing_issue|issue_update|conflict|forgotten", "severity": '
    '"low|medium|high", "title": "...", "issues": ["KEY-1", ...], "repos": [], '
    '"why": "two or three sentences naming the channel and the day",' + DRAFT_CONTRACT + '}. '
    "An empty array when nothing stands out."
)


def _with_language(system: str, engine) -> str:
    return (f"{system} Write every free text of your answer in {engine.profile.language}: each "
            "item's title, why and report, and the draft's title and description; JSON keys, "
            "enum values, issue keys and code identifiers stay as they are.")


def item_project(projects, item: dict) -> str:
    """The project of a suggestion or learning; one without (the
    installation's, or none known) is the first project's."""
    return item.get("project") or projects.keys()[0]


async def critical_review(engine) -> list[int]:
    """The weekly critical review (agent step `critical-review`, Mondays):
    every open finding of the project, A to Z, checked by the deep-analyst
    role against the live tracker (read-only tools) and the knowledge
    folder; at most `_CRITICAL_MAX` it calls critical — an outage, data
    loss, a breach or a money / legal consequence within days, with
    evidence — each verified by a fresh run that sees only the claim
    (`_confirmed`); only the confirmed ones are posted, once each, to the
    project's `[slack] critical_channel`. Silence is the usual outcome. The
    findings it calls no longer valid (`<stale>`, with the tracker's
    evidence) are listed in the project's alert channel — reported, never
    closed: a person decides each (its Slack thread, the inbox). Returns
    the finding ids posted as critical."""
    cfg, es = engine.profile.slack, engine.events
    if not (cfg.critical_channel and engine.slack.enabled()):
        return []
    if braked := await engine.brakes():
        log.info("critical review skipped: %s", braked)
        return []
    open_ = [s for s in await es.suggestions(project=engine.project_key(), limit=1000)
             if s["status"] not in ("accepted", "dismissed")]
    if not open_:
        return []
    by_id = {s["id"]: s for s in open_}
    prompt = (f"Open findings ({len(open_)}):\n\n"
              + "\n\n".join(f"### #{s['id']} [{s['severity']}] {s['kind']}: {s['title']}\n"
                             f"{(s['summary'] or '')[:800]}"
                             + (f"\nIssues: {', '.join(s['evidence'].get('issues') or [])}"
                                if s["evidence"].get("issues") else "")
                             for s in open_)
              + f"\n\nJira projects: {', '.join(engine.profile.tracker.project_keys) or 'none'}.")
    job = analyst_run.loop_job(f"critical-{utcnow():%Y%m%d}", "Weekly critical review")
    await engine.store.save(job)
    async with engine.live_tools() as tools:
        result = await analyst_run.run(engine, job, "deep_analyst",
                                       f"{CRITICAL_SYSTEM} Write in {engine.profile.language}.",
                                       engine.slack.mask(prompt),
                                       analyst_run.workdir(engine, "critical"), effort="high",
                                       phase="critical_review", tools=tools)
    job.phase = Phase.DONE if result.ok else Phase.ERROR
    await engine.store.save(job)
    claims = [(int(m.group(1)), m.group(2).strip()) for m in _CRITICAL_RE.finditer(result.text or "")
              if result.ok and int(m.group(1)) in by_id][:_CRITICAL_MAX]
    posted = []
    msgs = engine.profile.messages
    for sid, claim in claims:
        if await engine.store.get_setting(f"critical:{sid}") is not None:
            continue                                   # posted once; it is known
        if not await _confirmed(engine, by_id[sid], claim):
            continue
        await engine.slack.client.post(
            cfg.critical_channel, f"{msgs.critical_title.format(id=sid, title=by_id[sid]['title'])}"
            f"\n\n{claim}\n\n_{msgs.critical_note.format(id=sid)}_")
        await engine.store.set_setting(f"critical:{sid}", {"at": utcnow().isoformat()})
        posted.append(sid)
    stale = {int(m.group(1)): " ".join(m.group(2).split())[:400]
             for m in _STALE_RE.finditer(result.text or "") if result.ok and int(m.group(1)) in by_id}
    if stale and cfg.channel:
        lines = "\n".join(f"• #{sid} {by_id[sid]['title']}: {why}" for sid, why in stale.items())
        await engine.slack.client.post(cfg.channel, f"{msgs.stale_findings}\n{lines}")
    await engine.record(es.record_event(
        "archbot", "archbot.critical_review", origin="agent",
        payload={"open": len(open_), "claimed": [sid for sid, _ in claims], "posted": posted,
                 "stale": sorted(stale)}))
    return posted


async def _confirmed(engine, s: dict, claim: str) -> bool:
    """A fresh read-only run that sees one finding and the claim that it is
    critical: True only on a parsed `confirmed`; a failed or malformed check
    is no confirmation."""
    job = analyst_run.loop_job(f"critical-check-{s['id']}", f"Critical check #{s['id']}")
    await engine.store.save(job)
    prompt = f"Finding #{s['id']}: {s['title']}\n\n{s['summary'] or ''}\n\nThe claim that it is critical:\n\n{claim}"
    async with engine.live_tools() as tools:
        result = await analyst_run.run(engine, job, "deep_analyst", CRITICAL_CHECK_SYSTEM,
                                       engine.slack.mask(prompt),
                                       analyst_run.workdir(engine, "critical"),
                                       phase="critical_check", tools=tools)
    job.phase = Phase.DONE if result.ok else Phase.ERROR
    await engine.store.save(job)
    m = _VERDICT_RE.search(result.text or "") if result.ok else None
    return bool(m) and m.group(1).lower() == "confirmed"


def _decide_hint(engine) -> str:
    """How a finding's Slack thread decides it: by a reply word when the
    project's `[slack]` names them, else in the dashboard inbox."""
    cfg, msgs = engine.profile.slack, engine.profile.messages
    if cfg.finding_file_words and cfg.finding_dismiss_words:
        return msgs.finding_hint.format(file=cfg.finding_file_words[0], dismiss=cfg.finding_dismiss_words[0])
    return msgs.finding_hint_inbox


async def oversee(engine, day=None) -> list[int]:
    """The night overseer (agent step `oversee`, after the Slack notes): the
    channels' notes of `day` (default yesterday, the instance's time zone)
    and the open suggestions, checked against the tracker with the live
    read-only tools by the scanner role; its findings — each with a Jira
    draft — into the suggestion inbox (`overseer`), a high one also as an
    `insight_high` alert. Issue keys outside the project's are dropped."""
    braked = await engine.brakes()
    if braked:
        log.info("oversee skipped: %s", braked)
        return []
    es, hub = engine.events, engine.slack
    day = day or datetime.now(engine.instance.tz).date() - timedelta(days=1)
    notes = await es.slack_notes(day.isoformat())
    if not notes:
        return []
    keys = engine.profile.tracker.project_keys
    open_ = [s for s in await es.suggestions(project=engine.project_key())
             if s["status"] not in ("accepted", "dismissed")]
    prompt = (f"Slack notes of {day} ({len(notes)} channel(s)):\n\n"
              + "\n\n".join([f"### #{await hub.name(n['channel'], lookup=False)}\n{n['text']}" for n in notes])
              + "\n\nOpen suggestions (do not repeat):\n"
              + ("\n".join(f"- #{s['id']} {s['kind']}: {s['title']}" for s in open_[:100]) or "- none")
              + f"\n\nJira projects: {', '.join(keys) or 'none'}.")
    job = analyst_run.loop_job(f"oversee-{day:%Y%m%d}", "Night overseer")
    await engine.store.save(job)
    async with engine.live_tools() as tools:
        result = await analyst_run.run(engine, job, "scanner",
                                       _with_language(OVERSEE_SYSTEM, engine), hub.mask(prompt),
                                       analyst_run.workdir(engine, "oversee"), phase="oversee",
                                       tools=tools)
    job.phase = Phase.DONE if result.ok else Phase.ERROR
    await engine.store.save(job)
    added = []
    for f in parse_findings(result.text if result.ok else "", None, None):
        f["issues"] = [k for k in f["issues"] if k.rpartition("-")[0] in keys]
        sid = await es.add_suggestion(
            "overseer", f["kind"], f["title"], summary=f["why"], severity=f["severity"],
            evidence=evidence(f), fingerprint=f"overseer:{f['kind']}:{f['title']}",
            project=engine.project_key())
        if not sid:
            continue
        added.append(sid)
        if f["severity"] == "high":
            head = engine.profile.messages.finding_overseer.format(id=sid, kind=f["kind"], title=f["title"])
            await engine.slack.alert(
                "insight_high", f"{head}\n{f['why']}\n{_decide_hint(engine)}", f"suggestion:{sid}")
    await engine.record(engine.events.record_event(
        "archbot", "archbot.oversee", origin="agent",
        payload={"day": day.isoformat(), "channels": len(notes), "new": len(added)}))
    return added


async def scan(engine) -> list[int]:
    pol = engine.policy.insights
    if not pol.scan:
        return []
    braked = await engine.brakes()
    if braked:
        log.info("scan skipped: %s", braked)
        return []
    keys = engine.profile.tracker.project_keys
    jql = pol.scan_jql or (
        f"project in ({', '.join(keys)}) AND statusCategory != Done ORDER BY updated DESC")
    async with engine.tracker_factory() as tr:
        issues = await tr.search(jql, pol.scan_limit)
    if not issues:
        return []
    lines = []
    for it in issues:
        desc = redact.mask(it["description"], engine.privacy)[0].replace("\n", " ")[:400]
        lines.append(f"{it['key']} | {it['type']} | {it['status']} | parent {it.get('parent') or '-'} "
                     f"| repos {','.join(it['components']) or '-'} | {it['summary']} — {desc}")
    known_repos = {r.key for r in engine.project_repos()}
    prompt = (f"Open issues ({len(issues)}), one per line: KEY | type | status | parent | repos | "
              "summary — description.\n\n" + "\n".join(lines)
              + f"\n\nRepositories of the system: {', '.join(sorted(known_repos))}.")
    job = analyst_run.loop_job(f"scan-{utcnow():%Y%m%d}", "Nightly technical scan")
    await engine.store.save(job)
    result = await analyst_run.run(engine, job, "scanner", _with_language(SCAN_SYSTEM, engine),
                                   prompt, analyst_run.workdir(engine, "scan"))
    job.phase = Phase.DONE if result.ok else Phase.ERROR
    await engine.store.save(job)
    found = parse_findings(result.text if result.ok else "", {i["key"] for i in issues}, known_repos)
    added = []
    for f in found:
        sid = await engine.events.add_suggestion(
            "scanner", f["kind"], f["title"], summary=f["why"], severity=f["severity"],
            evidence=evidence(f),
            fingerprint=f"scanner:{f['kind']}:{','.join(f['issues'])}",
            project=engine.project_key())
        if not sid:
            continue
        added.append(sid)
        if f["severity"] == "high":
            msgs = engine.profile.messages
            head = msgs.finding_suggestion.format(id=sid, kind=f["kind"], title=f["title"])
            issues = msgs.finding_issues.format(issues=", ".join(f["issues"]))
            await engine.slack.alert(
                "insight_high", f"{head}\n{f['why']}\n{issues} {_decide_hint(engine)}", f"suggestion:{sid}")
    await engine.record(engine.events.record_event(
        "archbot", "archbot.scan", origin="agent",
        payload={"issues": len(issues), "findings": len(found), "new": len(added)}))
    if pol.auto_deep_dive_severity:
        for sid in added:
            s = await engine.events.suggestion(sid)
            if SEVERITIES.index(s["severity"]) >= SEVERITIES.index(pol.auto_deep_dive_severity):
                await deep_dive(engine, sid, actor="factory")
    return added


async def deep_dive(engine, sid: int, actor: str) -> str:
    """A deep analysis of suggestion `sid`, in its project."""
    s = await engine.events.suggestion(sid)
    if s is None:
        return "unknown suggestion"
    with project_scope.scope(item_project(engine.projects, s)):
        return await _deep_dive(engine, s, actor)


async def _deep_dive(engine, s: dict, actor: str) -> str:
    sid = s["id"]
    pol = engine.policy.insights
    if not pol.deep_analysis:
        return "deep analysis is off"
    braked = await engine.brakes()
    if braked:
        return braked
    midnight = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    if await engine.events.count_since("archbot.deep_dive", midnight) >= pol.deep_analysis_per_day:
        return f"the daily deep-analysis cap ({pol.deep_analysis_per_day}) is reached"
    if s["status"] == "accepted":
        return f"already filed: {s['outcome']}"
    await _set_status(engine, sid, "deep_dive")
    ev = s["evidence"]
    own = {r.key for r in engine.project_repos()}          # the project's repos only
    texts, repo_keys = [], [k for k in ev.get("repos") or [] if k in own]
    async with engine.tracker_factory() as tr:
        for key in (ev.get("issues") or [])[:8]:
            try:
                it = engine.mask_issue(await tr.get_issue(key))
            except Exception as exc:  # noqa: BLE001
                texts.append(f"{key}: (unreadable: {exc})")
                continue
            texts.append(f"### {it.identifier} — {it.title}\n{it.description[:4000]}")
            repo_keys += [c for c in it.components if c in own]
    snapshots: dict[str, str] = {}
    workdir = analyst_run.workdir(engine, f"deep-{sid}")
    try:
        for key in list(dict.fromkeys(repo_keys))[:4]:
            try:
                snapshots[key] = await engine.sandbox.prepare_snapshot(engine.registry.get(key), f"insight-{sid}")
            except Exception as exc:  # noqa: BLE001
                log.warning("deep dive %s: repo %s not mounted: %s", sid, key, exc)
        prompt = (f"Finding ({s['kind']}, {s['severity']}): {s['title']}\n\n{s['summary']}\n\n"
                  "Issues involved:\n\n" + "\n\n".join(texts)
                  + "\n\nRepositories mounted read-only: "
                  + (", ".join(f"{k} at /repos/{k}" if engine.settings.run_agent_in_container
                               else f"{k} at {p}" for k, p in snapshots.items()) or "none"))
        job = analyst_run.loop_job(f"deep-{sid}", s["title"])
        await engine.store.save(job)
        result = await analyst_run.run(engine, job, "deep_analyst",
                                       _with_language(DEEP_SYSTEM, engine), prompt, workdir,
                                       related=snapshots, effort="high")
        job.phase = Phase.DONE if result.ok else Phase.ERROR
        await engine.store.save(job)
        if not result.ok:
            await _set_status(engine, sid, "new")
            return f"deep analysis failed: {result.error}"
        m = _REPORT_RE.search(result.text or "")
        fields = {"report": (m.group(1) if m else result.text or "")[:60_000]}
        d = _DRAFT_RE.search(result.text or "")
        try:
            draft = clean_draft(json.loads(d.group(1))) if d else None
        except json.JSONDecodeError:
            draft = None
        if draft:                          # the deep dive refines the draft
            fields["evidence"] = {**ev, "draft": draft}
        await _set_status(engine, sid, "reported", **fields)
        await engine.record(engine.events.record_event(
            "archbot", "archbot.deep_dive", origin="agent",
            payload={"suggestion": sid, "actor": actor, "repos": list(snapshots)}))
        return "reported"
    finally:
        for path in snapshots.values():
            await engine.sandbox.cleanup(path)


async def weekly(engine) -> list[int]:
    pol = engine.policy.insights
    if not pol.weekly_insights or await engine.brakes():
        return []
    metrics = await compute(engine.events, days=30)
    report = await observe(engine.events, engine.store, engine.instance, days=7)
    key = engine.project_key()
    per_repo: dict[str, dict] = {}
    for e in await engine.events.events(since=utcnow() - timedelta(days=30),
                                        kind_prefix="github.pull_request.closed", limit=5000):
        p = json.loads(e["payload"] or "{}")
        if not p.get("merged") or engine.registry.project_of(e["repo"] or "") not in (None, key):
            continue                       # another project's repository
        r = per_repo.setdefault(e["repo"] or "?", {"merged": 0, "lines": 0})
        r["merged"] += 1
        r["lines"] += (p.get("additions") or 0) + (p.get("deletions") or 0)
    prompt = (metrics.to_markdown() + "\n\n" + report.to_markdown()
              + "\n\nMerged PRs per repository (30 days): " + json.dumps(per_repo))
    job = analyst_run.loop_job(f"insight-{utcnow():%Y%m%d}", "Weekly insights")
    await engine.store.save(job)
    result = await analyst_run.run(engine, job, "insight", _with_language(INSIGHT_SYSTEM, engine),
                                   prompt, analyst_run.workdir(engine, "insight"))
    job.phase = Phase.DONE if result.ok else Phase.ERROR
    await engine.store.save(job)
    added = []
    for f in parse_findings(result.text if result.ok else "", None, None):
        sid = await engine.events.add_suggestion(
            "insight", f["kind"], f["title"], summary=f["why"], severity=f["severity"],
            evidence=evidence(f), project=key)
        if sid:
            added.append(sid)
    await engine.record(engine.events.record_event(
        "archbot", "archbot.insights", origin="agent", payload={"new": len(added)}))
    return added


async def _set_status(engine, sid: int, status: str, **fields) -> None:
    """A suggestion's status (and `fields`), never over "accepted": a filed
    finding stays filed — a deep dive finishing after it only adds its
    report."""
    s = await engine.events.suggestion(sid)
    if s is not None and s["status"] != "accepted":
        fields["status"] = status
    if fields:
        await engine.events.update_suggestion(sid, **fields)


async def accept(engine, sid: int, action: str, actor: str) -> str:
    """Turn a suggestion into a tracker issue (`issue`) or a wiki page
    (`page`), in its project. Returns what was created (or why not). Once:
    an accepted suggestion is never filed again, two clicks at once
    included."""
    async with engine.accepting:
        s = await engine.events.suggestion(sid)
        if s is None:
            return "unknown suggestion"
        if s["status"] == "accepted":
            return f"already accepted: {s['outcome']}"
        with project_scope.scope(item_project(engine.projects, s)):
            return await _accept(engine, s, action, actor)


async def _accept(engine, s: dict, action: str, actor: str) -> str:
    sid = s["id"]
    pol = engine.policy.insights
    draft = clean_draft(s["evidence"].get("draft"))
    title = draft["title"] if draft else s["title"]
    body = (draft["description"] if draft
            else (s["report"] or s["summary"] or "") + f"\n\n{engine.profile.messages.finding_evidence} "
            + json.dumps(s["evidence"]))
    created = None
    if action == "issue":
        project = pol.accept_project or next(iter(engine.profile.tracker.project_keys), "")
        async with engine.tracker_factory() as tr:
            created = await tr.create_issue(project, pol.accept_issue_type, title, body,
                                            labels=["archbot-insight"])
    elif action == "page":
        fmt = engine.profile.analysis
        if fmt is None or not fmt.root_page_id:
            return "no analysis space / root page configured"
        async with engine.confluence_factory() as cf:
            root = await cf.get_page(fmt.root_page_id)
            page = await cf.create_page(root.space_id, root.id,
                                        f"{engine.instance.name} insight #{sid} · {s['title']}",
                                        markdown_to_storage(body))
            created = page.url if page else None
    else:
        return "unknown action"
    await engine.events.update_suggestion(sid, status="accepted",
                                          outcome=created or f"[dry_run] {action}")
    await engine.record(engine.events.record_event(
        "archbot", "archbot.suggestion_accepted", origin="human",
        payload={"suggestion": sid, "action": action, "actor": actor, "created": created}))
    return created or f"[dry_run] {action} not created"


async def dismiss(engine, sid: int, actor: str) -> str | None:
    """Dismiss a suggestion — never one already filed (its issue stands, and
    a dismissed one could be filed again): returns what it was filed as,
    else None."""
    s = await engine.events.suggestion(sid)
    if s is not None and s["status"] == "accepted":
        return s["outcome"] or "?"
    await engine.events.update_suggestion(sid, status="dismissed")
    await engine.record(engine.events.record_event(
        "archbot", "archbot.suggestion_dismissed", origin="human",
        payload={"suggestion": sid, "actor": actor}))
    return None
