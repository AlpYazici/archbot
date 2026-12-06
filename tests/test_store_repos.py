from archbot.config import RepoConfig, Settings
from archbot.models import Job, Phase
from archbot.repos import RepoRegistry, register_missing
from archbot.store import JobStore

# ---------------- store ----------------

async def test_store_roundtrip_and_update(tmp_path):
    path = str(tmp_path / "s.db")
    store = JobStore(path)
    job = Job(id="i1", issue_id="i1", issue_identifier="ACME-1", phase=Phase.PLANNING)
    await store.save(job)

    got = await store.get("i1")
    assert got is not None and got.phase == Phase.PLANNING

    job.phase = Phase.AWAITING_APPROVAL
    job.plan_text = "the plan"
    await store.save(job)
    got = await store.get("i1")
    assert got.phase == Phase.AWAITING_APPROVAL and got.plan_text == "the plan"
    store.close()


async def test_store_survives_restart(tmp_path):
    path = str(tmp_path / "s.db")
    store = JobStore(path)
    await store.save(Job(id="i2", issue_id="i2", issue_identifier="ACME-2", phase=Phase.PR_OPEN))
    store.close()

    # New process/store instance over the same file.
    store2 = JobStore(path)
    got = await store2.get("i2")
    assert got is not None and got.phase == Phase.PR_OPEN
    store2.close()


async def test_store_list_active_excludes_terminal(tmp_path):
    store = JobStore(str(tmp_path / "s.db"))
    await store.save(Job(id="a", issue_id="a", issue_identifier="A", phase=Phase.IMPLEMENTING))
    await store.save(Job(id="b", issue_id="b", issue_identifier="B", phase=Phase.DONE))
    await store.save(Job(id="c", issue_id="c", issue_identifier="C", phase=Phase.ERROR))
    active = await store.list_active()
    assert {j.issue_id for j in active} == {"a"}
    store.close()


async def test_store_multiple_jobs_per_issue(tmp_path):
    # One row per (issue, repo): get_for_issue returns all, ordered by id;
    # delete_for_issue clears only that issue's rows.
    store = JobStore(str(tmp_path / "s.db"))
    await store.save(Job(id="i1:web", issue_id="i1", issue_identifier="A", repo_key="web",
                         phase=Phase.PLANNING))
    await store.save(Job(id="i1:api", issue_id="i1", issue_identifier="A", repo_key="api",
                         phase=Phase.PLANNING))
    await store.save(Job(id="i2", issue_id="i2", issue_identifier="B", phase=Phase.ERROR))

    jobs = await store.get_for_issue("i1")
    assert [j.id for j in jobs] == ["i1:api", "i1:web"]
    assert (await store.get("i1:web")).repo_key == "web"

    await store.delete_for_issue("i1")
    assert await store.get_for_issue("i1") == []
    assert await store.get("i2") is not None
    store.close()


async def test_store_writes_the_query_columns_on_every_save(tmp_path):
    import sqlite3

    db = str(tmp_path / "s.db")
    store = JobStore(db)
    job = Job(id="i1:web", issue_id="i1", issue_identifier="A-1", repo_key="web",
              phase=Phase.PLANNING, tier="chore")
    await store.save(job)
    job.phase, job.pr_url = Phase.PR_OPEN, "https://x/pull/1"
    await store.save(job)
    conn = sqlite3.connect(db)
    row = conn.execute("SELECT issue_id, repo, phase, tier, pr_url, created_at, updated_at "
                       "FROM jobs WHERE id = 'i1:web'").fetchone()
    assert row == ("i1", "web", "pr_open", "chore", "https://x/pull/1",
                   job.created_at.isoformat(), job.updated_at.isoformat())
    indexes = {r[1] for r in conn.execute("PRAGMA index_list(jobs)")}
    assert {"idx_jobs_phase", "idx_jobs_issue_id", "idx_jobs_updated_at"} <= indexes
    conn.close()
    store.close()


async def test_store_list_all_filters_by_phase_and_repo(tmp_path):
    store = JobStore(str(tmp_path / "s.db"))
    for jid, repo, phase in (("a:web", "web", Phase.QUEUED), ("b:api", "api", Phase.QUEUED),
                             ("c:web", "web", Phase.DONE)):
        await store.save(Job(id=jid, issue_id=jid[0], issue_identifier=jid, repo_key=repo, phase=phase))
    assert [j.id for j in await store.list_all()] == ["c:web", "b:api", "a:web"]   # newest first
    assert {j.id for j in await store.list_all(phase=Phase.QUEUED)} == {"a:web", "b:api"}
    assert {j.id for j in await store.list_all(repo="web")} == {"a:web", "c:web"}
    assert [j.id for j in await store.list_all(phase=Phase.QUEUED, repo="web")] == ["a:web"]
    store.close()


