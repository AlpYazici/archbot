"""Screenshots of a UI change (profile `[pr] screenshots`, engine._screenshots),
with the scripted runner: the screenshotter runs in a scratch snapshot of the
change (never the worktree) on the job's package cache, code keeps only real
PNGs under the cap, they go to the tracker issue after the PR opens and their
captions into the PR body and the completion comment; no UI change, the
switch off or a dry run runs nothing; a failed or empty run still opens the
PR and says why; the container mounts /shots with the standard hardening."""

import asyncio
import itertools
from pathlib import Path

import pytest

from archbot import git_ops
from archbot.agent_runner import AgentRunner
from archbot.config import Settings
from archbot.engine.contracts import screenshot_captions
from archbot.engine.screenshots import _kept_screenshots
from archbot.job_worktrees import job_cache_dir, workdir_for
from archbot.models import AgentResult, IssueContext, TriggerEvent, TriggerKind
from archbot.simulation import STUB_PNG, RecordingTracker, build_engine
from archbot.system_prompts import SHOT_MAX_BYTES, SHOTS_MAX
from archbot.verifier import VerifyResult

UI_FILE = "web/InvoiceList.tsx"


async def _passing(settings, repo, workdir, **kw):
    return [VerifyResult(c, 0, "ok") for c in repo.verify]


async def _engine(tmp_path, screenshots: bool = True, verify: bool = True):
    """The demo engine with `[pr] ui_paths = ["**/*.tsx"]` and the switch; the
    implementer changes a .tsx file."""
    engine, state = await build_engine(tmp_path)
    harness = engine.projects.current()
    heading = 'extras_heading = "## Additional notes"'
    harness.write("profile.toml", harness.active().files["profile.toml"].replace(
        heading, f'{heading}\nui_paths = ["**/*.tsx"]\nscreenshots = {str(screenshots).lower()}'),
        author="t", reason="ui paths")
    if verify:
        engine.registry.get("demo").verify = ["t"]
        engine.verify_runner = _passing
    engine.runner.implement_writes = {UI_FILE: "export const InvoiceList = () => null;\n"}
    return engine, state


async def _run(engine, state):
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id))
    return (await engine.store.get_for_issue(state["issue"].id))[0]


async def test_a_ui_change_is_shot_in_a_snapshot_and_attached_to_the_issue(tmp_path):
    engine, state = await _engine(tmp_path)
    engine.runner.shot_writes = {
        "invoice-list-error.png": STUB_PNG, "invoice-list-empty.png": STUB_PNG,
        "notes.txt": b"not an image", "fake.png": b"GIF89a" + bytes(50),
        "huge.png": STUB_PNG + bytes(SHOT_MAX_BYTES)}
    engine.runner.shot_text = (
        "Rendered both states.\n<screenshots>\n"
        "- `invoice-list-error.png` | Error state with the retry button\n"
        "invoice-list-empty.png | Empty list\nfake.png | not really a PNG\n</screenshots>")
    job = await _run(engine, state)
    assert job.phase.value == "done" and job.pr_url

    # A scratch snapshot of the base commit with the change copied in, on the
    # job's own package cache; never the worktree, never its session.
    (call,) = engine.runner.shot_calls
    worktree = workdir_for(engine.settings, engine.registry.get("demo"), job.branch)
    assert "snapshot-shots-" in call["workdir"] and call["workdir"] != worktree
    assert {UI_FILE, "feature.txt", "on_test.txt"} <= set(call["files"])
    assert not Path(call["workdir"]).exists()                    # cleaned up
    assert call["cache_dir"] == job_cache_dir(worktree)
    assert call["shots_dir"] == str(engine.shots_dir(job))
    assert not call["shots_dir"].startswith((worktree, call["workdir"]))
    assert call["changed"] == ["feature.txt", UI_FILE] and call["plan"] == job.plan_text
    assert job.agent_session_id == "sess-stub"                   # the build session stays

    # Code keeps the real PNGs under the cap, in the block's order, captioned.
    assert [(s.file, s.caption) for s in job.screenshots] == [
        ("invoice-list-error.png", "Error state with the retry button"),
        ("invoice-list-empty.png", "Empty list")]
    assert job.screenshots_missing is None
    uploads = [(u["issue"], u["filename"], u["content_type"], u["data"]) for u in state["uploads"]]
    assert uploads == [(state["issue"].id, "invoice-list-error.png", "image/png", STUB_PNG),
                       (state["issue"].id, "invoice-list-empty.png", "image/png", STUB_PNG)]

    body = engine.github.calls[0]["body"]
    assert "## 📸 Screenshots" in body and "attached to the sub-task DEMO-42" in body
    assert "- Error state with the retry button (`invoice-list-error.png`)" in body
    assert engine.profile.pr.screenshot_note not in body
    comment = state["comments"][-1]
    assert ("📸 Screenshots attached: 2 — Error state with the retry button; Empty list"
            in comment) and engine.profile.pr.screenshot_note not in comment

    # Nothing of it reaches the PR branch; the PNGs wait for housekeeping.
    _, files, _ = await git_ops.run_git(["ls-tree", "-r", "--name-only", job.branch],
                                        cwd=str(tmp_path / "origin.git"))
    assert UI_FILE in files.splitlines() and ".png" not in files
    assert (engine.shots_dir(job) / "invoice-list-empty.png").is_file()
    (event,) = await engine.events.events(kind_prefix="archbot.screenshots")
    assert '"invoice-list-error.png"' in event["payload"]


