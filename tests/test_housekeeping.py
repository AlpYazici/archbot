"""Nightly housekeeping (housekeeping.py, `archbot housekeeping`): on a real
filesystem with real git worktrees — what a finished job leaves goes, an
open PR / the gate / a live phase / a recent job keeps everything, the pool
clones and unrelated directories are never touched, crashed replay
scratch dirs and stale baseline verify results go, `--dry-run` removes
nothing, and the scheduler runs the step."""

import os
import time
from datetime import timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from archbot import cli, git_ops
from archbot import housekeeping as hk
from archbot import store as store_mod
from archbot.config import RepoConfig
from archbot.job_worktrees import job_cache_dir
from archbot.models import Job, Phase, utcnow
from archbot.profile_messages import MessagesProfile
from archbot.repos import RepoRegistry
from archbot.simulation import build_engine

DAY = 86400


class FakeGitHub:
    """`pr_states` only: every PR open unless `states` says otherwise."""

    def __init__(self):
        self.states: dict[str, dict] = {}
        self.error: Exception | None = None
        self.asked: list[list[str]] = []

    async def pr_states(self, urls):
        self.asked.append(list(urls))
        if self.error:
            raise self.error
        return {u: self.states.get(u, {"state": "open"}) for u in urls}, []


def _gone(state: str, days: float) -> dict:
    when = (utcnow() - timedelta(days=days)).isoformat()
    return {"state": state, "draft": False, "additions": 3, "deletions": 1, "updated_at": when,
            "merged_at": when if state == "merged" else None, "closed_at": when}


@pytest.fixture
async def engine(tmp_path):
    engine, _ = await build_engine(tmp_path)
    engine.github = FakeGitHub()
    engine.settings.run_agent_in_container = True     # per-job agent homes exist
    yield engine
    engine.close()


async def _saved(engine, monkeypatch, job: Job, days: float) -> Job:
    """Save `job` as last updated `days` ago."""
    with monkeypatch.context() as m:
        m.setattr(store_mod, "utcnow", lambda: utcnow() - timedelta(days=days))
        await engine.store.save(job)
    return job


async def _job(engine, monkeypatch, name: str, phase: Phase, days: float,
               pr_url: str | None = None) -> dict[str, Path]:
    """A job with everything it can leave: a real worktree in the pool
    clone, its package cache, held-back tests, screenshots and both agent
    homes."""
    repo = engine.registry.get("demo")
    branch = f"arch-bot/{name}"
    tree = Path(await engine.sandbox.prepare(repo, branch))
    cache = Path(job_cache_dir(str(tree)))
    (cache / "pkg").mkdir(parents=True)
    (cache / "pkg" / "lib.py").write_text("x" * 1000)
    job = Job(id=f"{name}:demo", issue_id=name, issue_identifier=name.upper(), repo_key="demo",
              branch=branch, phase=phase, pr_url=pr_url, base_sha=f"sha-{name}")
    hidden = engine.hidden_dir(job)
    hidden.mkdir(parents=True)
    (hidden / "test_held.py").write_text("def test_x(): pass\n")
    shots = engine.shots_dir(job)
    shots.mkdir(parents=True)
    (shots / "list-empty.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    homes = [Path(engine.agent_home(job.id, suffix=s))
             for s in ("", ".tester", ".reviewer", ".shots")]
    for h in homes:
        (h / "projects" / "p").mkdir(parents=True)
        (h / "projects" / "p" / "s.jsonl").write_text("{}\n")
    await _saved(engine, monkeypatch, job, days)
    return {"worktree": tree, "cache": cache, "hidden": hidden, "shots": shots,
            "home": homes[0], "tester": homes[1], "reviewer": homes[2], "screenshotter": homes[3]}


async def _worktrees(engine) -> str:
    _, out, _ = await git_ops.run_git(["worktree", "list", "--porcelain"],
                                      cwd=engine.registry.get("demo").local_path)
    return out


def _age(path: Path, days: float) -> None:
    t = time.time() - days * DAY
    os.utime(path, (t, t))


