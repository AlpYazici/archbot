"""Intake (intake.py): new issues the project's `[intake] jql` names get ONE
read-only first look, posted on the issue — the deep-analyst role with the
issue's repositories mounted and the live tools; off without a jql, capped
per day, never twice for one issue, nothing assigned or created."""

from archbot import intake
from archbot.simulation import build_engine

LOOK = ("Looked.\n<intake>\n## Summary\nUploads fail on closed reports.\n"
        "## Where it likely lives\ndemo: feature.txt\n</intake>")


async def _engine(tmp_path, jql="project = DEMO AND cf[10100] ~ \"SUP*\""):
    engine, state = await build_engine(tmp_path)
    engine.profile.intake.jql = jql
    state["issue"].components = ["demo"]
    state["search"] = [{"key": "DEMO-42", "type": "Bug", "summary": "Upload fails"}]
    engine.runner.analyst_outputs = {"deep_analyst": [LOOK, LOOK]}
    return engine, state


async def test_a_new_matching_issue_gets_one_first_look_on_the_issue(tmp_path):
    engine, state = await _engine(tmp_path)
    jql = []
    real = engine.tracker_factory

    def factory():
        tr = real()
        orig = tr.search

        async def search(q, limit=300):
            jql.append(q)
            return await orig(q, limit)
        tr.search = search
        return tr
    engine.tracker_factory = factory

    assert await intake.run(engine) == ["DEMO-42"]
    assert await intake.run(engine) == []                          # never twice
    assert jql[0] == ('(project = DEMO AND cf[10100] ~ "SUP*") AND created >= -2d '
                      "ORDER BY created ASC")
    [call] = engine.runner.analyst_calls
    assert call["role"] == "deep_analyst" and "demo" in call["related"] and call["tools"]
    assert state["issue"].title in call["prompt"] and "demo at " in call["prompt"]
    [comment] = [c for c in state["comments"] if "Automated first look" in c]
    assert "Uploads fail on closed reports." in comment and "Read-only" in comment
    assert "<intake>" not in comment
    assert not state.get("created") and not state.get("fields") and not state["state_changes"]
    events = [e["kind"] for e in await engine.events.events()]
    assert events.count("archbot.intake") == 1


async def test_off_without_a_jql_and_capped_per_day(tmp_path):
    engine, state = await _engine(tmp_path, jql="")
    assert await intake.run(engine) == []
    engine.profile.intake.jql = "project = DEMO"
    engine.profile.intake.per_day = 1
    state["search"] = [{"key": "DEMO-42"}, {"key": "DEMO-43"}]
    assert await intake.run(engine) == ["DEMO-42"]
    assert await intake.run(engine) == []                          # the day's look is used
    assert not engine.runner.analyst_calls[1:]


async def test_the_nightly_candidates_are_sub_tasks_the_bots_gates_would_take(tmp_path):
    """`[intake] candidates_jql`: listed in the project's channel only when
    its repository has verify commands and its parent links a business
    analysis — what the gates need; nothing assigned."""
    from archbot.models import IssueContext

    engine, state = await build_engine(tmp_path)
    engine.profile.intake.candidates_jql = 'project = DEMO AND status = "Ready for Dev"'
    engine.profile.slack.channel = "C1"
    engine.slack.enabled = lambda: True
    posts = []

    async def post(channel, text, thread_ts=None):
        posts.append((channel, text))
    engine.slack.client.post = post
    state["issue"].components = ["demo"]
    state["issue"].parent = {"id": "p", "identifier": "DEMO-1", "title": "Parent"}
    state["issues"] = {"p": IssueContext(id="p", identifier="DEMO-1", title="Parent")}
    state["search"] = [{"key": "DEMO-42"}]
    engine.registry.get("demo").verify = ["./check.sh"]

    assert await intake.post_candidates(engine) == [] and posts == []     # no business analysis
    state["issues"]["p"].business_analysis_url = "https://wiki.example/pages/2"
    assert await intake.post_candidates(engine) == ["DEMO-42"]
    assert posts[0][0] == "C1" and "DEMO-42" in posts[0][1] and "(demo)" in posts[0][1]
    engine.registry.get("demo").verify = []
    assert await intake.post_candidates(engine) == []                     # nothing would verify it
    assert not state.get("fields") and not state["state_changes"]


async def test_a_preview_returns_the_look_and_writes_nothing(tmp_path):
    engine, state = await _engine(tmp_path, jql="")
    look = await intake.look(engine, "DEMO-42", post=False)
    assert look.startswith("## Summary") and "<intake>" not in look
    assert not any("Automated first look" in c for c in state["comments"])
    assert "archbot.intake" not in [e["kind"] for e in await engine.events.events()]


def test_the_preview_endpoint_runs_in_the_issues_project(tmp_path, monkeypatch):
    import asyncio

    from fastapi.testclient import TestClient

    from archbot.server import create_app

    engine, _ = asyncio.run(build_engine(tmp_path))
    seen = []

    async def look(eng, key, post=True):
        seen.append((key, post, eng.project_key()))
        return "## Summary\nok"
    monkeypatch.setattr(intake, "look", look)
    with TestClient(create_app(engine.settings, engine=engine)) as c:
        c.headers["Content-Type"] = "application/json"
        assert c.post("/api/factory/intake/DEMO-42/preview").json() == {"look": "## Summary\nok"}
    assert seen == [("DEMO-42", False, engine.project_key())]


async def test_an_issue_without_components_gets_the_projects_clones(tmp_path):
    """A support ticket rarely names a component: the look reads the
    project's repository clones, read-only, instead of no code at all."""
    from pathlib import Path

    engine, _ = await build_engine(tmp_path, extra_repos=("api",))
    engine.runner.analyst_outputs = {"deep_analyst": [LOOK]}
    for r in engine.registry.repos:                    # the pool clones
        Path(r.local_path).mkdir(parents=True, exist_ok=True)
    assert await intake.look(engine, "DEMO-42", post=False)
    [call] = engine.runner.analyst_calls
    assert call["related"] == {k: engine.registry.get(k).local_path for k in ("demo", "api")}
    assert "names no component" in call["prompt"]


async def test_failed_looks_count_against_per_day_and_a_filters_order_by_is_dropped(tmp_path):
    engine, state = await _engine(tmp_path, jql='project = DEMO ORDER BY created DESC')
    engine.profile.intake.per_day = 2
    engine.runner.analyst_outputs = {}                              # every look fails
    state["search"] = [{"key": "DEMO-42"}, {"key": "DEMO-43"}, {"key": "DEMO-44"}]
    jql = []
    real = engine.tracker_factory

    def factory():
        tr = real()
        orig = tr.search

        async def search(q, limit=300):
            jql.append(q)
            return await orig(q, limit)
        tr.search = search
        return tr
    engine.tracker_factory = factory
    assert await intake.run(engine) == ["DEMO-42", "DEMO-43"]
    assert await intake.run(engine) == []                           # the day's two are used
    assert jql[0].startswith("(project = DEMO) AND created >= ")