async def test_a_revision_of_a_ui_change_is_shot_again(tmp_path):
    # Every UI change gets screenshots: a comment's revision too, uploaded
    # once the branch is pushed and counted in the revision's comment.
    engine, state = await _engine(tmp_path)
    engine.runner.shot_writes = {"invoice-list.png": STUB_PNG}
    engine.runner.shot_text = "<screenshots>\ninvoice-list.png | The list\n</screenshots>"
    job = await _run(engine, state)
    first = len(engine.runner.shot_calls)
    posted = len(state["comments"])
    await engine.handle(TriggerEvent(kind=TriggerKind.COMMENT_MENTION, issue_id=state["issue"].id,
                                     comment_body="@arch-bot the error text shows twice"))
    assert len(engine.runner.shot_calls) == first + 1
    (updated,) = state["comments"][posted:]
    assert "PR updated" in updated and "Screenshots attached: 1" in updated
    assert [u["filename"] for u in state["uploads"]].count("invoice-list.png") == 2
    # The first push's attachment went before the revision's was uploaded.
    assert state["deleted_attachments"] == ["upload_1"]
    job = (await engine.store.get_for_issue(state["issue"].id))[0]
    assert job.screenshot_attachments == ["upload_2"]


async def test_no_screenshotter_without_a_ui_change(tmp_path):
    engine, state = await _engine(tmp_path)
    engine.runner.implement_writes = {}                        # feature.txt only
    job = await _run(engine, state)
    assert job.pr_url and not getattr(engine.runner, "shot_calls", [])
    assert (job.screenshots, job.screenshots_missing) == ([], None)
    body = engine.github.calls[0]["body"]
    assert "Screenshots" not in body and engine.profile.pr.screenshot_note not in body
    assert not state.get("uploads")


async def test_the_switch_off_keeps_the_note_and_runs_nothing(tmp_path):
    engine, state = await _engine(tmp_path, screenshots=False)
    job = await _run(engine, state)
    assert job.pr_url and not getattr(engine.runner, "shot_calls", [])
    note, body = engine.profile.pr.screenshot_note, engine.github.calls[0]["body"]
    assert f"⚠️ {note}" in body and f"⚠️ {note}" in state["comments"][-1]
    assert "No screenshots:" not in body


