"""The life of a learned rule, per project: from a proposed learning (the
observer's failure class) to a rule in the harness, and out again.

- Rule drafts (`draft_rules`, role `insight`, low effort; nightly after the
  observer): a proposed learning becomes a short rule and its target file
  (`rules/<name>.md`, new or existing). Applying it (`apply_learning`, a
  human's click or `archbot apply-learning`) first replays past failures
  against the candidate revision (replay.py) and goes on only when that is
  regression-free and catches a failure of the learning's class; then it is
  a new harness revision authored `learning:<id>`, used from the next run
  on, the rule carrying a `prevents: <failure class>` line, and the learning
  becomes `merged`. `force` applies without the replay (said in the
  revision's reason).
- Rule retirement (`retire_rules`, weekly with the insights, code only):
  every rule of the active revision is measured against what is recorded
  (rule_telemetry); one no role loads, or one whose failure class did not
  get rarer per job since it was applied (enough days and jobs only),
  becomes a `rule_retire` suggestion in the inbox (insights.py). A person
  removes it as a new revision, or dismisses the flag.

Drafts and applications run in the learning's project (one without — its
jobs gone — in the first project, `insights.item_project`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta

from . import analyst_run, project_scope, replay
from .agent_roles import PROJECT_ROLES, ROLE_FACTS
from .harness import HarnessError, appended, validate
from .insights import item_project
from .models import Phase, utcnow
from .observer import job_classes

log = logging.getLogger(__name__)


RULE_SYSTEM = (
    "You maintain the rules the coding agents of a software factory follow. A "
    "failure class keeps recurring; turn it into ONE short, concrete rule that "
    "would have prevented it — an instruction an agent can act on, not a story "
    "of the incident. Prefer extending an existing rule file the affected "
    "agents already see; start a new file only when none fits, and never "
    "repeat what a rule already says. Output contract (parsed by a machine): "
    "<rule_file>rules/<name>.md</rule_file> (lowercase letters, digits, "
    "hyphens) and <rule>the rule in markdown, a few lines at most</rule>."
)

_RULE_FILE_RE = re.compile(r"<rule_file>\s*(.*?)\s*</rule_file>", re.DOTALL | re.IGNORECASE)
_RULE_RE = re.compile(r"<rule>\s*(.*?)\s*</rule>", re.DOTALL | re.IGNORECASE)
_RULE_PATH_RE = re.compile(r"rules/[a-z0-9][a-z0-9-]*\.md")
_RULE_MAX_CHARS = 2000
_DRAFTS_PER_RUN = 5


def parse_rule(text: str) -> tuple[str, str] | None:
    """The drafted (rules file, rule) from an agent's answer; None when the
    answer breaks the contract (no rule, a file outside rules/<name>.md)."""
    path, rule = _RULE_FILE_RE.search(text or ""), _RULE_RE.search(text or "")
    if not (path and rule and _RULE_PATH_RE.fullmatch(path.group(1)) and rule.group(1).strip()):
        return None
    return path.group(1), rule.group(1).strip()[:_RULE_MAX_CHARS]


async def draft_rules(engine, learning_id: int | None = None) -> list[int]:
    """Draft a rule for each proposed learning without one (or for
    `learning_id`, again), at most a few per run: the `insight` role sees
    the learning, its evidence jobs' failure reasons and review findings,
    and the current rule files with the roles that see each — the
    learnings of the project in scope, against its harness. Returns the
    learning ids drafted."""
    braked = await engine.brakes()
    if braked:
        log.info("rule drafts skipped: %s", braked)
        return []
    key = engine.project_key()
    todo = [lr for lr in await engine.events.learnings() if lr["status"] == "proposed"
            and item_project(engine.projects, lr) == key
            and (lr["id"] == learning_id if learning_id else not lr["rule_text"])]
    if not todo:
        return []
    harness = engine.projects.current().active()
    seen_by = {name: ", ".join(r for r in PROJECT_ROLES if harness.agent(r).sees("rules", name)) or "nobody"
               for name in harness.entries("rules")}
    rules = "\n\n".join(
        f"### {path} (seen by: {seen_by[name]})\n\n{harness.files[path].strip()}"
        for name, paths in harness.entries("rules").items() for path in paths) or "(none yet)"
    reasons = {o["job_id"]: o.get("reason") for o in await engine.events.outcomes()}
    drafted = []
    for lr in todo[:_DRAFTS_PER_RUN]:
        lines = []
        for jid in json.loads(lr["evidence"] or "[]")[:10]:
            job = await engine.store.get(jid)
            findings = (job.review_findings or "").strip() if job else ""
            lines.append(f"- {jid}: {(reasons.get(jid) or 'no outcome reason')[:400]}"
                         + (f"\n  review findings: {findings[:600]}" if findings else ""))
        prompt = (f"Learning #{lr['id']}, failure class `{lr['finding_class']}`: {lr['summary']}\n\n"
                  "Evidence (job: outcome reason):\n" + ("\n".join(lines) or "- none recorded")
                  + f"\n\nAgent roles: {', '.join(PROJECT_ROLES)}.\n\nCurrent rule files:\n\n{rules}")
        job = analyst_run.loop_job(f"rule-{lr['id']}", f"Rule draft for learning #{lr['id']}")
        await engine.store.save(job)
        result = await analyst_run.run(engine, job, "insight", RULE_SYSTEM, prompt,
                                       analyst_run.workdir(engine, "rules"), effort="low",
                                       phase="rule_draft")
        job.phase = Phase.DONE if result.ok else Phase.ERROR
        await engine.store.save(job)
        rule = parse_rule(result.text if result.ok else "")
        if rule is None:
            log.info("learning %s: no usable rule draft", lr["id"])
            continue
        await engine.events.update_learning(lr["id"], rule_path=rule[0], rule_text=rule[1])
        drafted.append(lr["id"])
    await engine.record(engine.events.record_event(
        "archbot", "archbot.rules_drafted", origin="agent", payload={"learnings": drafted}))
    return drafted


# Learnings being replayed in this process (one replay per learning at a time).
_REPLAYING: set[int] = set()


def with_prevents(text: str, finding_class: str) -> str:
    """A rule ending in its one `prevents: <failure class>` line — what it
    is traced, measured and retired by."""
    lines = [ln for ln in text.strip().splitlines() if not ln.strip().lower().startswith("prevents:")]
    return "\n".join(lines).strip() + f"\nprevents: {finding_class}"


async def _learning(engine, lid: int) -> dict:
    lr = await engine.events.learning(lid)
    if lr is None:
        raise KeyError(f"unknown learning {lid}")
    return lr


async def _may_replay(engine, lid: int) -> None:
    """HarnessError while the learning is being replayed or the brakes are on."""
    if lid in _REPLAYING:
        raise HarnessError(f"learning #{lid} is being replayed")
    braked = await engine.brakes()
    if braked:
        raise HarnessError(f"no replay now: {braked}")


async def replay_plan(engine, lid: int, rule_path: str | None = None, rule_text: str | None = None,
                      roles: list[str] | None = None, check: bool = False) -> dict:
    """What applying learning `lid` would replay (replay.plan), in its
    project; `check`: first whether it can be replayed and applied now
    (raises like apply_learning)."""
    lr = await _learning(engine, lid)
    with project_scope.scope(item_project(engine.projects, lr)):
        if check:
            _candidate(engine, lr, rule_path, rule_text, roles)
            await _may_replay(engine, lid)
        return await replay.plan(engine, lr["finding_class"])


async def apply_learning(engine, lid: int, actor: str, rule_path: str | None = None,
                         rule_text: str | None = None, roles: list[str] | None = None,
                         force: bool = False) -> dict:
    """Apply a learning's rule — the draft, or a human's edit of it — in the
    learning's project: replayed first (replay.py) and, when the replay is
    regression-free and catches a failure of its class, appended to its
    rules file (created when new) with a `prevents: <class>` line as a new
    harness revision authored `learning:<id>` — for `roles`, also added to
    their rules lists in the same revision; the learning becomes `merged`
    and the replayed jobs' verdicts the replay set's under the new revision.
    A refused replay applies nothing; the learning carries the result
    either way. `force`: no replay, said in the revision's reason. Returns
    `applied`, the new `rev`, the `path`, the roles that see it
    (`seen_by`) and the `replay` result. KeyError: unknown learning;
    HarnessError: nothing valid to apply, an unknown role, a replay already
    running or the brakes on."""
    lr = await _learning(engine, lid)
    with project_scope.scope(item_project(engine.projects, lr)):
        return await _apply_learning(engine, lr, actor, rule_path, rule_text, roles, force)


def _candidate(engine, lr: dict, rule_path: str | None, rule_text: str | None,
              roles: list[str] | None) -> tuple[str, str, dict[str, str]]:
    """The rule to apply (its path, its text with the `prevents:` line) and
    the candidate snapshot — the active revision with it. HarnessError when
    there is nothing valid to apply."""
    lid = lr["id"]
    if lr["status"] != "proposed":
        raise HarnessError(f"learning #{lid} is {lr['status']}")
    path = (rule_path or lr["rule_path"] or "").removeprefix("harness/")
    text = (rule_text or lr["rule_text"] or "").strip()
    if not text or not path.startswith("rules/"):
        raise HarnessError(f"learning #{lid} has no rule to apply "
                           "(a rules/<name>.md file and a text)")
    text = with_prevents(text, lr["finding_class"])
    files = appended(engine.projects.current().active().files, path, text, roles)
    validate(files)
    return path, text, files


async def _apply_learning(engine, lr: dict, actor: str, rule_path: str | None,
                          rule_text: str | None, roles: list[str] | None, force: bool) -> dict:
    lid = lr["id"]
    path, text, files = _candidate(engine, lr, rule_path, rule_text, roles)
    reason = f"learning #{lid} ({lr['finding_class']}): {lr['summary']}"
    result = None
    if force:
        reason += f" — applied without the regression replay (forced by {actor})"
    else:
        await _may_replay(engine, lid)
        _REPLAYING.add(lid)
        try:
            await engine.record(engine.events.update_learning(
                lid, rule_path=path, rule_text=text,
                replay={"state": "running", "ts": utcnow().isoformat(), "actor": actor}))
            result = await replay.replay(engine, lr["finding_class"], files)
        except Exception as exc:
            await engine.record(engine.events.update_learning(lid, replay={
                "state": "failed", "why": f"replay failed: {exc}", "ts": utcnow().isoformat()}))
            raise
        finally:
            _REPLAYING.discard(lid)
        await engine.record(engine.events.record_event(
            "archbot", "archbot.replay", origin="human",
            payload={"learning": lid, "actor": actor, **{k: result[k] for k in (
                "passed", "why", "caught", "regressions", "runs", "tokens", "cost_usd")},
                "jobs": len(result["jobs"])}))
        if not result["passed"]:
            await engine.record(engine.events.update_learning(lid, replay=result))
            return {"applied": False, "rev": None, "path": path, "seen_by": [], "replay": result}
        reason += f" — replay: {result['why']}"
    harness = engine.projects.current()
    rev = await asyncio.to_thread(
        harness.append, path, text, author=f"learning:{lid}", reason=reason, roles=roles)
    if result is not None:
        await engine.events.set_replay_passed({j["job"]: j["after"] for j in result["jobs"]})
    await engine.events.update_learning(
        lid, status="merged", applied_rev=rev, rule_path=path, rule_text=text,
        replay=result or {"state": "forced", "ts": utcnow().isoformat(), "actor": actor})
    seen_by = [r for r in PROJECT_ROLES if harness.active().agent(r).sees("rules", path.split("/")[1])]
    await engine.record(engine.events.record_event(
        "archbot", "archbot.learning_applied", origin="human",
        payload={"learning": lid, "rev": rev, "path": path, "actor": actor, "seen_by": seen_by,
                 "forced": force}))
    return {"applied": True, "rev": rev, "path": path, "seen_by": seen_by, "replay": result}


# ---------------- rule telemetry → retirement suggestions ----------------

# A rule is judged on its effect only once it has been active RULE_MIN_DAYS
# with at least RULE_MIN_JOBS finished jobs of the project in each window
# (the days before its apply and as many after): thinner data says nothing.
RULE_MIN_DAYS = 30
RULE_MIN_JOBS = 20
_RETIRE_DEDUP_DAYS = 365          # one suggestion per rule and the revision that added it
_PREVENTS_RE = re.compile(r"^\s*prevents:\s*(\S+)", re.IGNORECASE | re.MULTILINE)


async def rule_telemetry(engine) -> list[dict]:
    """Every rule of the active revision of the project in scope, measured
    in code against what is recorded (a rule: a `prevents: <class>` line of
    a rules/ file; a file without one is one rule of no class): `rev` /
    `applied` — the revision since which it has been there —, `days`
    active, the in-repo `roles` that load it (agents.toml `rules` lists; no
    list = every rule) and, in equal windows `before` and `after` the apply,
    the project's finished `jobs` and the `hits` among them showing its
    class (observer.job_classes). `flag`: `unloaded` (no role loads it),
    `ineffective` (active RULE_MIN_DAYS with RULE_MIN_JOBS jobs in each
    window, its class seen there and its rate per job not lower after), else
    None."""
    harness = engine.projects.current()
    since: dict[tuple[str, str | None], tuple[int, str]] = {}
    for rev, ts, files in await asyncio.to_thread(harness.revisions):
        present = {(path, cls) for path, text in files.items() if path.startswith("rules/")
                   for cls in _PREVENTS_RE.findall(text) or [None]}
        since = {k: since.get(k, (rev, ts)) for k in present}
    if not since:
        return []
    active, now = harness.active(), utcnow()
    first = min(datetime.fromisoformat(ts) for _, ts in since.values())
    jobs = {j.id: j for j in await engine.store.list_all(project=engine.project_key())}
    finished = [(datetime.fromisoformat(o["ts"]), job_classes(o, jobs[o["job_id"]]))
                for o in await engine.events.outcomes(since=first - (now - first))
                if o["job_id"] in jobs]

    def window(lo: datetime, hi: datetime, cls: str | None) -> dict:
        seen = [classes for t, classes in finished if lo <= t < hi]
        return {"jobs": len(seen), "hits": sum(cls in classes for classes in seen)}

    out = []
    for (path, cls), (rev, ts) in sorted(since.items(), key=lambda kv: (kv[0][0], kv[0][1] or "")):
        applied = datetime.fromisoformat(ts)
        age = now - applied
        before, after = window(applied - age, applied, cls), window(applied, now, cls)
        roles = [r for r in PROJECT_ROLES if ROLE_FACTS[r].in_repo
                 and active.agent(r).sees("rules", path.split("/", 1)[1])]
        ineffective = (cls and age >= timedelta(days=RULE_MIN_DAYS)
                       and min(before["jobs"], after["jobs"]) >= RULE_MIN_JOBS
                       and (before["hits"] or after["hits"])
                       and after["hits"] / after["jobs"] >= before["hits"] / before["jobs"])
        flag = "unloaded" if not roles else "ineffective" if ineffective else None
        out.append({"path": path, "class": cls, "rev": rev, "applied": ts, "days": age.days,
                    "roles": roles, "before": before, "after": after, "flag": flag})
    return out


async def retire_rules(engine) -> list[int]:
    """The weekly rule review of the project in scope (`archbot insights`;
    code only, so no policy switch and no brake): each flagged rule of
    rule_telemetry becomes a `rule_retire` suggestion with its numbers, once
    per rule and the revision that added it. Nothing is removed here — a
    person removes the rule as a new revision, or dismisses the flag.
    Returns the new suggestion ids."""
    added = []
    for r in await rule_telemetry(engine):
        if not r["flag"]:
            continue
        b, a = r["before"], r["after"]
        why = ("No agent role loads it: every role working in a checkout has a `rules` list in "
               "agents.toml without it." if r["flag"] == "unloaded" else
               f"{r['class']} did not get rarer: {b['hits']} of {b['jobs']} finished jobs in the "
               f"{r['days']} days before it, {a['hits']} of {a['jobs']} since.")
        sid = await engine.events.add_suggestion(
            "insight", "rule_retire",
            f"Retire {r['path']}" + (f" (prevents {r['class']})" if r["class"] else "") + "?",
            summary=(f"{why} Active since revision {r['rev']} ({r['days']} days), loaded by "
                     f"{', '.join(r['roles']) or 'no role'}. Remove it (its paragraph or the "
                     "file) as a new harness revision, or dismiss this."),
            severity="low" if r["flag"] == "unloaded" else "medium",
            evidence={"issues": [], "repos": [], **{k: r[k] for k in (
                "path", "class", "rev", "days", "roles", "before", "after", "flag")}},
            fingerprint=f"rule_retire:{r['path']}:{r['class']}@{r['rev']}",
            dedup_days=_RETIRE_DEDUP_DAYS, project=engine.project_key())
        if sid:
            added.append(sid)
    return added
