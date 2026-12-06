"""Issue screenshot ingestion: ADF `[image:<attachment id>]` placeholders
(adf.py's flattening of media/mediaSingle nodes) are resolved against the
issue's `fields.attachment` list and downloaded host-side (the agent's env has
no Jira credential), placed in the worktree git-excluded, and the issue text
is rewritten so the agent opens them with Read. The gap this closes: the planner
saw only an image's alt text."""

from pathlib import Path

from archbot import attachments, git_ops, prompts
from archbot.attachments import ATTACH_DIR, image_ids, ingest
from archbot.models import Comment, IssueContext, TriggerEvent, TriggerKind
from archbot.simulation import build_engine

URL = "https://example.atlassian.net/rest/api/3/attachment/content/1"
ID = "1"
ID2 = "2"


def _issue(desc: str = "", comments=(), atts=()) -> IssueContext:
    return IssueContext(
        id="i", identifier="X-1", title="t", description=desc,
        comments=[Comment(id=f"c{n}", body=b) for n, b in enumerate(comments)],
        attachments=list(atts),
    )


class _FakeTracker:
    """tracker_factory stand-in recording download calls."""

    def __init__(self, files: dict, calls: list):
        self.files, self.calls = files, calls

    def __call__(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def download_file(self, url: str, max_bytes: int):
        self.calls.append(url)
        return self.files.get(url)


async def _workdir(base: Path, name: str = "wt") -> str:
    wd = base / name
    wd.mkdir()
    await git_ops.run_git(["init", "-q", "."], cwd=str(wd))
    return str(wd)


# ---------------- id extraction ----------------

def test_image_ids_dedup_and_sources():
    issue = _issue(
        desc=f"look: [image:{ID}] and again [image:{ID}]",
        comments=(f"also in a comment [image:{ID2}]",),
    )
    assert image_ids(issue) == [ID, ID2]


def test_image_ids_capped():
    issue = _issue(desc="\n".join(f"[image:{n}]" for n in range(7)))
    assert image_ids(issue) == [str(n) for n in range(attachments.MAX_IMAGES)]


# ---------------- ingest ----------------

async def test_ingest_downloads_localizes_and_excludes(tmp_path):
    wd = await _workdir(tmp_path)
    issue = _issue(
        desc=f"Screenshot: [image:{ID}]",
        atts=[{"id": ID, "title": "shot.png", "url": URL}],
    )
    calls: list = []
    paths = await ingest(_FakeTracker({URL: b"\x89PNG-bytes"}, calls), issue, wd)

    assert calls == [URL] and len(paths) == 1
    local = Path(wd) / paths[0]
    assert local.read_bytes() == b"\x89PNG-bytes" and paths[0].startswith(ATTACH_DIR)
    assert f"[image:{ID}]" not in issue.description and paths[0] in issue.description
    assert issue.local_images == paths and issue.image_map == {ID: paths[0]}
    exclude = (Path(wd) / ".git" / "info" / "exclude").read_text()
    assert ".arch-bot/" in exclude


async def test_ingest_reuses_existing_files(tmp_path):
    # A later event re-fetches the issue (placeholders back in the text) but
    # the persisted worktree already holds the file — no second download.
    wd = await _workdir(tmp_path)
    calls: list = []
    atts = [{"id": ID, "title": "shot.png", "url": URL}]
    tracker = _FakeTracker({URL: b"img"}, calls)
    await ingest(tracker, _issue(desc=f"[image:{ID}]", atts=atts), wd)
    issue2 = _issue(desc=f"[image:{ID}]", atts=atts)
    await ingest(tracker, issue2, wd)
    assert calls == [URL]  # exactly one download ever
    assert issue2.local_images and f"[image:{ID}]" not in issue2.description


async def test_ingest_redownloads_for_fresh_worktree(tmp_path):
    # Non-persisted flow: the text was localized in an earlier phase, the next
    # phase gets a FRESH worktree — the id keys in image_map recover it.
    wd1 = await _workdir(tmp_path, "wt1")
    calls: list = []
    tracker = _FakeTracker({URL: b"img"}, calls)
    issue = _issue(desc=f"[image:{ID}]", atts=[{"id": ID, "title": "shot.png", "url": URL}])
    await ingest(tracker, issue, wd1)

    wd2 = await _workdir(tmp_path, "wt2")
    paths = await ingest(tracker, issue, wd2)
    assert calls == [URL, URL]
    assert paths and (Path(wd2) / paths[0]).is_file()


async def test_ingest_failure_leaves_placeholder_untouched(tmp_path):
    wd = await _workdir(tmp_path)
    issue = _issue(desc=f"[image:{ID}]", atts=[{"id": ID, "title": "shot.png", "url": URL}])
    paths = await ingest(_FakeTracker({}, []), issue, wd)
    assert paths == [] and issue.local_images == []
    assert f"[image:{ID}]" in issue.description and issue.image_map == {}


async def test_ingest_unresolved_id_is_skipped(tmp_path):
    # A placeholder with no matching entry in fields.attachment: never
    # downloaded, left untouched — the flow never blocks on it.
    wd = await _workdir(tmp_path)
    issue = _issue(desc=f"[image:{ID}]")  # no attachments at all
    calls: list = []
    paths = await ingest(_FakeTracker({}, calls), issue, wd)
    assert paths == [] and calls == []
    assert f"[image:{ID}]" in issue.description


# ---------------- prompt rendering ----------------

def test_issue_block_renders_images_hint():
    issue = _issue(desc="text")
    issue.local_images = [f"{ATTACH_DIR}/img-abc.png"]
    block = prompts._issue_block(issue)
    assert "<images>" in block and f"{ATTACH_DIR}/img-abc.png" in block
    assert "Read" in block


def test_issue_block_no_images_no_hint():
    assert "<images>" not in prompts._issue_block(_issue(desc="text"))


# ---------------- end-to-end through the engine ----------------

async def test_engine_ingests_images_and_keeps_them_out_of_the_pr(tmp_path):
    engine, state = await build_engine(tmp_path)  # no gate: plan -> PR
    issue = state["issue"]
    issue.description += f"\n\n[image:{ID}]"
    issue.attachments = [{"id": ID, "title": "error.png", "url": URL}]
    state["files"] = {URL: b"\x89PNG fake"}
    await engine.handle(TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=issue.id))

    job = (await engine.store.get_for_issue(issue.id))[0]
    assert job.phase.value == "done" and job.pr_url
    # The prompts saw local paths, not the auth-gated download URL…
    assert issue.local_images and f"[image:{ID}]" not in issue.description
    assert ATTACH_DIR in issue.description
    # …and the downloaded image never entered the commit/PR.
    assert not any(".arch-bot" in f for f in job.changed_files)


async def test_ingest_never_writes_through_a_planted_link(tmp_path):
    """The agent made `.arch-bot` a link to a host directory: no image is
    written there (it would land outside the worktree)."""
    wd = await _workdir(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (Path(wd) / ".arch-bot").symlink_to(outside)
    issue = _issue(desc=f"Screenshot: [image:{ID}]", atts=[{"id": ID, "title": "shot.png", "url": URL}])
    calls: list = []
    assert await ingest(_FakeTracker({URL: b"\x89PNG-bytes"}, calls), issue, wd) == []
    assert calls == [] and list(outside.iterdir()) == []
