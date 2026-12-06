"""GitHub PR operations via the `gh` CLI.

Opens a PR from the task branch into the base branch (a draft unless the
project's `[pr] draft` is false). Auth is the GitHub App's token when one is
configured (github_auth.py), else the host's `gh` login. Gated by dry_run like
all other writes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re

from . import git_ops, github_auth
from .config import Settings

log = logging.getLogger(__name__)


class GitHubError(RuntimeError):
    pass


_SLUG_RE = re.compile(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$")


def repo_slug(remote: str) -> str | None:
    """`owner/name` from a GitHub remote (https or ssh); None otherwise."""
    m = _SLUG_RE.search(remote.strip())
    return m.group(1) if m else None


_PR_URL_RE = re.compile(r"github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)")


def pr_ref(url: str | None) -> tuple[str, int] | None:
    """(`owner/name`, number) of a github.com PR URL; None otherwise."""
    m = _PR_URL_RE.search(url or "")
    return (m.group(1), int(m.group(2))) if m else None


# GraphQL enums -> the dashboard's lowercase states.
_CI_STATES = {"SUCCESS": "success", "FAILURE": "failure", "ERROR": "failure",
              "PENDING": "pending", "EXPECTED": "pending"}
_PR_FIELDS = ("number state isDraft additions deletions changedFiles reviewDecision updatedAt "
              "mergedAt closedAt commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }")
_STATE_BATCH = 40       # PRs per GraphQL query
_FILES_MAX_PAGES = 30   # the files API stops at 3000 files anyway


# GitHub refuses a PR or comment body over 65,536 characters; kept well under
# it (and under the kernel's per-argument limit, the body goes through argv).
_BODY_CHARS = 60_000


def _fit(body: str) -> str:
    if len(body) <= _BODY_CHARS:
        return body
    return body[:_BODY_CHARS] + "\n\n… (cut: the full text is in the job's conversation on the dashboard)"


def _pr_state(node: dict) -> dict:
    commits = (node.get("commits") or {}).get("nodes") or []
    rollup = ((commits[0].get("commit") or {}).get("statusCheckRollup") or {}) if commits else {}
    return {
        "state": (node.get("state") or "").lower() or None,
        "draft": bool(node.get("isDraft")),
        "ci": _CI_STATES.get(rollup.get("state") or ""),
        "review": (node.get("reviewDecision") or "").lower() or None,
        "additions": node.get("additions"),
        "deletions": node.get("deletions"),
        "changed_files": node.get("changedFiles"),
        "updated_at": node.get("updatedAt"),
        "merged_at": node.get("mergedAt"),
        "closed_at": node.get("closedAt"),
    }


async def gh_run(
    args: list[str], cwd: str, check: bool = True, slug: str | None = None,
) -> tuple[int, str, str]:
    """Run gh. `slug` (`owner/name`, or an owner alone) selects the owner whose
    App token is used; without it the owner is that of the clone at `cwd`."""
    owner = slug.split("/")[0] if slug else await git_ops.remote_owner(cwd, "origin")
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={**os.environ, **await github_auth.env(owner)},
    )
    out_b, err_b = await proc.communicate()
    out, err = out_b.decode().strip(), err_b.decode().strip()
    rc = proc.returncode or 0
    if check and rc != 0:
        raise GitHubError(f"{' '.join(args)} failed [{rc}]: {err or out}")
    return rc, out, err


class GitHubClient:
    def __init__(self, settings: Settings):
        self.settings = settings

    async def failed_ci_log(self, repo_slug: str, head_sha: str, max_bytes: int) -> str:
        """Failed-step logs of the runs on `head_sha` (tail, capped)."""
        rc, out, err = await gh_run(
            [self.settings.gh_bin, "run", "list", "--repo", repo_slug, "--commit", head_sha,
             "--json", "databaseId,conclusion,name"], cwd=".", check=False, slug=repo_slug,
        )
        if rc != 0:
            raise GitHubError(f"gh run list {repo_slug}@{head_sha[:8]} failed: {err or out}")
        logs = []
        for run in json.loads(out or "[]"):
            if run.get("conclusion") != "failure":
                continue
            rc, log_out, _ = await gh_run(
                [self.settings.gh_bin, "run", "view", str(run["databaseId"]), "--repo", repo_slug,
                 "--log-failed"], cwd=".", check=False, slug=repo_slug,
            )
            logs.append(f"== {run.get('name')} ==\n{log_out[-max_bytes:]}")
        return "\n\n".join(logs)[-max_bytes:]

    async def _api(self, repo_slug: str, path: str):
        """GET `path` of the REST API (JSON) with the repo owner's credentials."""
        rc, out, err = await gh_run([self.settings.gh_bin, "api", path], cwd=".", check=False,
                                    slug=repo_slug)
        if rc != 0:
            raise GitHubError(f"gh api {path} failed: {err or out}")
        return json.loads(out or "null")

    async def _api_write(self, repo_slug: str, method: str, path: str, payload: dict) -> tuple[int, str, str]:
        """`method` (POST / PUT) on `path` of the REST API with a JSON body
        (on stdin, never in argv) and the repo owner's credentials."""
        proc = await asyncio.create_subprocess_exec(
            self.settings.gh_bin, "api", "--method", method, path, "--input", "-",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={**os.environ, **await github_auth.env(repo_slug.split("/")[0])},
        )
        out_b, err_b = await proc.communicate(json.dumps(payload).encode())
        return proc.returncode or 0, out_b.decode().strip(), err_b.decode().strip()

    async def pulls(self, repo_slug: str, state: str, page: int, per_page: int) -> list[dict]:
        """One page of the repo's PRs (`open` / `all`), latest update first."""
        return await self._api(repo_slug, f"repos/{repo_slug}/pulls?state={state}&sort=updated"
                                          f"&direction=desc&per_page={per_page}&page={page}")

    async def pull(self, repo_slug: str, number: int) -> dict:
        """One PR in full (merged, additions/deletions, merged_by …)."""
        return await self._api(repo_slug, f"repos/{repo_slug}/pulls/{number}")

    async def pr_files(self, repo_slug: str, number: int) -> list[dict]:
        """Every file of a PR with its unified-diff `patch` (absent for binary
        or very large files), paginated."""
        out: list[dict] = []
        for page in range(1, _FILES_MAX_PAGES + 1):
            batch = await self._api(repo_slug, f"repos/{repo_slug}/pulls/{number}/files"
                                               f"?per_page=100&page={page}")
            out += batch
            if len(batch) < 100:
                break
        return out

    async def compare(self, repo_slug: str, base: str, head: str) -> dict:
        """What changed from commit `base` to `head`: `status` (ahead /
        identical / behind / diverged) and the `files` with their unified-diff
        `patch` (absent for binary or very large files; at most 300 files)."""
        return await self._api(repo_slug, f"repos/{repo_slug}/compare/{base}...{head}")

    async def pr_states(self, urls: list[str]) -> tuple[dict[str, dict], list[str]]:
        """Live state of many PRs (open / merged / closed, draft, CI rollup,
        review decision, size), keyed by PR URL — one GraphQL query per owner
        and batch, each with that owner's credentials. Returns the states and
        the errors of batches that failed (their PRs are simply missing)."""
        by_owner: dict[str, list[tuple[str, str, int]]] = {}
        for url in dict.fromkeys(urls):
            ref = pr_ref(url)
            if ref:
                by_owner.setdefault(ref[0].split("/")[0], []).append((url, *ref))
        states: dict[str, dict] = {}
        errors: list[str] = []
        for owner, prs in by_owner.items():
            for i in range(0, len(prs), _STATE_BATCH):
                batch = prs[i:i + _STATE_BATCH]
                query = "query {" + " ".join(
                    f'p{k}: repository(owner: "{slug.split("/")[0]}", name: "{slug.split("/")[1]}") '
                    f"{{ pullRequest(number: {n}) {{ {_PR_FIELDS} }} }}"
                    for k, (_, slug, n) in enumerate(batch)
                ) + "}"
                try:
                    rc, out, err = await gh_run([self.settings.gh_bin, "api", "graphql", "-f",
                                                 f"query={query}"], cwd=".", check=False,
                                                slug=batch[0][1])
                except Exception as exc:  # noqa: BLE001 — one owner's credentials; the rest still load
                    errors.append(f"{owner}: {exc}"[:200])
                    continue
                try:
                    data = (json.loads(out or "{}").get("data")) or {}
                except ValueError:
                    data = {}
                if rc != 0 and not data:
                    errors.append(f"{owner}: {(err or out)[:200]}")
                    continue
                for k, (url, _, _) in enumerate(batch):
                    node = (data.get(f"p{k}") or {}).get("pullRequest")
                    if node:
                        states[url] = _pr_state(node)
        return states, errors

    async def approved_prs(self, slugs: list[str]) -> list[dict]:
        """The open, ready PRs of the repositories `slugs` whose review
        decision is APPROVED (approved, no change request standing):
        [{url, title, author (login), head (branch)}]. One search per owner,
        with its credentials; an owner whose search fails is left out."""
        by_owner: dict[str, list[str]] = {}
        for slug in dict.fromkeys(slugs):
            by_owner.setdefault(slug.split("/")[0], []).append(slug)
        query = ("query($q: String!) { search(query: $q, type: ISSUE, first: 100) { nodes { "
                 "... on PullRequest { url title isDraft reviewDecision headRefName author { login } } } } }")
        found: list[dict] = []
        for owner, repos in by_owner.items():
            q = " ".join(["is:pr", "is:open", "draft:false", "review:approved", *(f"repo:{s}" for s in repos)])
            try:
                rc, out, err = await gh_run([self.settings.gh_bin, "api", "graphql",
                                             "-f", f"query={query}", "-f", f"q={q}"],
                                            cwd=".", check=False, slug=repos[0])
            except github_auth.GitHubAuthError as exc:   # e.g. the App not installed on the owner
                rc, out, err = 1, "", str(exc)
            if rc != 0:
                log.warning("approved PRs of %s unavailable: %s", owner, (err or out)[:200])
                continue
            try:
                nodes = (((json.loads(out or "{}").get("data") or {}).get("search") or {}).get("nodes")) or []
            except ValueError:
                continue
            found += [{"url": n["url"], "title": n.get("title") or "", "head": n.get("headRefName") or "",
                       "author": (n.get("author") or {}).get("login") or ""}
                      for n in nodes if n and n.get("reviewDecision") == "APPROVED" and not n.get("isDraft")]
        return found

    async def reviews(self, repo_slug: str, number: int) -> list[dict]:
        """Every review of a PR, oldest first."""
        out: list[dict] = []
        page = 1
        while True:
            batch = await self._api(repo_slug, f"repos/{repo_slug}/pulls/{number}/reviews"
                                               f"?per_page=100&page={page}")
            out += batch
            if len(batch) < 100:
                return out
            page += 1

    async def check_runs(self, repo_slug: str, sha: str) -> list[dict]:
        data = await self._api(repo_slug, f"repos/{repo_slug}/commits/{sha}/check-runs?per_page=100")
        return data.get("check_runs", [])

    async def commit_author(self, repo_slug: str, sha: str) -> str | None:
        """GitHub login of a commit's author (None when its email maps to no
        account). The list endpoint: one commit without its file diffs."""
        data = await self._api(repo_slug, f"repos/{repo_slug}/commits?sha={sha}&per_page=1")
        return ((data[0].get("author") or {}).get("login")) if data else None

    async def checks_state(self, repo_slug: str, sha: str) -> str:
        """Combined state of every check run on a commit: `pending` while any
        runs, `failure` if any failed, else `success`."""
        runs = await self.check_runs(repo_slug, sha)
        if any(r.get("status") != "completed" for r in runs):
            return "pending"
        bad = {"failure", "cancelled", "timed_out", "action_required", "startup_failure"}
        return "failure" if any(r.get("conclusion") in bad for r in runs) else "success"

    async def review_comments(self, repo_slug: str, number: int, review_id: int) -> list[dict]:
        """Inline comments of one review: [{id, in_reply_to_id, path, line,
        body}] (`in_reply_to_id`: the comment a reply answers, None for a
        thread's first), every page."""
        comments: list[dict] = []
        page = 1
        while True:
            rc, out, err = await gh_run(
                [self.settings.gh_bin, "api",
                 f"repos/{repo_slug}/pulls/{number}/reviews/{review_id}/comments?per_page=100&page={page}"],
                cwd=".", check=False, slug=repo_slug,
            )
            if rc != 0:
                raise GitHubError(f"review comments {repo_slug}#{number} failed: {err or out}")
            batch = json.loads(out or "[]")
            comments += batch
            if len(batch) < 100:
                break
            page += 1
        return [{"id": c.get("id"), "in_reply_to_id": c.get("in_reply_to_id"), "path": c.get("path"),
                 "line": c.get("line") or c.get("original_line"), "body": c.get("body")}
                for c in comments]

    async def reply_comment(self, repo_slug: str, number: int, comment_id: int, body: str) -> bool:
        """Reply in the thread of an inline review comment (`comment_id`:
        the thread's first). False in dry_run."""
        if self.settings.dry_run:
            log.info("[dry_run] skipping the reply to comment %d on %s#%d", comment_id, repo_slug, number)
            return False
        rc, out, err = await self._api_write(
            repo_slug, "POST", f"repos/{repo_slug}/pulls/{number}/comments/{comment_id}/replies",
            {"body": _fit(body)})
        if rc != 0:
            raise GitHubError(f"reply to comment {comment_id} on {repo_slug}#{number} failed: {err or out}")
        return True

    async def pr_comment(self, repo_slug: str, number: int, body: str) -> bool:
        if self.settings.dry_run:
            log.info("[dry_run] skipping PR comment on %s#%d", repo_slug, number)
            return False
        await gh_run([self.settings.gh_bin, "pr", "comment", str(number), "--repo", repo_slug,
                      "--body", _fit(body)], cwd=".", slug=repo_slug)
        return True

    async def recent_merged(self, repo_slug: str, limit: int = 5) -> list[dict]:
        """The repo's latest merged PRs (title, url, mergedAt) — work-package context."""
        rc, out, err = await gh_run(
            [self.settings.gh_bin, "pr", "list", "--repo", repo_slug, "--state", "merged",
             "--limit", str(limit), "--json", "title,url,mergedAt"],
            cwd=".", check=False, slug=repo_slug,
        )
        if rc != 0:
            raise GitHubError(f"gh pr list merged {repo_slug} failed: {err or out}")
        return json.loads(out or "[]")

    async def pr_info(self, repo_slug: str, number: int) -> dict:
        """Title, body, head/base refs, draft flag, state (OPEN / CLOSED /
        MERGED), author and requested reviewers (`reviewRequests`: [{login}],
        a team by its name) of a PR (read)."""
        rc, out, err = await gh_run(
            [self.settings.gh_bin, "pr", "view", str(number), "--repo", repo_slug, "--json",
             "title,body,headRefName,baseRefName,isDraft,state,author,url,reviewRequests"],
            cwd=".", check=False, slug=repo_slug,
        )
        if rc != 0:
            raise GitHubError(f"gh pr view {repo_slug}#{number} failed: {err or out}")
        return json.loads(out)

    async def post_review(
        self, repo_slug: str, number: int, body: str, comments: list[dict], event: str = "COMMENT",
        commit_id: str | None = None,
    ) -> int | None:
        """Post a review — `event` COMMENT, or APPROVE (the factory review of
        a person's PR when it is clean); never REQUEST_CHANGES, and the bot
        never merges. Inline `comments` ({path, line, body}) must sit on
        lines of the diff; if GitHub rejects them the review is posted again
        without them (their text is already in the body). `commit_id`: the
        commit the review judged (it stays on it when the PR moves on).
        Returns the review's id; None in dry_run."""
        if self.settings.dry_run:
            log.info("[dry_run] skipping %s review on %s#%d (%d inline)", event, repo_slug, number,
                     len(comments))
            return None
        for inline in (comments, []):
            payload = {"event": event, "body": body,
                       "comments": [{**c, "side": "RIGHT"} for c in inline]}
            if commit_id:
                payload["commit_id"] = commit_id
            rc, out, err = await self._api_write(repo_slug, "POST",
                                                 f"repos/{repo_slug}/pulls/{number}/reviews", payload)
            if rc == 0:
                return json.loads(out or "{}").get("id")
            log.warning("review post on %s#%d failed (%d inline): %s",
                        repo_slug, number, len(inline), err[:300])
            if not inline:
                break
        raise GitHubError(f"could not post the review on {repo_slug}#{number}")

    async def dismiss_review(self, repo_slug: str, number: int, review_id: int, message: str) -> bool:
        """Dismiss one review of a PR (the bot's own approval it withdraws)
        with `message`. False in dry_run."""
        if self.settings.dry_run:
            log.info("[dry_run] skipping the dismissal of review %d on %s#%d", review_id, repo_slug, number)
            return False
        rc, out, err = await self._api_write(
            repo_slug, "PUT", f"repos/{repo_slug}/pulls/{number}/reviews/{review_id}/dismissals",
            {"message": message, "event": "DISMISS"})
        if rc != 0:
            raise GitHubError(f"dismissing review {review_id} on {repo_slug}#{number} failed: {err or out}")
        return True

    async def request_reviewers(self, repo_slug: str, number: int, reviewers: list[str]) -> bool:
        """Ask `reviewers` (GitHub logins) to review an existing PR, best
        effort: False when GitHub refuses (logged) and in dry_run."""
        if self.settings.dry_run:
            log.info("[dry_run] skipping the review request %s on %s#%d", reviewers, repo_slug, number)
            return False
        return await self._add_reviewers(f"https://github.com/{repo_slug}/pull/{number}", reviewers,
                                         cwd=".", slug=repo_slug)

    async def _add_reviewers(
        self, pr_url: str, reviewers: list[str], cwd: str, slug: str | None = None,
    ) -> bool:
        """`gh pr edit --add-reviewer`: a login GitHub refuses (not a
        collaborator) is logged, never raised."""
        rc, out, err = await gh_run([self.settings.gh_bin, "pr", "edit", pr_url, "--add-reviewer",
                                     ",".join(reviewers)], cwd=cwd, check=False, slug=slug)
        if rc != 0:
            log.warning("review request %s on %s failed: %s", reviewers, pr_url, err or out)
        return rc == 0

    async def existing_pr_url(self, cwd: str, head_branch: str) -> str | None:
        """The OPEN PR of `head_branch`, if any — a closed one (a human closed
        it, the branch came back) never stands in for a new PR."""
        rc, out, _ = await gh_run(
            [self.settings.gh_bin, "pr", "view", head_branch, "--json", "url,state"],
            cwd=cwd,
            check=False,
        )
        try:
            pr = json.loads(out) if rc == 0 else {}
        except ValueError:
            return None
        url = pr.get("url") or ""
        return url if pr.get("state") == "OPEN" and url.startswith("http") else None

    async def create_pr(
        self, cwd: str, base: str, head: str, title: str, body: str, reviewers: list[str] = (),
        draft: bool = True,
    ) -> str | None:
        """Create a PR head->base — a draft unless `draft` is off (the
        project's `[pr] draft`) — and ask `reviewers` (GitHub logins) for a
        review, best effort. Returns the PR URL, or None in dry_run. If a PR
        already exists for the branch, returns its URL."""
        if self.settings.dry_run:
            log.info("[dry_run] skipping gh pr create %s -> %s (%s)", head, base, title)
            return None

        existing = await self.existing_pr_url(cwd, head)
        if existing:
            log.info("PR already exists for %s: %s", head, existing)
            return existing

        args = [
            self.settings.gh_bin, "pr", "create",
            "--base", base,
            "--head", head,
            "--title", title,
            "--body", _fit(body),
        ]
        if draft:
            args.append("--draft")
        rc, out, err = await gh_run(args, cwd=cwd, check=False)
        if rc != 0:
            # Race: created between our check and now.
            existing = await self.existing_pr_url(cwd, head)
            if existing:
                return existing
            raise GitHubError(f"gh pr create failed: {err or out}")
        # gh prints the PR URL as the last line.
        url = next((ln for ln in reversed(out.splitlines()) if ln.startswith("http")), out)
        log.info("opened PR: %s", url)
        if reviewers:
            # A login GitHub refuses (not a collaborator) never costs the PR.
            await self._add_reviewers(url, list(reviewers), cwd=cwd)
        return url