async def _closed(engine, pr_url: str, days: float, kind: str = "closed") -> None:
    await engine.events.record_event("github", f"github.pull_request.{kind}", pr=pr_url,
                                     ts=utcnow() - timedelta(days=days))


async def test_an_old_finished_job_loses_its_worktree_cache_hidden_tests_shots_and_homes(
        engine, monkeypatch):
    failed = await _job(engine, monkeypatch, "ACME-1", Phase.ERROR, days=20)
    pr = "https://github.com/o/demo/pull/1"
    merged = await _job(engine, monkeypatch, "ACME-2", Phase.DONE, days=20, pr_url=pr)
    await _closed(engine, pr, days=15)
    assert str(failed["worktree"]) in await _worktrees(engine)

    r = await hk.run(engine)

    for paths in (failed, merged):
        assert not any(p.exists() for p in paths.values()), paths
    listed = await _worktrees(engine)       # removed through git: the clone forgot them too
    assert str(failed["worktree"]) not in listed and str(merged["worktree"]) not in listed
    assert r["by_kind"] == {"worktree": 2, "cache": 2, "hidden": 2, "shots": 2, "home": 8}
    assert r["dirs"] == 16 and r["bytes"] == sum(d["bytes"] for d in r["removed"]) > 2000
    ev = await engine.events.events(kind_prefix="archbot.housekeeping")
    assert len(ev) == 1 and '"dirs": 16' in ev[0]["payload"]


async def test_open_prs_the_gate_live_phases_and_recent_jobs_keep_everything(engine, monkeypatch):
    open_pr = await _job(engine, monkeypatch, "ACME-1", Phase.DONE, 30,
                         pr_url="https://github.com/o/demo/pull/1")      # no close recorded
    recent_close = await _job(engine, monkeypatch, "ACME-2", Phase.DONE, 30,
                              pr_url="https://github.com/o/demo/pull/2")
    await _closed(engine, "https://github.com/o/demo/pull/2", days=2)
    reopened = await _job(engine, monkeypatch, "ACME-3", Phase.DONE, 30,
                          pr_url="https://github.com/o/demo/pull/3")
    await _closed(engine, "https://github.com/o/demo/pull/3", days=25)
    await _closed(engine, "https://github.com/o/demo/pull/3", days=20, kind="reopened")
    gate = await _job(engine, monkeypatch, "ACME-4", Phase.AWAITING_APPROVAL, 30)
    live = await _job(engine, monkeypatch, "ACME-5", Phase.IMPLEMENTING, 30)
    queued = await _job(engine, monkeypatch, "ACME-6", Phase.QUEUED, 30)
    recent = await _job(engine, monkeypatch, "ACME-7", Phase.ERROR, 3)
    # An errored job whose sibling waits at the shared gate (an approval retries it).
    sibling = await _job(engine, monkeypatch, "ACME-8", Phase.ERROR, 30)
    await _saved(engine, monkeypatch, Job(id="ACME-8:other", issue_id="ACME-8",
                                          issue_identifier="ACME-8", repo_key="other",
                                          phase=Phase.AWAITING_APPROVAL), 30)

    r = await hk.run(engine)

    assert r["dirs"] == 0 and r["removed"] == []
    for paths in (open_pr, recent_close, reopened, gate, live, queued, recent, sibling):
        assert all(p.exists() for p in paths.values()), paths
        assert str(paths["worktree"]) in await _worktrees(engine)


