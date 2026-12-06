"""Low-level git operations with hard safety guards.

Two invariants this module enforces, everywhere:

  1. Work is ALWAYS cut from the latest remote base branch (`test` by default).
     `add_worktree_from_base` fetches the remote ref immediately before branching.
  2. The bot NEVER commits to or pushes onto a protected branch. Branch/worktree
     creation, `commit_all` and `push` all refuse protected names, and `push`
     never force-pushes.

And one more: host git never runs a program the agent planted. The agent
writes the worktree (the sandbox's rw mount), so every call runs with hooks
and the fsmonitor off, and a call in a worktree first checks that its `.git`
is still the link `git worktree add` wrote (`assert_worktree`) — a forged
one would hand host git an agent-made config and hooks.
"""

from __future__ import annotations

import asyncio
import difflib
import logging
import os
import re
import shutil
import signal
import unicodedata
from pathlib import Path

from . import github_auth

log = logging.getLogger(__name__)

# Fallback timeout when a caller does not pass one; overridable per call.
DEFAULT_GIT_TIMEOUT = 300


class GitError(RuntimeError):
    pass


class GitTimeout(GitError):
    """Raised when a git subprocess exceeds its timeout and is killed."""


class ProtectedBranchError(RuntimeError):
    """Raised when an operation would write to a protected branch."""


class UnsafeWorktreeError(RuntimeError):
    """Raised when a worktree's `.git` is no longer the link to its clone:
    host git refuses to run there (no commit, no diff, no push)."""


# Hooks and an fsmonitor command are programs git starts by itself; none ever
# runs host-side. Command-line config beats every config file.
_NO_HOOKS = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")
# In a worktree git reads no system / global config either: only the clone's
# own (and the App token's GIT_CONFIG_* entries).
_WORKTREE_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}

# Worktree path -> the clone it was added from. Every host git call in a
# tracked worktree is checked first (assert_worktree).
_worktrees: dict[str, str] = {}


def track_worktree(workdir: str, clone_dir: str) -> None:
    _worktrees[str(Path(workdir).resolve())] = clone_dir


def worktree_clone(workdir: str) -> str | None:
    """The clone a tracked worktree was added from."""
    return _worktrees.get(str(Path(workdir).resolve()))


def assert_worktree(workdir: str, clone_dir: str) -> None:
    """`<workdir>/.git` must still be what `git worktree add` wrote: a regular
    file whose `gitdir:` is `<clone_dir>/.git/worktrees/<name>`, and that
    admin dir must point back at it. Anything else — a directory, a symlink,
    a pointer elsewhere — is refused."""
    dot = Path(workdir) / ".git"
    ok = False
    if dot.is_file() and not dot.is_symlink():
        m = re.fullmatch(r"gitdir: (.+)", dot.read_text(errors="replace").strip())
        admin = (dot.parent / m.group(1)).resolve() if m else None
        if admin and admin.parent == (Path(clone_dir) / ".git" / "worktrees").resolve():
            back = admin / "gitdir"
            ok = back.is_file() and (admin / back.read_text().strip()).resolve() == dot.resolve()
    if not ok:
        raise UnsafeWorktreeError(
            f"refusing to run git in {workdir}: its .git is not the worktree link to "
            f"{clone_dir} (replaced inside the sandbox?)"
        )


async def run_git(
    args: list[str], cwd: str, check: bool = True, timeout: float | None = None,
    owner: str | None = None, errors: str = "strict",
) -> tuple[int, str, str]:
    """`owner` is the GitHub owner of the repository the command talks to
    (network commands only); its App token goes into the env, never argv.
    `errors` is the output's decode error handler ("replace" for content
    that may not be UTF-8, e.g. a `--text` diff)."""
    clone = worktree_clone(cwd)
    if clone:
        assert_worktree(cwd, clone)
    # GIT_TERMINAL_PROMPT=0 + batch ssh stop a hung credential/host prompt from
    # blocking a worker forever; the timeout kills anything else.
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_SSH_COMMAND": os.environ.get("GIT_SSH_COMMAND", "ssh -oBatchMode=yes"),
        **(_WORKTREE_ENV if clone else {}),
        **await github_auth.env(owner),
    }
    proc = await asyncio.create_subprocess_exec(
        "git",
        *_NO_HOOKS,
        *args,
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
        env=env,
    )
    try:
        out_b, err_b = await asyncio.wait_for(
            proc.communicate(), timeout=timeout or DEFAULT_GIT_TIMEOUT
        )
    except TimeoutError:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()
        raise GitTimeout(f"git {' '.join(args)} (cwd={cwd}) timed out")
    out, err = out_b.decode(errors=errors).strip(), err_b.decode(errors=errors).strip()
    rc = proc.returncode or 0
    if check and rc != 0:
        raise GitError(f"git {' '.join(args)} (cwd={cwd}) failed [{rc}]: {err or out}")
    return rc, out, err


