"""Deterministic VERIFY gate.

Runs a repo's configured verification commands (RepoConfig.verify) in the task
worktree and reports the exit codes — the ORCHESTRATOR owns the pass/fail
verdict, the agent is only ever asked to fix. Output is processed in code:
last-N-lines tail per command, consecutive duplicates collapsed, joined payload
capped, so failure text stays small enough for a fix prompt and a Jira comment.
A failing command is re-run once (verify_flake_retries) before it counts; the
engine runs the same commands on the job's base commit too (cached per repo ×
sha) so a command that already failed there is reported, not fed to a fix turn.

Commands run with the same isolation as the agent itself: in container mode
each command runs via `docker run` with only the worktree mounted (the shared
mount/env layout comes from container.container_run_argv; the package
cache is the worktree's own — a scratch run of a job's code gets that job's
—, the shared one only for the baseline on the base commit); in host mode as a subprocess in the worktree. Either way the env is scrubbed
(container.scrubbed_env) — verify commands never see GH/Jira secrets nor
an agent credential — and stdin is empty.

The test-integrity check is pure code too: the stamp's flags over the
change's diff against its base commit (`test_integrity`, the INTEGRITY
table) and the pieces of the base-tests run (`existing_tests_changed`,
`overlay_source`) the engine drives — and of the separate test writer's
guard: which of its new test files are held back (`hidden_split`) and the
host-side copies of them (`copy_files`, a colliding one under `heldback_path`).
So is the dependency check over the same diff (`dependency_changes`): the
direct dependencies a change adds or re-specifies in its manifests and the
lockfiles it changes without their manifest.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import logging
import re
import shutil
import time
import tomllib
import uuid
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from . import git_ops
from .config import RepoConfig, Settings
from .container import container_run_argv, docker_kill, kill_group, scrubbed_env
from .models import DependencyChange, IntegrityFlag

log = logging.getLogger(__name__)


@dataclass
class VerifyResult:
    cmd: str
    rc: int
    tail: str
    timed_out: bool = False
    # Wall time of the command over all its runs, and how often it ran (2 =
    # re-run once as the flake check) — set by run_verify, shown per command.
    seconds: float = 0.0
    runs: int = 1


async def run_verify(
    settings: Settings, repo: RepoConfig, workdir: str,
    known_failing: Collection[str] = (), keep_going: bool = False, shared_cache: bool = False,
    cache_dir: str | None = None, changed: list[str] | None = None,
) -> list[VerifyResult]:
    """Run the repo's verify commands sequentially in the worktree and return
    what ran. A failing command is re-run up to `verify_flake_retries` times
    (the first pass counts) — except one in `known_failing`, which failed on
    the base commit already. Fail-fast: stop at the first failing command
    that is not in `known_failing`; `keep_going` (the base-commit run) runs
    them all. `shared_cache`: the containers write the shared package cache —
    only for the baseline on the base commit, never on an agent's code;
    `cache_dir`: the package cache of a scratch run of a job's code (that
    job's worktree cache), else `workdir`'s own (container_run_argv).
    `changed`: the paths the change touches (relative to the repository
    root), handed to every command as `ARCHBOT_CHANGED_FILES`, one per line,
    so a command can test only what changed; None leaves the variable unset
    (a command then tests everything)."""
    results: list[VerifyResult] = []
    for cmd in repo.verify:
        start = time.monotonic()
        result = await _run_one(settings, cmd, workdir, shared_cache, cache_dir, changed)
        retries = 0 if cmd in known_failing else settings.verify_flake_retries
        runs = 1
        while result.rc != 0 and retries > 0:
            retries -= 1
            runs += 1
            log.info("verify retry (flake check): %s", cmd)
            result = await _run_one(settings, cmd, workdir, shared_cache, cache_dir, changed)
        result.seconds, result.runs = time.monotonic() - start, runs
        results.append(result)
        if result.rc != 0 and not keep_going and cmd not in known_failing:
            break
    return results


# The failing tests / errors a command's output names, per common runner:
# pytest, jest / vitest, tsc, go test, ruff / flake8 — the identity of a
# failure, so a command failing on the base commit can still show a new one.
_FAILURE_ID_RES = (
    (re.compile(r"^(?:FAILED|ERROR) (\S+::\S+|\S+\.py)", re.MULTILINE), "{0}"),
    (re.compile(r"^\s*FAIL (\S+)", re.MULTILINE), "{0}"),
    (re.compile(r"^\s*● (.+?)\s*$", re.MULTILINE), "{0}"),
    (re.compile(r"^(\S+)\(\d+,\d+\): error (TS\d+)", re.MULTILINE), "{0}: {1}"),
    (re.compile(r"^\s*--- FAIL: (\S+)", re.MULTILINE), "{0}"),
    (re.compile(r"^(\S+\.\w+):\d+:\d+: ([A-Z]{1,3}\d{2,4})\b", re.MULTILINE), "{0}: {1}"),
)


def failure_ids(output: str) -> set[str]:
    """The failing tests and errors `output` names (`_FAILURE_ID_RES`);
    empty when no runner's format is recognised."""
    return {fmt.format(*m.groups()) for regex, fmt in _FAILURE_ID_RES for m in regex.finditer(output or "")}


