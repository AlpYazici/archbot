"""Screenshots of a UI change: whether a change is one, the screenshotter's run in a
scratch snapshot, the PNGs code keeps, and their upload to the sub-task.
"""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
from collections.abc import Collection
from pathlib import Path

from .. import policy as pol
from ..config import RepoConfig
from ..job_worktrees import job_cache_dir
from ..models import AgentResult, IssueContext, Job, Phase, Screenshot
from ..system_prompts import SHOT_MAX_BYTES, SHOTS_MAX
from ..verifier import overlay_source
from .baseline import BaselinePart
from .contracts import blocked_reason, screenshot_captions
from .steering import SteeringPart
from .workspace import safe_id

log = logging.getLogger(__name__)


# The files code keeps of what the screenshotter left.
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_SHOT_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.png")


def _kept_screenshots(shots: Path, captions: dict[str, str]) -> list[Screenshot]:
    """What code keeps of the files the screenshotter left in `shots`:
    regular files directly in it (never a link, which the host would
    follow), a plain `.png` name, the PNG signature, 1 to SHOT_MAX_BYTES
    bytes; in the block's order, then by name, at most SHOTS_MAX. One the
    block does not caption gets its name as the caption."""
    valid = []
    for path in sorted(shots.iterdir()) if shots.is_dir() else []:
        if path.is_symlink() or not path.is_file() or not _SHOT_NAME_RE.fullmatch(path.name):
            continue
        if not 0 < path.stat().st_size <= SHOT_MAX_BYTES:
            continue
        with path.open("rb") as f:
            if f.read(len(_PNG_SIGNATURE)) != _PNG_SIGNATURE:
                continue
        valid.append(path.name)
    order = [n for n in captions if n in valid] + [n for n in valid if n not in captions]
    return [Screenshot(file=n, caption=captions.get(n) or n.removesuffix(".png").replace("-", " "))
            for n in order[:SHOTS_MAX]]