async def remote_owner(cwd: str, remote: str) -> str | None:
    """GitHub owner of `remote` in the clone at `cwd` (None without an App,
    for a non-GitHub remote, or an unknown remote)."""
    if not github_auth.enabled():
        return None
    _, url, _ = await run_git(["remote", "get-url", remote], cwd=cwd, check=False)
    return github_auth.owner_of(url)


def symlinked(workdir: str, rel: str) -> bool:
    """Whether `rel` under `workdir`, or a directory on the way, is a symlink
    — what the agent can plant in its worktree to point host-side code at a
    host path."""
    path = Path(workdir)
    for part in Path(rel).parts:
        path = path / part
        if path.is_symlink():
            return True
    return False


def slugify(text: str, max_len: int = 40) -> str:
    # The dotless i has no NFKD decomposition — without this it is dropped.
    text = text.replace("\u0131", "i")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return text[:max_len].strip("-") or "task"


def build_branch_name(prefix: str, identifier: str, title: str) -> str:
    # The Jira key keeps its original case (GitHub for Jira's dev panel only
    # recognizes an UPPERCASE key in the branch name) — only the title is
    # slugified; anything but letters, digits and '-' in the key (it comes
    # from the tracker) becomes '-', so no "..", space or refspec gets in.
    key = re.sub(r"[^A-Za-z0-9-]+", "-", identifier).strip("-") or "task"
    return f"{prefix}{key}-{slugify(title, 40)}".rstrip("-")


def is_protected(branch: str, protected: tuple[str, ...]) -> bool:
    # Compare on the leaf name too (handles origin/main style refs).
    leaf = branch.rsplit("/", 1)[-1]
    return branch in protected or leaf in protected


def assert_not_protected(branch: str, protected: tuple[str, ...], action: str) -> None:
    if is_protected(branch, protected):
        raise ProtectedBranchError(
            f"Refusing to {action} protected branch '{branch}'. "
            f"Protected: {', '.join(protected)}."
        )


async def fetch(cwd: str, remote: str, base_branch: str) -> None:
    await run_git(["fetch", "--prune", remote, base_branch], cwd=cwd,
                  owner=await remote_owner(cwd, remote))


async def current_branch(cwd: str) -> str:
    _, out, _ = await run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd)
    return out


async def commit_all(
    cwd: str,
    message: str,
    author_name: str,
    author_email: str,
    protected: tuple[str, ...] = (),
) -> bool:
    """Stage everything and commit. Returns False if there was nothing to commit.
    Refuses to commit while HEAD is on a protected branch."""
    if protected:
        cur = await current_branch(cwd)
        assert_not_protected(cur, protected, "commit onto")
    await run_git(["add", "-A"], cwd=cwd)
    _rc, out, _ = await run_git(["status", "--porcelain"], cwd=cwd, check=False)
    if not out.strip():
        log.info("nothing to commit in %s", cwd)
        return False
    env_args = [
        "-c", f"user.name={author_name}",
        "-c", f"user.email={author_email}",
    ]
    await run_git([*env_args, "commit", "-m", message], cwd=cwd)
    return True


async def push(
    cwd: str,
    remote: str,
    branch: str,
    protected: tuple[str, ...],
    prefix: str,
    set_upstream: bool = True,
) -> None:
    """Push `branch` to `remote`. Refuses protected branches and any branch
    outside the bot's own `prefix` (e.g. `arch-bot/`); never force-pushes."""
    if not prefix or not branch.startswith(prefix) or ".." in branch:
        raise ProtectedBranchError(f"Refusing to push '{branch}': only {prefix or '?'}… branches are pushed.")
    assert_not_protected(branch, protected, "push to")
    cur = await current_branch(cwd)
    assert_not_protected(cur, protected, "push from checked-out")
    args = ["push"]
    if set_upstream:
        args.append("-u")
    # Explicit same-name refspec; no --force, ever.
    args += [remote, f"{branch}:{branch}"]
    await run_git(args, cwd=cwd, owner=await remote_owner(cwd, remote))
    log.info("pushed %s -> %s/%s", branch, remote, branch)


# Every diff the policy reads (sizes, paths, added lines): a rename is its old
# and its new path, and no attribute (`-diff`, a textconv or an external
# diff driver) hides a change.
_POLICY_DIFF = ("--no-renames", "--no-ext-diff", "--no-textconv")
# Files counted as binary even when git could read them as text.
_BINARY_EXT = frozenset((".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".gz",
                         ".tgz", ".jar", ".woff", ".woff2", ".ttf", ".otf", ".mp4", ".mov", ".mp3"))