async def test_settings_get_set_delete_and_prefix(tmp_path):
    path = str(tmp_path / "s.db")
    store = JobStore(path)
    assert await store.get_setting("paused") is None
    await store.set_setting("paused", True)
    await store.set_setting("poll.github.org/app_x", {"cursor": "c", "prs": {"7": {"sha": "a"}}})
    await store.set_setting("poll.jira", {"cursor": "j"})
    await store.set_setting("pollx", 1)
    await store.set_setting("paused", False)                        # overwrite
    assert await store.get_setting("paused") is False
    assert await store.list_settings("poll.") == {
        "poll.github.org/app_x": {"cursor": "c", "prs": {"7": {"sha": "a"}}},
        "poll.jira": {"cursor": "j"}}
    assert await store.list_settings("poll.github.org/app") == {   # a literal prefix, no wildcards
        "poll.github.org/app_x": {"cursor": "c", "prs": {"7": {"sha": "a"}}}}
    assert set(await store.list_settings("")) == {"paused", "poll.github.org/app_x", "poll.jira", "pollx"}
    await store.delete_setting("pollx")
    await store.delete_setting("never-set")
    store.close()
    again = JobStore(path)                                          # persisted
    assert await again.get_setting("pollx") is None and await again.get_setting("paused") is False
    again.close()


async def test_job_and_event_stores_share_one_file_concurrently(tmp_path):
    import asyncio

    from archbot.eventstore import EventStore

    path = str(tmp_path / "archbot.db")
    store, events = JobStore(path), EventStore(path)
    other_store, other_events = JobStore(path), EventStore(path)   # e.g. the scheduler process

    async def jobs(s, prefix):
        for i in range(40):
            await s.save(Job(id=f"{prefix}{i}", issue_id=f"{prefix}{i}", issue_identifier="X",
                             phase=Phase.PLANNING))
            await s.set_setting(f"{prefix}:{i}", i)

    async def history(e, prefix):
        for i in range(40):
            await e.record_event("archbot", "archbot.x", delivery_id=f"{prefix}{i}")
            # A redelivery fails its INSERT: rolled back, so it locks no one out.
            assert not await e.record_event("archbot", "archbot.x", delivery_id=f"{prefix}{i}")

    await asyncio.wait_for(asyncio.gather(jobs(store, "a"), jobs(other_store, "b"),
                                          history(events, "a"), history(other_events, "b")), 20)
    assert len(await store.list_all()) == 80 and len(await other_events.events()) == 80
    assert len(await other_store.list_settings("a:")) == 40
    import sqlite3
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"jobs", "review_queue", "settings", "repos", "events", "runs", "job_outcomes"} <= tables
    conn.close()
    for s in (store, events, other_store, other_events):
        s.close()


# ---------------- repo registry (the repos table) ----------------

def _repo(key, **kw):
    return RepoConfig(key=key, remote="r", local_path="/tmp/" + key, **kw)


def test_registry_table_crud(tmp_path):
    settings = Settings(db_path=str(tmp_path / "archbot.db"))
    assert RepoRegistry.load(settings).repos == []
    reg = RepoRegistry([])
    reg.upsert(_repo("beta", verify=["npm test"]), settings)
    reg.upsert(_repo("alpha"), settings)
    reg.upsert(_repo("beta", base_branch="main"), settings)              # replaces the row
    loaded = RepoRegistry.load(settings)
    assert [r.key for r in loaded.repos] == ["alpha", "beta"]
    assert loaded.get("beta").base_branch == "main" and loaded.get("beta").verify == []
    assert loaded.remove("alpha", settings) and not loaded.remove("nope", settings)
    assert [r.key for r in RepoRegistry.load(settings).repos] == ["beta"]


def test_register_missing_never_changes_a_registered_repo(tmp_path):
    settings = Settings(db_path=str(tmp_path / "archbot.db"))
    RepoRegistry([]).upsert(_repo("kept", base_branch="release"), settings)
    added = register_missing([_repo("kept"), _repo("new", verify=["true"])], settings.db_path)
    assert added == ["new"]
    reg = RepoRegistry.load(settings)
    assert reg.get("kept").base_branch == "release" and reg.get("new").verify == ["true"]
    assert register_missing([_repo("new", verify=["false"])], settings.db_path) == []
    assert RepoRegistry.load(settings).get("new").verify == ["true"]


# ---------------- repo resolution (Jira components) ----------------


def test_resolve_by_component():
    reg = RepoRegistry([_repo("alpha"), _repo("beta")])
    assert reg.resolve(["beta"]).key == "beta"


def test_resolve_single_repo_default_without_components():
    reg = RepoRegistry([_repo("only")])
    assert reg.resolve([]).key == "only"


def test_resolve_ambiguous_returns_none():
    reg = RepoRegistry([_repo("alpha"), _repo("beta")])
    assert reg.resolve([]) is None


def test_resolve_all_component_order_and_dedup():
    reg = RepoRegistry([_repo("alpha"), _repo("beta"), _repo("gamma")])
    got = reg.resolve_all(["beta", "other", "alpha", "beta", "nope"])
    assert [r.key for r in got] == ["beta", "alpha"]  # order, deduped, unknown skipped


def test_resolve_all_falls_back_to_sole_repo():
    reg = RepoRegistry([_repo("alpha"), _repo("beta")])
    assert reg.resolve_all([]) == []
    sole = RepoRegistry([_repo("only")])
    assert [r.key for r in sole.resolve_all([])] == ["only"]


def test_resolve_is_first_of_resolve_all():
    reg = RepoRegistry([_repo("alpha"), _repo("beta")])
    assert reg.resolve(["beta", "alpha"]).key == "beta"