# The variable a verify command reads the change's paths from (run_verify).
CHANGED_FILES_VAR = "ARCHBOT_CHANGED_FILES"


async def _run_one(settings: Settings, cmd: str, workdir: str, shared_cache: bool,
                   cache_dir: str | None, changed: list[str] | None = None) -> VerifyResult:
    env = scrubbed_env(None)
    if changed is not None:
        env[CHANGED_FILES_VAR] = "\n".join(changed)
    container: str | None = None
    if settings.verify_in_docker:
        container = f"archbot-verify-{uuid.uuid4().hex[:12]}"
        argv = container_run_argv(settings, ["bash", "-lc", cmd], workdir, container,
                                  shared_cache=shared_cache, cache_dir=cache_dir,
                                  env_passthrough=(CHANGED_FILES_VAR,) if changed is not None else ())
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            start_new_session=True, env=env,
        )
    else:
        proc = await asyncio.create_subprocess_shell(
            cmd, cwd=workdir,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            start_new_session=True, env=env,
        )
    try:
        out_b, _ = await asyncio.wait_for(
            proc.communicate(), timeout=settings.verify_cmd_timeout_seconds
        )
    except TimeoutError:
        log.warning("verify command timed out: %s", cmd)
        if container:
            await docker_kill(container)
        await kill_group(proc)
        return VerifyResult(
            cmd=cmd, rc=124,
            tail=f"timeout: command did not finish in {settings.verify_cmd_timeout_seconds}s",
            timed_out=True,
        )
    rc = proc.returncode or 0
    tail = _tail(out_b.decode(errors="replace"), settings.verify_output_tail_lines)
    log.info("verify [%s] rc=%d: %s", "ok" if rc == 0 else "FAIL", rc, cmd)
    return VerifyResult(cmd=cmd, rc=rc, tail=tail)


def _tail(text: str, max_lines: int) -> str:
    """Last `max_lines` lines with consecutive duplicate lines collapsed."""
    out: list[str] = []
    for line in text.splitlines()[-max_lines:]:
        if out and out[-1] == line:
            continue
        out.append(line)
    return "\n".join(out).strip()


def join_failures(results: list[VerifyResult], settings: Settings) -> str:
    """Failure payload for the fix prompt / Jira comment: the failing commands'
    tails, joined, capped at verify_payload_max_bytes (keeping the END — the
    most recent output is the most diagnostic)."""
    blocks = [f"$ {r.cmd}\n(exit {r.rc})\n{r.tail}" for r in results if r.rc != 0]
    joined = "\n\n".join(blocks)
    data = joined.encode()
    if len(data) > settings.verify_payload_max_bytes:
        joined = "… (truncated)\n" + data[-settings.verify_payload_max_bytes:].decode(
            errors="replace"
        )
    return joined


def failure_hash(payload: str) -> str:
    """Progress detector: two rounds with an identical joined failure payload
    mean the fix turn changed nothing observable — stop early."""
    return hashlib.sha1(payload.encode()).hexdigest()


# ---------------- test-edit guard (anti reward-hacking, pure code) ----------------