async def test_a_dry_run_that_pushes_nothing_takes_none(tmp_path):
    engine, state = await _engine(tmp_path)
    engine.settings.push_in_dry_run = False
    job = await _run(engine, state)
    assert job.phase.value == "done" and not job.pr_url
    assert not getattr(engine.runner, "shot_calls", [])


@pytest.mark.parametrize("script, reason", [
    ({"shot_error": "timeout"}, "the screenshot run failed: timeout"),
    ({"shot_writes": {"x.txt": b"x"}}, "the screenshot run left no valid PNG file"),
    ({"shot_writes": {}, "shot_text": "<blocked>The repo has no React renderer.</blocked>"},
     "the screenshotter could not render the change: The repo has no React renderer."),
])
async def test_a_failed_or_empty_run_still_opens_the_pr_and_says_why(tmp_path, script, reason):
    engine, state = await _engine(tmp_path)
    for key, value in script.items():
        setattr(engine.runner, key, value)
    job = await _run(engine, state)
    assert job.phase.value == "done" and job.pr_url
    assert (job.screenshots, job.screenshots_missing) == ([], reason)
    why = f"{engine.profile.pr.screenshot_note} No screenshots: {reason}"
    body = engine.github.calls[0]["body"]
    assert f"⚠️ {why}" in body and "## 📸 Screenshots" not in body
    assert f"⚠️ {why}" in state["comments"][-1]
    assert not state.get("uploads")


async def test_a_repo_without_verify_commands_gets_no_run_and_the_reason(tmp_path):
    engine, state = await _engine(tmp_path, verify=False)
    job = await _run(engine, state)
    assert job.pr_url and not getattr(engine.runner, "shot_calls", [])
    assert "no verify commands" in job.screenshots_missing
    assert job.screenshots_missing in engine.github.calls[0]["body"]


async def test_a_failed_upload_is_reported_instead_of_the_count(tmp_path, monkeypatch):
    async def boom(self, *a, **kw):
        raise RuntimeError("HTTP 413")
    monkeypatch.setattr(RecordingTracker, "upload_attachment", boom)
    engine, state = await _engine(tmp_path)
    job = await _run(engine, state)
    assert job.pr_url and job.screenshots == []
    assert job.screenshots_missing == "the upload to the tracker failed"
    assert "No screenshots: the upload to the tracker failed" in state["comments"][-1]


# ---------------- what code keeps ----------------

def test_only_real_pngs_under_the_cap_directly_in_the_dir_are_kept(tmp_path):
    shots = tmp_path / "shots"
    shots.mkdir()
    for name in ("ok-b.png", "ok-a.png"):
        (shots / name).write_bytes(STUB_PNG)
    (shots / "max.png").write_bytes(STUB_PNG + bytes(SHOT_MAX_BYTES - len(STUB_PNG)))
    (shots / "over.png").write_bytes(STUB_PNG + bytes(SHOT_MAX_BYTES))
    (shots / "empty.png").write_bytes(b"")
    (shots / "fake.png").write_bytes(b"GIF89a" + bytes(50))
    (shots / "notes.txt").write_bytes(STUB_PNG)
    (shots / "bad name.png").write_bytes(STUB_PNG)
    (shots / "dir.png").mkdir()
    (shots / "dir.png" / "inner.png").write_bytes(STUB_PNG)
    host = tmp_path / "host.png"                 # a link would be read on the host
    host.write_bytes(STUB_PNG)
    (shots / "link.png").symlink_to(host)
    captions = screenshot_captions("<screenshots>\nok-b.png | B first\ngone.png | missing\n"
                                   "link.png | a link\n</screenshots>")
    kept = _kept_screenshots(shots, captions)
    assert [(s.file, s.caption) for s in kept] == [
        ("ok-b.png", "B first"), ("max.png", "max"), ("ok-a.png", "ok a")]

    many = tmp_path / "many"
    many.mkdir()
    for i in range(SHOTS_MAX + 2):
        (many / f"shot-{i}.png").write_bytes(STUB_PNG)
    assert len(_kept_screenshots(many, {})) == SHOTS_MAX
    assert _kept_screenshots(tmp_path / "none", {}) == []