async def test_a_missed_close_is_reconciled_from_github_and_cleaned(engine, monkeypatch):
    pr = "https://github.com/o/demo/pull/1"
    missed = await _job(engine, monkeypatch, "ACME-1", Phase.DONE, 30, pr_url=pr)
    engine.github.states[pr] = _gone("merged", 20)

    r = await hk.run(engine)

    assert not any(p.exists() for p in missed.values())
    assert r["reconciled"] == 1 and r["unreconciled"] == []
    ev = await engine.events.events(pr=pr, kind_prefix="github.pull_request.closed")
    assert len(ev) == 1 and ev[0]["origin"] == "agent"
    assert '"merged": true' in ev[0]["payload"] and '"additions": 3' in ev[0]["payload"]
    assert await hk._closed_before(engine, pr, utcnow() - timedelta(days=14))
    await hk.run(engine)                    # recorded: GitHub is not asked again
    assert len(engine.github.asked) == 1
    # The poller's later event for the same close (same delivery id) is a duplicate.
    closed_at = engine.github.states[pr]["closed_at"]
    assert not await engine.events.record_event(
        "github", "github.pull_request.closed", pr=pr,
        delivery_id=f"github:pr:o/demo#1:closed:{closed_at}")
    assert len(await engine.events.events(pr=pr, kind_prefix="github.pull_request.closed")) == 1


async def test_a_closed_pr_without_a_close_time_is_kept_and_reported(engine, monkeypatch):
    pr = "https://github.com/o/demo/pull/1"
    paths = await _job(engine, monkeypatch, "ACME-1", Phase.DONE, 30, pr_url=pr)
    engine.github.states[pr] = {**_gone("closed", 20), "closed_at": None}

    r = await hk.run(engine)

    assert r["dirs"] == 0 and r["reconciled"] == 0 and len(r["unreconciled"]) == 1
    assert all(p.exists() for p in paths.values())
    assert await engine.events.events(kind_prefix="github.pull_request.closed") == []


async def test_a_really_open_or_recently_closed_pr_is_kept(engine, monkeypatch):
    still_open = await _job(engine, monkeypatch, "ACME-1", Phase.DONE, 30,
                            pr_url="https://github.com/o/demo/pull/1")
    recent = await _job(engine, monkeypatch, "ACME-2", Phase.DONE, 30,
                        pr_url="https://github.com/o/demo/pull/2")
    engine.github.states["https://github.com/o/demo/pull/2"] = _gone("closed", 2)

    r = await hk.run(engine)

    assert r["dirs"] == 0 and r["reconciled"] == 0
    assert all(p.exists() for p in [*still_open.values(), *recent.values()])
    assert await engine.events.events(kind_prefix="github.pull_request.closed") == []


async def test_github_errors_or_silence_keep_the_job(engine, monkeypatch):
    pr = "https://github.com/o/demo/pull/1"
    paths = await _job(engine, monkeypatch, "ACME-1", Phase.DONE, 30, pr_url=pr)
    engine.github.error = RuntimeError("rate limited")

    r = await hk.run(engine)

    assert r["dirs"] == 0 and all(p.exists() for p in paths.values())
    assert r["unreconciled"] and "rate limited" in r["unreconciled"][0]

    async def silent(urls):                 # the PR is not visible (repo gone, no access)
        return {}, ["o: not found"]

    engine.github.pr_states = silent
    r = await hk.run(engine)
    assert r["dirs"] == 0 and all(p.exists() for p in paths.values())
    assert len(r["unreconciled"]) == 2


async def test_dry_run_reports_a_missed_close_without_recording_it(engine, monkeypatch):
    pr = "https://github.com/o/demo/pull/1"
    paths = await _job(engine, monkeypatch, "ACME-1", Phase.DONE, 30, pr_url=pr)
    engine.github.states[pr] = _gone("closed", 20)

    r = await hk.run(engine, dry_run=True)

    assert r["dirs"] == 8 and r["reconciled"] == 1
    assert all(p.exists() for p in paths.values())
    assert await engine.events.events(kind_prefix="github.pull_request.closed") == []