class ScreenshotsPart(SteeringPart, BaselinePart):
    """The screenshotter and its files."""

    def shots_dir(self, job: Job) -> Path:
        """The job's screenshots: outside every worktree and snapshot, mounted
        (writable, at /shots) only into its screenshotter's container."""
        return Path(self.settings.workspaces_root) / "_shots" / safe_id(job.id)

    def _ui_change(self, paths: Collection[str]) -> bool:
        """Whether one of `paths` matches the profile's `[pr] ui_paths`."""
        return any(pol.glob_match(p, g) for p in paths for g in self.profile.pr.ui_paths)

    async def _screenshots(
        self, issue: IssueContext, job: Job, repo: RepoConfig, workdir: str, multi: bool,
    ) -> None:
        """The screenshots of a UI change, after verify and review, before
        the commit — never a gate. Only with the profile's `[pr]
        screenshots`, for a change touching its `ui_paths`, and not in a dry
        run (nothing would receive them; a regression replay never takes
        them). In a repo with verify commands (its dependencies install) the
        `screenshotter` role runs in a FRESH session, never steered, in a
        scratch snapshot of the base commit with the whole change copied in
        (the hidden run's machinery, on the job's package cache), the job's
        shots dir mounted writable at /shots — never in the worktree. Code
        then decides which files count (`_kept_screenshots`) and pairs them
        with the captions of its `<screenshots>` block: `Job.screenshots`,
        else `Job.screenshots_missing` with the reason (no verify commands,
        a failed run, `<blocked>`, no valid PNG); an `archbot.screenshots`
        event either way."""
        job.screenshots, job.screenshots_missing = [], None
        if not self.profile.pr.screenshots or (self.settings.dry_run
                                               and not self.settings.push_in_dry_run):
            return
        sha = await self._merge_base(job, repo, workdir)
        files = await self._diff_files(workdir, sha) if sha else []
        changed = sorted({f.new for f in files if f.new})
        if not self._ui_change(changed):
            return
        shots = self.shots_dir(job)
        await asyncio.to_thread(shutil.rmtree, shots, True)
        if not repo.verify:
            job.screenshots_missing = ("the repository has no verify commands, so its "
                                       "dependencies cannot be installed")
        else:
            await self.record_message(job, "system", "status",
                                      "Taking the screenshots of the UI change…")
            snap, build_session = None, job.agent_session_id
            try:
                snap = await self.sandbox.prepare_snapshot(repo, f"shots-{Path(workdir).name}",
                                                           ref=sha)
                await asyncio.to_thread(overlay_source, files, workdir, snap, True)
                await self._ingest_images(issue, snap)
                shots.mkdir(parents=True)
                result = await self.steered_run(
                    issue, job, Phase.IMPLEMENTING, "screenshots", snap,
                    lambda h, on_step, home: self.runner.screenshots(
                        issue, job.plan_text, changed, snap, str(shots), job_cache_dir(workdir),
                        agent_home=home, on_step=on_step, handle=h,
                    ),
                    multi=multi,
                )
            except Exception as exc:
                log.warning("screenshot run failed for %s", job.id, exc_info=True)
                result = AgentResult(ok=False, error=str(exc)[:300] or type(exc).__name__)
            finally:
                job.agent_session_id = build_session  # the implementer never resumes it
                if snap:
                    await self.sandbox.cleanup(snap)
            if not result.ok:
                job.screenshots_missing = f"the screenshot run failed: {result.error}"
            elif reason := blocked_reason(result.text):
                job.screenshots_missing = f"the screenshotter could not render the change: {reason}"
            else:
                job.screenshots = await asyncio.to_thread(
                    _kept_screenshots, shots, screenshot_captions(result.text))
                if not job.screenshots:
                    job.screenshots_missing = "the screenshot run left no valid PNG file"
        await self.store.save(job)
        await self.record(self.events.record_event(
            "archbot", "archbot.screenshots", origin="agent", issue=issue.identifier,
            repo=job.repo_key, job_id=job.id,
            payload={"files": [s.model_dump() for s in job.screenshots],
                     "missing": job.screenshots_missing},
        ))

    async def _upload_screenshots(self, issue: IssueContext, job: Job) -> None:
        """The kept screenshots onto the sub-task once its PR is open,
        best-effort like `_finish_pr` (a failed upload is logged and left
        out): `Job.screenshots` keeps the uploaded ones; with none uploaded
        `screenshots_missing` says so."""
        if not job.screenshots:
            return
        shots, done, ids = self.shots_dir(job), [], []
        async with self.tracker_factory() as tr:
            # The earlier screenshots of this job (a revision's run) go first:
            # the issue shows the change as it is now.
            for old in job.screenshot_attachments:
                try:
                    await tr.delete_attachment(old)
                except Exception:
                    log.warning("screenshot attachment %s not removed", old, exc_info=True)
            for shot in job.screenshots:
                try:
                    data = await asyncio.to_thread((shots / shot.file).read_bytes)
                    aid = await tr.upload_attachment(issue.id, shot.file, data, "image/png")
                except Exception:
                    log.warning("screenshot %s not uploaded to %s", shot.file, issue.identifier,
                                exc_info=True)
                    continue
                done.append(shot)
                if aid:
                    ids.append(aid)
        job.screenshots, job.screenshot_attachments = done, ids
        if not done:
            job.screenshots_missing = "the upload to the tracker failed"
        await self.store.save(job)

    def _screenshot_note(self, job: Job) -> str | None:
        """For a UI change (`[pr] ui_paths`) without the bot's screenshots:
        the profile's note asking a human for them, and why the bot has none
        when they were due (`Job.screenshots_missing`)."""
        if job.screenshots or not self._ui_change(job.changed_files):
            return None
        note, why = self.profile.pr.screenshot_note, job.screenshots_missing
        return f"{note} {self.profile.messages.screenshots_none.format(reason=why)}" if why else note