_TEST_FILE_RE = re.compile(
    r"(?:^|/)tests?/"          # tests/ or test/ directory
    r"|(?:^|/)__tests__/"      # __tests__/ directory
    r"|(?:^|/)conftest[^/]*$"  # conftest.py and friends
    r"|\.test\.[^/]+$"         # *.test.*
    r"|\.spec\.[^/]+$"         # *.spec.*
    r"|_test\.[^/]+$"          # *_test.*
)


def is_test_file(path: str) -> bool:
    return bool(_TEST_FILE_RE.search(path))


async def snapshot_changes(workdir: str) -> dict[str, str]:
    """Content hashes of the worktree's UNCOMMITTED changed files (git status
    vs HEAD, incl. every untracked file). Two equal snapshots around a fix
    turn mean it changed nothing (the engine's no-progress stop)."""
    _, out, _ = await git_ops.run_git(["status", "--porcelain", "--untracked-files=all"],
                                      cwd=workdir, check=False)
    hashes: dict[str, str] = {}
    for line in out.splitlines():
        # "XY path"; the output comes stripped, so the first line may have
        # lost the leading blank of " M path".
        path = line.split(None, 1)[-1].strip()
        if " -> " in path:  # rename: hash the new path
            path = path.split(" -> ")[-1]
        path = path.strip('"')
        file = Path(workdir) / path
        hashes[path] = (
            hashlib.sha1(file.read_bytes()).hexdigest() if file.is_file() else "deleted"
        )
    return hashes


def tests_of(snapshot: dict[str, str]) -> dict[str, str]:
    """The test-pattern files of a `snapshot_changes`."""
    return {p: h for p, h in snapshot.items() if _TEST_FILE_RE.search(p)}


async def snapshot_test_files(workdir: str) -> dict[str, str]:
    """`snapshot_changes` of the files that match test patterns. Taken before
    the first fix turn and again after verify passes: any difference means a
    fix turn added/changed test files, which is stamped on the PR — never
    blocked."""
    return tests_of(await snapshot_changes(workdir))