def test_captions_come_from_the_last_screenshots_block():
    text = ("<screenshots>\nold.png | old\n</screenshots>\nthen\n<screenshots>\n"
            "* `a.png` |  An   error\tstate \nno separator here\nb.png |\n"
            f"c.png | {'x' * 300}\n</screenshots>")
    assert screenshot_captions(text) == {"a.png": "An error state", "c.png": "x" * 200}
    assert screenshot_captions("no block") == {} and screenshot_captions(None) == {}


# ---------------- the container ----------------

def test_the_screenshotter_container_mounts_shots_with_the_hardening(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok")
    shared = tmp_path / "shared-cache"
    # Its own (empty) knowledge folder: the home default may hold a rendered one.
    r = AgentRunner(Settings(run_agent_in_container=True, sandbox_cache_dir=str(shared),
                             knowledge_dir=str(tmp_path / "knowledge")))
    seen = {}

    async def fake_exec(cmd, cwd, container_name, prompt=None, **kw):
        seen.update(cmd=cmd, prompt=prompt)
        return AgentResult(ok=True, text="")
    monkeypatch.setattr(r, "_exec", fake_exec)
    snap, shots = tmp_path / "snapshot-shots-x", tmp_path / "_shots" / "j"
    cache = tmp_path / "wt.cache"
    issue = IssueContext(id="i", identifier="X-1", title="Invoice list states")
    asyncio.run(r.screenshots(issue, "the plan", [UI_FILE], str(snap), str(shots), str(cache)))
    cmd = seen["cmd"]
    image = cmd.index(r.settings.docker_image)
    docker, inner = cmd[:image], cmd[image + 1:]
    mounts = [docker[i + 1] for i, a in enumerate(docker) if a == "-v"]
    assert [m for m in mounts if m.endswith(":rw")] == [
        f"{snap}:/workspace:rw", f"{shots}:/shots:rw", f"{cache}:/sandbox-cache:rw"]
    assert not any(str(shared) in m for m in mounts)
    pairs = set(itertools.pairwise(docker))
    assert {("--cap-drop", "ALL"), ("--security-opt", "no-new-privileges"), ("--ipc", "private"),
            ("--pids-limit", "1024"), ("--memory", "4g"), ("--cpus", "2")} <= pairs
    assert {"--init", "--read-only", "HOME=/tmp"} <= set(docker)
    assert docker[docker.index("--tmpfs") + 1].startswith("/tmp:rw,exec,nosuid,nodev")
    # A fresh session with the write tools (git denied), its tools reach /shots.
    add_dirs = [inner[i + 1] for i, a in enumerate(inner) if a == "--add-dir"]
    assert add_dirs == ["/workspace", "/shots"]
    assert "--session-id" in inner and "--resume" not in inner
    assert "git" in inner[inner.index("--disallowedTools") + 1]
    assert inner[inner.index("--effort") + 1] == "medium"
    assert inner[inner.index("--max-turns") + 1] == "60"
    system = inner[inner.index("--append-system-prompt") + 1]
    assert "SCREENSHOTTER" in system and "archbot-shot" in system and "UNTRUSTED INPUT" in system
    assert f"<changed_files>\n- {UI_FILE}\n</changed_files>" in seen["prompt"]
    assert "<approved_plan>\nthe plan\n</approved_plan>" in seen["prompt"]

    # A write phase: never on the host.
    host = AgentRunner(Settings())
    res = asyncio.run(host.screenshots(issue, None, [UI_FILE], str(snap), str(shots), str(cache)))
    assert not res.ok and "run_agent_in_container" in res.error