async def changed_files(cwd: str, base_ref: str) -> list[str]:
    _rc, out, _ = await run_git(["diff", *_POLICY_DIFF, "--name-only", base_ref, "HEAD"],
                               cwd=cwd, check=False)
    return [ln for ln in out.splitlines() if ln.strip()]


async def worktree_changes(cwd: str, base_ref: str) -> list[str]:
    """The paths the worktree changes against `base_ref`: tracked files that
    differ (committed or not, deleted ones too) and new untracked ones —
    without staging anything."""
    _, tracked, _ = await run_git(["diff", "--name-only", base_ref], cwd=cwd, check=False)
    _, new, _ = await run_git(["ls-files", "--others", "--exclude-standard"], cwd=cwd, check=False)
    return sorted({ln for ln in (tracked + "\n" + new).splitlines() if ln.strip()})


async def added_lines(cwd: str, base_ref: str, paths: list[str]) -> dict[str, str]:
    """The lines the staged change adds to each of `paths` (vs `base_ref`),
    joined per path; {} for none."""
    if not paths:
        return {}
    _, out, _ = await run_git(["diff", "--cached", *_POLICY_DIFF, "-U0", base_ref,
                               "--", *paths], cwd=cwd, check=False)
    added: dict[str, list[str]] = {}
    current = None
    for line in out.splitlines():
        if line.startswith("Binary files ") and line.endswith(" differ"):
            # An attribute (or a NUL) hid the text: read it from the objects.
            path = line.rsplit(" and b/", 1)[-1][: -len(" differ")]
            if (blobs := await _blobs(cwd, base_ref, path)) is not None:
                added[path] = [ln[1:] for ln in difflib.unified_diff(*blobs, lineterm="", n=0)
                               if ln.startswith("+") and not ln.startswith("+++")]
        elif line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else None
        elif current and line.startswith("+"):
            added.setdefault(current, []).append(line[1:])
    return {p: "\n".join(lines) for p, lines in added.items() if lines}


async def diff_numstat(cwd: str, base_ref: str) -> dict[str, int]:
    """Changed lines (added + deleted) per path, worktree vs `base_ref`,
    including files the agent created (everything is staged first, exactly as
    finalize stages). A rename counts as its old and its new path; a file git
    calls binary is counted as text unless its extension is a binary one
    (images, archives, fonts, media: 0 lines)."""
    await run_git(["add", "-A"], cwd=cwd, check=False)
    stats = await _numstat(cwd, base_ref)
    for path, n in stats.items():
        if n is None and Path(path).suffix.lower() not in _BINARY_EXT \
                and (blobs := await _blobs(cwd, base_ref, path)) is not None:
            stats[path] = sum(1 for ln in difflib.unified_diff(*blobs, lineterm="", n=0)
                              if ln[:1] in "+-" and ln[:3] not in ("+++", "---"))
    return {p: n or 0 for p, n in stats.items()}


async def _blobs(cwd: str, base_ref: str, path: str) -> tuple[list[str], list[str]] | None:
    """A path's lines at `base_ref` and staged — read from the objects, so no
    attribute in the change can hide them ([] where the file does not
    exist); None when either is not text (a real binary)."""
    out = []
    for spec in (f"{base_ref}:{path}", f":{path}"):
        try:
            rc, text, _ = await run_git(["show", spec], cwd=cwd, check=False)
        except UnicodeDecodeError:
            return None
        if "\x00" in text:
            return None
        out.append(text.splitlines() if rc == 0 else [])
    return out[0], out[1]


async def _numstat(cwd: str, base_ref: str, *extra: str) -> dict[str, int | None]:
    """`git diff --cached --numstat` per path; None for a binary entry."""
    _, out, _ = await run_git(["diff", "--cached", *_POLICY_DIFF, "--numstat", base_ref, *extra],
                              cwd=cwd, check=False)
    stats: dict[str, int | None] = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        added, deleted, path = parts
        stats[path] = int(added) + int(deleted) if added.isdigit() and deleted.isdigit() else None
    return stats


async def ensure_local_exclude(cwd: str, pattern: str) -> None:
    """Add `pattern` to the repository's LOCAL ignore file
    ($GIT_COMMON_DIR/info/exclude). Unlike .gitignore this is never part of the
    repo content, and it is shared by all worktrees of the clone."""
    _, out, _ = await run_git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=cwd)
    exclude = Path(out) / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude.read_text() if exclude.exists() else ""
    if pattern not in existing.splitlines():
        exclude.write_text(existing.rstrip("\n") + ("\n" if existing else "") + pattern + "\n")


async def is_tracked(cwd: str, path: str) -> bool:
    _, out, _ = await run_git(["ls-files", "--", path], cwd=cwd, check=False)
    return bool(out.strip())