async def test_pool_clones_and_unrelated_directories_are_never_touched(engine):
    ws = Path(engine.settings.workspaces_root)
    demo = engine.registry.get("demo")
    # Orphans: archbot's own names, no job, old -> removed (worktrees through git).
    gone = Path(await engine.sandbox.prepare(demo, "arch-bot/ACME-9-crashed"))
    snap = Path(await engine.sandbox.prepare_snapshot(demo, "base-0123456789ab"))
    cache = ws / "demo" / "arch-bot__ACME-10.cache"
    cache.mkdir()
    # Not archbot's, too recent, or not a registered repo's -> kept.
    keep = [ws / "demo" / "pr-7", ws / "demo" / "notes", ws / "elsewhere" / "arch-bot__x",
            ws / "loose-dir", ws / "demo" / "snapshot-fresh"]
    for d in keep:
        d.mkdir(parents=True)
    for d in [gone, snap, cache, *keep[:4]]:
        _age(d, 30)
    # A pool clone that IS a repo's workspaces dir: its content looks like orphans.
    origin = demo.remote
    inside = ws / "inside"
    await git_ops.run_git(["clone", origin, str(inside)], cwd=str(ws))
    for name in ("snapshot-old", "arch-bot__old", "deps.cache"):
        (inside / name).mkdir()
        (inside / name / "f").write_text("mine")
        _age(inside / name, 30)
    engine.registry = RepoRegistry([demo, RepoConfig(key="inside", remote=origin,
                                                     local_path=str(inside), base_branch="test")])
    clone_files = sorted(p.name for p in Path(demo.local_path).iterdir())
    # Every ref of the clone (its HEAD may be unborn: git's default branch name
    # differs between machines).
    refs = ["for-each-ref", "--format=%(refname) %(objectname)"]
    _, head, _ = await git_ops.run_git(refs, cwd=demo.local_path)

    r = await hk.run(engine)

    assert {d["path"] for d in r["removed"]} == {str(gone), str(snap), str(cache)}
    assert {d["kind"] for d in r["removed"]} == {"orphan"}
    assert not gone.exists() and not snap.exists() and not cache.exists()
    listed = await _worktrees(engine)
    assert str(gone) not in listed and str(snap) not in listed
    assert all(d.exists() for d in keep)
    assert all((inside / n / "f").read_text() == "mine"
               for n in ("snapshot-old", "arch-bot__old", "deps.cache"))
    assert sorted(p.name for p in Path(demo.local_path).iterdir()) == clone_files
    _, head_after, _ = await git_ops.run_git(refs, cwd=demo.local_path)
    assert head_after == head and await git_ops.is_git_repo(str(inside))


async def test_crashed_replay_scratch_dirs_go_after_a_day(engine):
    ws = Path(engine.settings.workspaces_root)
    old_replay, new_replay = ws / "_replay" / "20261001000000000000", ws / "_replay" / "now"
    for d in (old_replay, new_replay):
        (d / "ws").mkdir(parents=True)
        (d / "scratch.db").write_text("db")
    stray = ws / "_replay" / "note.txt"
    stray.write_text("not a dir")
    _age(old_replay, 2)
    _age(stray, 5)

    r = await hk.run(engine)

    assert {(d["kind"], d["path"]) for d in r["removed"]} == {("replay", str(old_replay))}
    assert not old_replay.exists()
    assert new_replay.exists() and stray.exists()


async def test_verify_base_results_are_pruned_by_age_unless_an_unfinished_job_uses_them(
        engine, monkeypatch):
    async def setting(key: str, days: float) -> None:
        with monkeypatch.context() as m:
            m.setattr(store_mod, "utcnow", lambda: utcnow() - timedelta(days=days))
            await engine.store.set_setting(key, {"pytest -q": 0})

    await setting("verify.base:demo:unused", 20)
    await setting("verify.base:demo:sha-live", 20)       # an implementing job's base
    await setting("verify.base:demo:sha-done", 20)       # only a finished job's base
    await setting("verify.base:demo:recent", 2)
    await setting("poll.jira", 20)                       # not a baseline result
    await _saved(engine, monkeypatch, Job(id="L:demo", issue_id="L", issue_identifier="L",
                                          repo_key="demo", phase=Phase.IMPLEMENTING,
                                          base_sha="sha-live"), 1)
    await _saved(engine, monkeypatch, Job(id="D:demo", issue_id="D", issue_identifier="D",
                                          repo_key="demo", phase=Phase.DONE,
                                          base_sha="sha-done"), 1)

    r = await hk.run(engine)

    assert r["keys"] == ["verify.base:demo:sha-done", "verify.base:demo:unused"]
    assert set(await engine.store.list_settings("verify.base:")) == {
        "verify.base:demo:sha-live", "verify.base:demo:recent"}
    assert await engine.store.get_setting("poll.jira") is not None