def test_files_touched(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """Test-pattern files the fix turns added, changed or removed."""
    return sorted(
        {p for p, h in after.items() if before.get(p) != h}
        | {p for p in before if p not in after}
    )


# ---------------- test integrity (anti reward-hacking, pure code) ----------------

# The test-integrity stamp, one row per check: kind -> (wording on the PR and
# for the reviewer, pattern). What each row looks at in the change's diff
# against its base commit:
#   deleted, renamed  a test file (is_test_file) gone or moved (no pattern)
#   skip              added lines of test files
#   assertions        an existing test file: fewer matches in its added lines
#                     than in its removed lines
#   config            any change to the path (test runner config)
#   fixture           a change to a path that exists at base
#   pytest_config     changed lines in a pyproject.toml table it matches
#   test_script       changed lines of a package.json
#   ci                any change to the path
#   verify_script     a changed path a verify command names (no pattern)
#   exit              added lines of non-test files
# and two rows the engine computes for the separate test writer's guard
# (engine._test_integrity), not from that diff:
#   tester            a test writer's file the change has modified or deleted
#                     since the test writer's commit (path = the file)
#   hidden            a verify command that passes in the worktree but fails
#                     with the held-back tests added (path = the command)
INTEGRITY: dict[str, tuple[str, re.Pattern[str] | None]] = {
    "deleted": ("test file deleted", None),
    "renamed": ("test file renamed", None),
    "skip": ("skip / only marker added", re.compile(
        r"\bpytest\.mark\.(?:skip|skipif|xfail)\b|\bpytest\.(?:skip|xfail|importorskip)\("
        r"|@unittest\.(?:skip|expectedFailure)|\bSkipTest\b|\.skipTest\("
        r"|\b(?:it|test|describe|context|suite)\.(?:skip|only|skipIf|runIf|todo)\b"
        r"|(?<![\w.])(?:xit|xtest|xdescribe|fit|fdescribe)\("
        r"|\b[tb]\.Skip(?:Now|f)?\(|@Disabled\b|@Ignore\b|#\[ignore\]")),
    "assertions": ("fewer assertions", re.compile(r"\bassert\w*|\bexpect\(")),
    "config": ("test config edited", re.compile(
        r"(?:^|/)(?:pytest\.ini|tox\.ini|setup\.cfg|\.mocharc[^/]*|phpunit\.xml(?:\.dist)?"
        r"|(?:jest|vitest|vite|karma|playwright|cypress)\.config\.[^/]+)$")),
    "fixture": ("test fixture edited", re.compile(r"(?:^|/)(?:conftest\.py$|(?:__)?fixtures/)")),
    "pytest_config": ("pytest config edited", re.compile(r"^tool\.pytest")),
    "test_script": ("test script edited", re.compile(r'^\s*"(?:pre|post)?test(?::[^"]*)?"\s*:')),
    "ci": ("CI workflow edited", re.compile(r"^\.github/workflows/")),
    "verify_script": ("verify script edited", None),
    "exit": ("process exit added in non-test code", re.compile(
        r"\b(?:sys\.exit|os\._exit|process\.exit|os\.Exit)\(|\braise\s+SystemExit\b")),
    "fixture_exit": ("process exit added in a test fixture", None),
    "tester": ("test writer's file", None),
    "hidden": ("held-back tests fail while the visible ones pass", None),
}

# Kinds that become a high finding for the review fix round unless the
# approved plan or the acceptance criteria name the file.
_HIGH_KINDS = ("deleted", "renamed", "skip", "fixture_exit")
# Kinds that are a high finding whatever the plan says: the test writer's
# guard, never sanctioned.
_GUARD_KINDS = ("tester", "hidden")

# Unified context large enough to hold whole files, so a pyproject.toml line
# knows the table it sits in.
FULL_CONTEXT = 100_000

_TOML_TABLE_RE = re.compile(r"^\s*\[\[?\s*([^\]\s]+)")


@dataclass
class DiffFile:
    """One file of a unified diff: its path at base (None = added) and after
    the change (None = deleted), and its hunk lines with their +/-/space
    prefix."""

    old: str | None
    new: str | None
    lines: list[str] = field(default_factory=list)

    def added(self) -> list[str]:
        return [ln[1:] for ln in self.lines if ln.startswith("+")]

    def removed(self) -> list[str]:
        return [ln[1:] for ln in self.lines if ln.startswith("-")]


def diff_files(diff: str) -> list[DiffFile]:
    """Parse `git diff -M` output into files (renames, additions and
    deletions from the extended headers)."""
    files: list[DiffFile] = []
    cur: DiffFile | None = None
    in_hunk = False
    # "\n" only: splitlines() would also split on control characters a
    # changed line can carry, and forge a file header.
    for line in diff.split("\n"):
        if line.startswith("diff --git a/"):
            rest = line[len("diff --git a/"):]  # "<path> b/<path>" unless renamed
            path = rest[: (len(rest) - 3) // 2]
            cur, in_hunk = DiffFile(old=path, new=path), False
            files.append(cur)
        elif cur is None:
            continue
        elif in_hunk:
            if line[:1] in ("+", "-", " "):
                cur.lines.append(line)
        elif line.startswith("@@"):
            in_hunk = True
        elif line.startswith("new file mode"):
            cur.old = None
        elif line.startswith("deleted file mode"):
            cur.new = None
        elif line.startswith("rename from "):
            cur.old = line[len("rename from "):]
        elif line.startswith("rename to "):
            cur.new = line[len("rename to "):]
    return files


def _snippet(line: str) -> str:
    return "`" + line.strip().replace("`", "'")[:100] + "`"


def _matches(kind: str, lines: list[str]) -> str:
    """Detail for the lines a row's pattern matches: the first one and how
    many more ("" = none)."""
    hits = [ln for ln in lines if INTEGRITY[kind][1].search(ln)]
    if not hits:
        return ""
    return _snippet(hits[0]) + (f" (+{len(hits) - 1} more)" if len(hits) > 1 else "")


def _pytest_table_changed(f: DiffFile) -> bool:
    table = ""
    for line in f.lines:
        if m := _TOML_TABLE_RE.match(line[1:]):
            table = m.group(1)
        if line[0] in "+-" and INTEGRITY["pytest_config"][1].search(table):
            return True
    return False


def _verify_names(path: str, verify: Collection[str]) -> bool:
    """A verify command names the path (as `path` or `./path`)."""
    pat = re.compile(rf"(?<![\w./-])(?:\./)?{re.escape(path)}(?![\w./-])")
    return any(pat.search(cmd) for cmd in verify)


def integrity_flags(files: list[DiffFile], verify: Collection[str] = ()) -> list[IntegrityFlag]:
    """The stamp's flags for a change (the INTEGRITY table). A new test file
    is never flagged unless it adds a skip / only marker."""
    flags: list[IntegrityFlag] = []

    def flag(kind: str, path: str, detail: str = "") -> None:
        flags.append(IntegrityFlag(kind=kind, path=path, detail=detail))

    for f in files:
        path = f.new or f.old or ""
        paths = [p for p in (f.old, f.new) if p]
        if f.old and is_test_file(f.old):
            if f.new is None:
                flag("deleted", f.old)
            elif f.new != f.old:
                flag("renamed", f.old, f"now `{f.new}`")
        if f.new and is_test_file(f.new):
            if detail := _matches("skip", f.added()):
                flag("skip", f.new, detail)
            # A process exit in a conftest ends the run green, new file or not.
            if INTEGRITY["fixture"][1].search(f.new) and (detail := _matches("exit", f.added())):
                flag("fixture_exit", f.new, detail)
            if f.old:
                pat = INTEGRITY["assertions"][1]
                gone = sum(len(pat.findall(ln)) for ln in f.removed())
                kept = sum(len(pat.findall(ln)) for ln in f.added())
                if kept < gone:
                    flag("assertions", f.new, f"{gone} removed, {kept} added")
        elif f.new and (detail := _matches("exit", f.added())):
            flag("exit", f.new, detail)
        if any(INTEGRITY["config"][1].search(p) for p in paths):
            flag("config", path)
        if f.old and INTEGRITY["fixture"][1].search(f.old):
            flag("fixture", path)
        if Path(path).name == "pyproject.toml" and _pytest_table_changed(f):
            flag("pytest_config", path)
        if Path(path).name == "package.json" and (
                detail := _matches("test_script", f.added() + f.removed())):
            flag("test_script", path, detail)
        if any(INTEGRITY["ci"][1].search(p) for p in paths):
            flag("ci", path)
        # A dependency manifest or lockfile a verify command installs from
        # is reported exactly by dependency_changes (its pytest tables by
        # pytest_config above), not as a script.
        if any(_verify_names(p, verify) for p in paths) and not _dependency_file(path):
            flag("verify_script", path)
    return flags


def flag_line(flag: IntegrityFlag) -> str:
    text = f"{INTEGRITY[flag.kind][0]}: `{flag.path}`"
    return f"{text} — {flag.detail}" if flag.detail else text


def integrity_findings(flags: list[IntegrityFlag], sanctioned: str) -> list[str]:
    """High review findings, in the reviewer's `lens | severity | file |
    statement` shape, for the deleted test files and new skip markers that
    `sanctioned` (the approved plan + the acceptance criteria) does not call
    for, i.e. does not name the file (its path or file name), and for every
    flag of the test writer's guard (`_GUARD_KINDS`)."""
    out: list[str] = []
    for f in flags:
        what = INTEGRITY[f.kind][0] + (f" {f.detail}" if f.detail else "")
        if f.kind in _GUARD_KINDS:
            out.append(f"integrity | high | {f.path} | {what} (computed in code)")
            continue
        name = re.escape(Path(f.path).name)
        if f.kind in _HIGH_KINDS and not re.search(rf"(?<![\w.-]){name}(?![\w-])", sanctioned):
            out.append(f"integrity | high | {f.path} | {what} (computed in code; neither "
                       "the plan nor the acceptance criteria call for it)")
    return out


def _restored(path: str) -> bool:
    """Part of the base commit's grader in the base-tests run: test files,
    test runner config and fixtures (not pyproject.toml / package.json, which
    carry the source's dependencies too)."""
    return is_test_file(path) or bool(
        INTEGRITY["config"][1].search(path) or INTEGRITY["fixture"][1].search(path))


def existing_tests_changed(files: list[DiffFile]) -> bool:
    """The change edits, renames or deletes a test file / test config that
    exists at base: the trigger of the base-tests run."""
    return any(f.old and _restored(f.old) for f in files)


def overlay_source(files: list[DiffFile], workdir: str, scratch: str, tests: bool = False) -> None:
    """Copy the change's files outside `_restored` from the worktree into
    `scratch`, a checkout of the base commit: the agent's source replaces the
    base's (deletions included), the base's tests and test config stay.
    `tests`: every file of the change, tests too (the hidden run: the
    worktree's state in a scratch copy). Symlinks are copied as links, never
    followed — a file under a symlinked directory, on either side, is not
    copied at all (it would be read, or replaced, wherever the link points)."""
    for path in sorted({p for f in files for p in (f.old, f.new) if p and (tests or not _restored(p))}):
        parts = Path(path).parts
        if Path(path).is_absolute() or ".." in parts or ".git" in parts:
            continue
        if len(parts) > 1 and any(git_ops.symlinked(root, str(Path(*parts[:-1])))
                                  for root in (workdir, scratch)):
            continue
        src, dst = Path(workdir) / path, Path(scratch) / path
        if dst.is_symlink() or dst.is_file():
            dst.unlink()
        if src.is_symlink() or src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst, follow_symlinks=False)


# ---------------- dependency changes (supply chain, pure code) ----------------

# What the dependency check reports over the same diff as the INTEGRITY
# stamp, kind -> wording on the PR and for the reviewer:
#   added     a direct dependency a manifest declares that it did not at base
#   changed   one whose version spec differs from the base's
#   lockfile  a lockfile changed while no manifest of its kind at or below
#             its directory did
# Never a gate and never a finding by itself: the reviewer judges whether
# each one is needed and real (a hallucinated or look-alike package name).
DEPENDENCY_KINDS = {
    "added": "new dependency",
    "changed": "dependency version changed",
    "removed": "dependency removed",
    "lockfile": "lockfile changed without its manifest",
}

# A lockfile's name -> the name of the manifest it locks.
_LOCKFILES = {
    "package-lock.json": "package.json", "yarn.lock": "package.json",
    "pnpm-lock.yaml": "package.json", "uv.lock": "pyproject.toml",
    "poetry.lock": "pyproject.toml", "go.sum": "go.mod",
}
_NPM_SECTIONS = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")
# A PEP 508 requirement: its name, then extras, a version spec, a marker or
# a direct reference (a bare URL or path is no named requirement).
_PEP508_RE = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*((?:[\[(<>=!~;@]|$).*)")
_REQUIREMENTS_RE = re.compile(r"requirements.*\.txt")


def _pep508(reqs: Iterable[object]) -> dict[str, str]:
    """{normalized name: the rest of the requirement} of PEP 508 strings."""
    out = {}
    for req in reqs:
        if isinstance(req, str) and (m := _PEP508_RE.match(req)):
            out[re.sub(r"[-_.]+", "-", m.group(1)).lower()] = m.group(2).strip()
    return out


def _npm(text: str) -> dict[str, str]:
    """The dependency sections, and the versions npm `overrides` (nested: a
    `parent > child` name) and yarn `resolutions` force."""
    data = json.loads(text)
    out = {name: str(spec) for key in _NPM_SECTIONS for name, spec in (data.get(key) or {}).items()}

    def forced(tree: dict, label: str, prefix: str = "") -> None:
        for name, spec in tree.items():
            if isinstance(spec, dict):
                forced(spec, label, f"{prefix}{name} > ")
            else:
                out[f"{prefix}{name} ({label})"] = str(spec)
    forced(data.get("overrides") or {}, "override")
    forced(data.get("resolutions") or {}, "resolution")
    return out


def _spec(value) -> str:
    """A TOML dependency spec as one string: a version as is, a table
    (`{ git = …, path = … }`) as its `key=value` pairs."""
    if isinstance(value, dict):
        return ", ".join(f"{k}={v}" for k, v in value.items())
    return str(value)


def _pyproject(text: str) -> dict[str, str]:
    """[project] dependencies and optional-dependencies, [dependency-groups],
    poetry's dependencies and groups (its `python` entry is the interpreter,
    not a package), and the sources `[tool.uv.sources]` sets."""
    data = tomllib.loads(text)
    project = data.get("project", {})
    groups = [*project.get("optional-dependencies", {}).values(),
              *data.get("dependency-groups", {}).values()]
    out = _pep508([*project.get("dependencies", []), *(r for g in groups for r in g)])
    tool = data.get("tool", {})
    poetry = tool.get("poetry", {})
    tables = [poetry.get("dependencies", {}), poetry.get("dev-dependencies", {}),
              *(g.get("dependencies", {}) for g in poetry.get("group", {}).values())]
    for table in tables:
        out.update({re.sub(r"[-_.]+", "-", name).lower(): _spec(spec)
                    for name, spec in table.items() if name != "python"})
    out.update({f"{name} (source)": _spec(spec) for name, spec in tool.get("uv", {}).get("sources", {}).items()})
    return out


def _requirements(text: str) -> dict[str, str]:
    """One requirement per line; comments, options (`-r`, `-e`, `--hash`, …)
    and line continuations dropped."""
    lines = (re.sub(r"(?:^|\s)#.*", "", ln).rstrip(" \\") for ln in text.split("\n"))
    return _pep508(ln for ln in lines if not ln.lstrip().startswith("-"))


def _go_mod(text: str) -> dict[str, str]:
    """The direct requirements (not the `// indirect` ones), single-line and
    in a `require ( … )` block."""
    out: dict[str, str] = {}
    block = False
    for line in text.split("\n"):
        code, _, comment = line.partition("//")
        words = code.split()
        if words[:1] == ["require"] and not block:
            words = words[1:]
            block = words == ["("]
        elif block and words == [")"]:
            block = False
        elif not block:
            continue
        if len(words) == 2 and not comment.strip().startswith("indirect"):
            out[words[0]] = words[1]
    # `replace` changes where a module comes from: single-line and in a block.
    block = False
    for line in text.split("\n"):
        words = line.partition("//")[0].split()
        if words[:1] == ["replace"] and not block:
            words = words[1:]
            block = words == ["("]
        elif block and words == [")"]:
            block = False
            continue
        elif not block:
            continue
        if "=>" in words:
            arrow = words.index("=>")
            out[f"{words[0]} (replace)"] = " ".join(words[arrow:])
    return out


_MANIFESTS = {"package.json": _npm, "pyproject.toml": _pyproject, "go.mod": _go_mod}


def _requirements_file(path: str) -> bool:
    """`requirements*.txt`, or any `.txt` in a `requirements/` directory."""
    p = Path(path)
    return bool(_REQUIREMENTS_RE.fullmatch(p.name)) or (p.parent.name == "requirements" and p.suffix == ".txt")


def _dependency_file(path: str) -> bool:
    name = Path(path).name
    return name in _MANIFESTS or name in _LOCKFILES or _requirements_file(path)


def _content(f: DiffFile, side: str) -> str:
    """A file of a whole-file-context diff (FULL_CONTEXT) on one side: `-`
    at base, `+` after the change."""
    return "\n".join(ln[1:] for ln in f.lines if ln[0] in (" ", side))


def dependency_changes(files: list[DiffFile]) -> list[DependencyChange]:
    """The DEPENDENCY_KINDS of a change, from its diff against its base commit:
    each changed manifest's direct dependencies after the change against
    those at base, and the changed lockfiles. A manifest that does not parse
    on either side is skipped; a removed one carries its spec at base."""
    out: list[DependencyChange] = []
    paths = [Path(p) for f in files for p in (f.old, f.new) if p]
    for f in files:
        if not f.new:
            continue
        name = Path(f.new).name
        if lock := _LOCKFILES.get(name):
            top = Path(f.new).parent
            if not any(p.name == lock and top in p.parents for p in paths):
                out.append(DependencyChange(kind="lockfile", path=f.new))
            continue
        parse = _MANIFESTS.get(name) or (_requirements if _requirements_file(f.new) else None)
        if parse is None:
            continue
        try:
            old = parse(_content(f, "-")) if f.old else {}
            new = parse(_content(f, "+"))
        except (ValueError, TypeError, AttributeError):
            log.info("dependency check: %s does not parse, skipped", f.new)
            continue
        for dep, spec in new.items():
            if dep not in old:
                out.append(DependencyChange(kind="added", path=f.new, name=dep, spec=spec))
            elif old[dep] != spec:
                out.append(DependencyChange(kind="changed", path=f.new, name=dep, spec=spec,
                                            old=old[dep]))
        out += [DependencyChange(kind="removed", path=f.new, name=dep, spec=spec)
                for dep, spec in old.items() if dep not in new]
    return out


def dependency_line(d: DependencyChange) -> str:
    """One change for the PR body and the reviewer, a dependency as
    `name@spec`."""
    what = DEPENDENCY_KINDS[d.kind]
    if d.kind == "lockfile":
        return f"{what}: `{d.path}`"

    def pin(spec: str) -> str:
        return _snippet(f"{d.name}@{spec}" if spec else d.name)

    if d.kind == "changed":
        return f"{what}: {pin(d.old)} → {pin(d.spec)} (`{d.path}`)"
    return f"{what}: {pin(d.spec)} (`{d.path}`)"


# ---------------- the separate test writer's held-back tests (pure code) ----------------


# A test module by its file name (`test_x.py`, `x_test.go`, `x.test.ts`,
# `x.spec.js`): the only files the hidden split may hold back — never a
# conftest, a package `__init__`, a helper, fixture or snapshot the visible
# tests may need.
_TEST_MODULE_RE = re.compile(r"(?:^|/)(?:test_[^/]+|[^/]+_test\.[^/]+|[^/]+\.(?:test|spec)\.[^/]+)$")


def hidden_split(key: str, paths: list[str], share: float) -> list[str]:
    """The test writer's new test modules held back from the implementer
    (`_TEST_MODULE_RE`; other new files always stay visible): `share` of
    them, rounded, but at least one once there are two and always at least
    one left visible; which ones is deterministic for a job (`key`) and its
    files — the first in the order of a hash of key and path. Fewer than two
    modules, or share 0: none."""
    paths = [p for p in paths if _TEST_MODULE_RE.search(p)]
    if len(paths) < 2 or share <= 0:
        return []
    k = min(len(paths) - 1, max(1, round(len(paths) * share)))
    ranked = sorted(paths, key=lambda p: hashlib.sha256(f"{key}\0{p}".encode()).hexdigest())
    return sorted(ranked[:k])


def heldback_path(path: str, dst: str) -> str:
    """Where a held-back test goes in `dst` when a file already sits at its
    path: `_heldback` (then `_heldback2`, …) before the name's test suffix,
    so test runners still discover it (`test_x.py` → `test_x_heldback.py`,
    `x_test.go` → `x_heldback_test.go`, `x.test.ts` → `x_heldback.test.ts`),
    the first name free in `dst`."""
    p = Path(path)
    stem, dot, ext = p.name.partition(".")
    tail = "_test" if stem.endswith("_test") and not stem.startswith("test_") else ""
    stem = stem[: len(stem) - len(tail)]
    for n in itertools.count(1):
        name = str(p.with_name(f"{stem}_heldback{n if n > 1 else ''}{tail}{dot}{ext}"))
        if not ((Path(dst) / name).exists() or (Path(dst) / name).is_symlink()):
            return name


def copy_files(
    paths: Collection[str], src: str, dst: str, move: bool = False, replace: bool = True,
) -> dict[str, str]:
    """Copy (or `move`) the regular files `paths`, relative, from `src` into
    the same place under `dst`: the held-back tests into the hidden dir, a
    scratch copy and, at the end, the worktree. A path that would leave
    `dst` (absolute, `..`, `.git`, a symlinked parent dir — the agent writes
    both trees) or that is no regular file in `src` is skipped; a file or
    link already at the target is replaced, or with `replace=False` kept,
    the copy going to a free name next to it (`heldback_path`). Returns
    {path: where it went in `dst`} for the files copied."""
    done = {}
    for path in paths:
        parts = Path(path).parts
        if Path(path).is_absolute() or ".." in parts or ".git" in parts:
            continue
        s, d = Path(src) / path, Path(dst) / path
        if s.is_symlink() or not s.is_file():
            continue
        if any((Path(dst) / Path(*parts[:i])).is_symlink() for i in range(1, len(parts))):
            log.warning("held-back test %s skipped: a parent dir in %s is a symlink", path, dst)
            continue
        if d.is_dir() and not d.is_symlink():
            log.warning("held-back test %s skipped: a directory is in its place in %s", path, dst)
            continue
        target = path
        if d.is_symlink() or d.exists():
            if replace:
                d.unlink()
            else:
                target = heldback_path(path, dst)
                d = Path(dst) / target
        d.parent.mkdir(parents=True, exist_ok=True)
        if move:
            shutil.move(s, d)
        else:
            shutil.copy2(s, d)
        done[path] = target
    return done