# ---------------- worktree helpers (job_worktrees.py) ----------------

async def _worktree_add(clone_dir: str, workdir: str, target: list[str], ref: str) -> None:
    """`git worktree add` in the clone; the new worktree is tracked from now on."""
    await run_git(["worktree", "add", *target, workdir, ref], cwd=clone_dir)
    track_worktree(workdir, clone_dir)


async def add_worktree_from_base(
    clone_dir: str,
    workdir: str,
    remote: str,
    base_branch: str,
    branch: str,
    protected: tuple[str, ...],
) -> str:
    """Create an isolated worktree at `workdir` on a fresh `branch` cut from the
    latest `remote/base_branch`. Returns the base sha. Refuses protected target."""
    assert_not_protected(branch, protected, "create worktree on")
    await fetch(clone_dir, remote, base_branch)
    _, base_sha, _ = await run_git(["rev-parse", f"{remote}/{base_branch}"], cwd=clone_dir)
    await _worktree_add(clone_dir, workdir, ["-B", branch], f"{remote}/{base_branch}")
    log.info("worktree %s on %s from %s/%s @ %s", workdir, branch, remote, base_branch, base_sha[:8])
    return base_sha


async def add_worktree_from_branch(
    clone_dir: str,
    workdir: str,
    remote: str,
    branch: str,
    protected: tuple[str, ...],
    detached: bool = False,
) -> None:
    """Create a worktree at `workdir` on an EXISTING, already-pushed `branch`,
    checked out at the remote tip (`remote/branch`) so new commits build on the
    branch's prior work (used to revise an open PR). Refuses protected target.
    `detached`: the tip as a DETACHED checkout (read-only use) — no local
    branch is created or reset."""
    assert_not_protected(branch, protected, "create worktree on")
    await fetch(clone_dir, remote, branch)
    target = ["--detach"] if detached else ["-B", branch]
    await _worktree_add(clone_dir, workdir, target, f"{remote}/{branch}")
    log.info("worktree %s on existing branch %s/%s", workdir, remote, branch)


async def add_pr_worktree(
    clone_dir: str, workdir: str, remote: str, pr_number: int, base_branch: str,
) -> None:
    """Read-only review checkout: the PR's head (`refs/pull/N/head`, works
    for fork PRs too) as a DETACHED worktree, plus the latest base for the
    merge-base diff. No local branch is created, so nothing here can ever be
    committed or pushed."""
    await run_git(
        ["fetch", remote, f"+refs/pull/{pr_number}/head:refs/remotes/{remote}/pr/{pr_number}"],
        cwd=clone_dir, owner=await remote_owner(clone_dir, remote),
    )
    await fetch(clone_dir, remote, base_branch)
    await _worktree_add(clone_dir, workdir, ["--detach"], f"{remote}/pr/{pr_number}")
    log.info("review worktree %s on %s/pr/%d", workdir, remote, pr_number)


async def remote_pr_head(clone_dir: str, remote: str, pr_number: int) -> str | None:
    """The commit `refs/pull/N/head` names on `remote` now (None when it
    cannot be read)."""
    rc, out, _ = await run_git(["ls-remote", remote, f"refs/pull/{pr_number}/head"], cwd=clone_dir,
                               check=False, owner=await remote_owner(clone_dir, remote))
    parts = out.split()
    return parts[0] if rc == 0 and parts else None


async def add_base_snapshot(
    clone_dir: str, workdir: str, remote: str, base_branch: str, ref: str | None = None,
) -> None:
    """Read-only checkout of the latest base — or of `ref`, a commit already
    in the clone — as a DETACHED worktree (analysis reads the code, the
    baseline verify runs in it; nothing is ever committed from it)."""
    if ref is None:
        await fetch(clone_dir, remote, base_branch)
    await _worktree_add(clone_dir, workdir, ["--detach"], ref or f"{remote}/{base_branch}")


async def remove_worktree(clone_dir: str, workdir: str) -> None:
    await run_git(["worktree", "remove", "--force", workdir], cwd=clone_dir, check=False)
    if Path(workdir).exists():
        # `worktree remove` refuses a worktree whose .git is no longer valid
        # (a forged one): delete it first, so prune drops the clone's admin
        # entry — otherwise the branch stays "already used by worktree".
        await asyncio.to_thread(shutil.rmtree, workdir, ignore_errors=True)
    await run_git(["worktree", "prune"], cwd=clone_dir, check=False)
    _worktrees.pop(str(Path(workdir).resolve()), None)


async def is_git_repo(path: str) -> bool:
    if not os.path.isdir(path):
        return False
    rc, _, _ = await run_git(["rev-parse", "--git-dir"], cwd=path, check=False)
    return rc == 0