async def test_dry_run_lists_everything_and_removes_nothing(engine, monkeypatch):
    paths = await _job(engine, monkeypatch, "ACME-1", Phase.ERROR, days=20)
    orphan = Path(engine.settings.workspaces_root) / "demo" / "snapshot-x"
    orphan.mkdir()
    _age(orphan, 30)
    scratch = Path(engine.settings.workspaces_root) / "_replay" / "old"
    scratch.mkdir(parents=True)
    _age(scratch, 3)
    with monkeypatch.context() as m:
        m.setattr(store_mod, "utcnow", lambda: utcnow() - timedelta(days=20))
        await engine.store.set_setting("verify.base:demo:old", {})

    r = await hk.run(engine, dry_run=True)

    assert r["dry_run"] and r["dirs"] == 10 and r["keys"] == ["verify.base:demo:old"]
    assert {d["path"] for d in r["removed"]} == {str(p) for p in paths.values()} | {
        str(orphan), str(scratch)}
    assert all(p.exists() for p in [*paths.values(), orphan, scratch])
    assert str(paths["worktree"]) in await _worktrees(engine)
    assert await engine.store.get_setting("verify.base:demo:old") == {}
    ev = await engine.events.events(kind_prefix="archbot.housekeeping")
    assert '"dry_run": true' in ev[0]["payload"]


def test_the_cli_command_passes_dry_run_and_prints_the_summary(monkeypatch):
    seen = []

    async def fake(engine, dry_run=False):
        seen.append(dry_run)
        return {"dry_run": dry_run, "keep_days": 14, "dirs": 1, "bytes": 42, "by_kind": {"home": 1},
                "settings": 1, "removed": [{"kind": "home", "path": "/x/A_demo", "bytes": 42}],
                "keys": ["verify.base:demo:abc"]}

    monkeypatch.setattr(hk, "run", fake)
    r = CliRunner().invoke(cli.app, ["housekeeping", "--dry-run"])
    assert r.exit_code == 0, r.output
    assert seen == [True]
    assert "would remove home" in r.output and "/x/A_demo" in r.output
    assert "would remove setting  verify.base:demo:abc" in r.output
    assert "housekeeping: would remove 1 dir(s), 42 bytes, 1 verify.base setting(s)" in r.output


def test_the_scheduler_runs_housekeeping_after_the_backup(monkeypatch):
    steps = []

    class Done:
        returncode = 0

    monkeypatch.setattr(cli.service.subprocess, "run", lambda argv, **kw: steps.append(argv[-1]) or Done())
    assert CliRunner().invoke(cli.app, ["scheduler", "--once"]).exit_code == 0
    assert steps.index("backup") < steps.index("housekeeping") < steps.index("observe")


async def test_a_low_disk_after_housekeeping_is_alerted(engine, monkeypatch):
    """What housekeeping cannot free (images, backups, the pool) is a
    person's: a disk below 10% free afterwards is a `disk_low` alert — the
    root disk too, which a deploy's image pull fills."""
    import collections

    from archbot import housekeeping

    alerts = []

    async def installation_alert(kind, text):
        alerts.append((kind, text(MessagesProfile())))
    engine.installation_alert = installation_alert
    usage = collections.namedtuple("usage", "total used free")
    sizes = {"/": usage(100 * 2**30, 99 * 2**30, 2**30)}
    monkeypatch.setattr(housekeeping.shutil, "disk_usage",
                        lambda p: sizes.get(str(p), usage(100 * 2**30, 50 * 2**30, 50 * 2**30)))
    summary = await housekeeping.run(engine)
    assert summary["disk_free"] == {"data": 50 * 2**30, "root": 2**30}
    assert alerts == [("disk_low", ("💾 Disk space is low after housekeeping: "
                                   "root 1.0 GB free of 100 GB (1%)."))]
    await housekeeping.run(engine, dry_run=True)
    assert len(alerts) == 1                                            # a dry run only lists
