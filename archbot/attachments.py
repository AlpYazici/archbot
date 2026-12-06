"""Inline issue screenshots, made visible to the agent.

Jira Cloud attachment downloads need the bot's own Basic-auth credential,
which the agent's sandboxed environment never holds — so an embedded image is
invisible to it. `adf_to_text` (adf.py) already flattens ADF `media`/
`mediaSingle` nodes to "[image:<attachment id>]" placeholders; this module
resolves each id against the issue's `fields.attachment` list, downloads the
file host-side, drops it into the worktree (git-excluded — it can never enter
a PR), and rewrites the issue text to the local path so the agent opens it
with its Read tool.
"""

from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path

from . import git_ops
from .models import IssueContext

log = logging.getLogger(__name__)

# adf.py's placeholder for a flattened ADF media/mediaSingle node.
_IMG_RE = re.compile(r"\[image:([^\]]+)\]")

# Same window prompts._issue_block renders — don't download what isn't shown.
_MAX_COMMENTS = 8
MAX_IMAGES = 5
MAX_IMAGE_BYTES = 8 * 1024 * 1024

_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp")
ATTACH_DIR = ".arch-bot/attachments"


def image_ids(issue: IssueContext) -> list[str]:
    """Inline attachment ids the prompts will render: description and the
    rendered comment window — deduped, in order, capped."""
    texts = [issue.description] + [c.body for c in issue.comments[-_MAX_COMMENTS:]]
    ids: list[str] = []
    for text in texts:
        for m in _IMG_RE.finditer(text or ""):
            if m.group(1) and m.group(1) not in ids:
                ids.append(m.group(1))
    return ids[:MAX_IMAGES]


def _filename(attachment_id: str, url: str) -> str:
    """Stable, id-derived name so a reused worktree never re-downloads."""
    ext = Path(url.split("?", 1)[0]).suffix.lower()
    if ext not in _EXTS:
        ext = ".png"
    return f"img-{hashlib.sha256(attachment_id.encode()).hexdigest()[:12]}{ext}"


def _localize(issue: IssueContext, mapping: dict[str, str]) -> None:
    """Rewrite [image:<id>] placeholders to worktree-relative paths, in place."""

    def sub(text: str) -> str:
        for attachment_id, path in mapping.items():
            text = text.replace(f"[image:{attachment_id}]", path)
        return text

    issue.description = sub(issue.description)
    for c in issue.comments:
        c.body = sub(c.body)
    issue.image_map = dict(mapping)
    issue.local_images = list(mapping.values())


async def ingest(tracker_factory, issue: IssueContext, workdir: str) -> list[str]:
    """Download the issue's inline images into `<workdir>/.arch-bot/attachments`
    and localize the issue text. Idempotent per worktree (existing files are
    reused); a phase running in a FRESH worktree after the text was already
    localized re-downloads from `issue.image_map`'s id keys. An id with no
    matching attachment, or a failed download, leaves its placeholder
    untouched — the flow never blocks on a picture. Returns the
    worktree-relative paths."""
    by_id = {a["id"]: a.get("url") for a in issue.attachments if a.get("id")}
    wanted_ids = list(dict.fromkeys(image_ids(issue) + list(issue.image_map)))
    wanted = {i: by_id[i] for i in wanted_ids if by_id.get(i)}
    if not wanted:
        return []
    if git_ops.symlinked(workdir, ATTACH_DIR):
        # The agent's link: writing through it would land outside the worktree.
        log.warning("%s in %s is (under) a symlink — images not ingested", ATTACH_DIR, workdir)
        return []
    dest = Path(workdir) / ATTACH_DIR
    dest.mkdir(parents=True, exist_ok=True)
    await git_ops.ensure_local_exclude(workdir, ".arch-bot/")
    names = {i: _filename(i, url) for i, url in wanted.items()}
    needed = [i for i in wanted if not (dest / names[i]).is_file()]
    if needed:
        async with tracker_factory() as tr:
            for attachment_id in needed:
                data = await tr.download_file(wanted[attachment_id], MAX_IMAGE_BYTES)
                if data:
                    (dest / names[attachment_id]).write_bytes(data)
                else:
                    log.warning("issue image not ingested: %s", attachment_id)
    mapping = {
        i: f"{ATTACH_DIR}/{names[i]}" for i in wanted if (dest / names[i]).is_file()
    }
    if mapping:
        _localize(issue, mapping)
        log.info("%s: %d issue image(s) in %s", issue.identifier, len(mapping), ATTACH_DIR)
    return issue.local_images
