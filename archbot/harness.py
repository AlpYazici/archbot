"""A project's configuration in the database — its profile, its policy and
what every agent is told — versioned.

A revision is a full snapshot `{path: content}` of one project's files (text
only):

    profile.toml          the project's profile (profile.parse_profile)
    policy.toml           (optional) its policy (policy.parse_policy)
    analysis-format.toml  (optional) the layout of its analysis pages
    guidance.md           prepended to every agent's system prompt
    pr-template.md        the PR body (`[pr].template` in profile.toml names it)
    agents.toml           the agent roles, `[agents.<role>]` (agent_roles.AgentProfile)
    rules/<name>.md       copied into the worktree as .claude/rules/<name>.md
    skills/<name>/…       copied as .claude/skills/<name>/…
    repos/<key>.md        the repository's CLAUDE.md, by repo key: in the system
                          prompt of every agent run on that repository and copied
                          into its worktree

In a profile directory (`read_dir` / `write_dir`) the three config files sit
at its root and the rest under `harness/`; the API names them the same way.

The installation's own file set is the reserved project key `instance`
(kind INSTANCE): `instance.toml` (instance.parse_instance), `guidance.md` and
`agents.toml` for the installation's roles (agent_roles.INSTANCE_ROLES) — no
rules, skills or PR template; in its directory all three sit at the root.

`harness_revisions` is append-only, one history per project (`project`
column): every change (dashboard, CLI, an import, an applied learning) is a
new revision with its author and reason, nothing is ever deleted; a
project's active revision is its highest one, and a rollback is a new
revision carrying an older one's files. projects.py seeds an empty table
from the profile directory and the instance from its own (author
`seed`); after that the directories' files are never read for them.

Readers call `active()`: one indexed query for the highest rev per call, the
revision itself parsed once and cached — a change is used by the next read
without a restart, in this process and in every other one on the file.
Every write is validated as a whole snapshot (path safety, required files,
profile / policy / analysis format, the PR template's placeholders,
agents.toml: roles, fields and the skills / rules it names; tracker keys
no other project lists) and rejected with a `HarnessError` otherwise.
"""

from __future__ import annotations

import difflib
import json
import logging
import re
import sqlite3
import threading
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import NamedTuple

from pydantic import ValidationError

from .agent_roles import INSTANCE_ROLES, PROJECT_ROLES, AgentProfile, parse_agents
from .instance import InstanceConfig, parse_instance
from .models import utcnow
from .policy import Policy, parse_policy
from .profile import PR_PLACEHOLDERS, Profile, PrProfile, parse_profile
from .project_scope import INSTANCE
from .store import connect

log = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS harness_revisions (
    rev     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT NOT NULL,
    author  TEXT NOT NULL,           -- seed | learning:<id> | the dashboard user | cli
    reason  TEXT NOT NULL,
    files   TEXT NOT NULL,           -- JSON {path: content}: the full snapshot
    project TEXT NOT NULL DEFAULT '' -- the project's key (projects.py)
);
CREATE INDEX IF NOT EXISTS idx_harness_project ON harness_revisions (project, rev);
"""

GUIDANCE = "guidance.md"
AGENTS = "agents.toml"
PROFILE = "profile.toml"
POLICY = "policy.toml"
# A project's config files: at the snapshot's (and a profile directory's) root.
CONFIG_FILES = (PROFILE, POLICY, "analysis-format.toml")
# The kind of a project's file set; the installation's is INSTANCE (its
# reserved key, project_scope.py), with its files.
PROJECT = "project"
INSTANCE_TOML = "instance.toml"
INSTANCE_FILES = (INSTANCE_TOML, GUIDANCE, AGENTS)
KINDS = ("skills", "rules")
TEXT_SUFFIXES = (".md", ".txt", ".toml", ".json", ".yml", ".yaml", ".py", ".sh")
MAX_FILE_CHARS = 200_000


class HarnessError(ValueError):
    """A change that would leave an invalid harness (the API answers 400)."""


class HarnessConflict(HarnessError):
    """A file edited from a base revision that a later revision changed (409)."""


def open_db(path: str) -> sqlite3.Connection:
    """A connection with the table and its (project, rev) index."""
    conn = connect(path)
    conn.executescript(_SCHEMA)
    return conn


def check_path(path: str, template: str | None) -> None:
    """A harness file path: relative, normalized, no hidden or parent parts,
    a text suffix, under the allowed names (`template` = the PR template's;
    None for the instance file set, which holds INSTANCE_FILES only)."""
    p = PurePosixPath(path)
    if (not path or "\\" in path or p.is_absolute() or p.as_posix() != path
            or any(part in ("", "..") or part.startswith(".") for part in p.parts)):
        raise HarnessError(f"invalid path {path!r}")
    if p.suffix not in TEXT_SUFFIXES:
        raise HarnessError(f"{path}: text files only ({', '.join(TEXT_SUFFIXES)})")
    if template is None:
        if path not in INSTANCE_FILES:
            raise HarnessError(f"{path}: not an instance file (allowed: {', '.join(INSTANCE_FILES)})")
        return
    top, depth = p.parts[0], len(p.parts)
    if not ((depth == 1 and top in (GUIDANCE, AGENTS, template, *CONFIG_FILES))
            or (top == "rules" and depth >= 2 and p.suffix == ".md")
            or (top == "skills" and depth >= 3)
            or (top == "repos" and depth == 2 and p.suffix == ".md")):
        raise HarnessError(f"{path}: not a harness file (allowed: {', '.join(CONFIG_FILES)}, "
                           f"{GUIDANCE}, {template}, {AGENTS}, rules/<name>.md, skills/<name>/…, repos/<key>.md)")


def template_of(files: dict[str, str]) -> str:
    """The PR template's path as the snapshot's profile.toml names it (the
    default while that does not parse — `validate` reports why)."""
    try:
        return parse_profile(files).pr.template
    except ValueError:
        return PrProfile().template


def _why(exc: ValueError) -> str:
    """An exception as one line; a validation error as `Model: loc: msg; …`."""
    if isinstance(exc, ValidationError):
        return f"{exc.title}: " + "; ".join(
            f"{'.'.join(map(str, e['loc']))}: {e['msg']}" if e["loc"] else e["msg"]
            for e in exc.errors())
    return " ".join(str(exc).split())


def entries(files: dict[str, str], kind: str) -> dict[str, list[str]]:
    """The entries under `kind` (skills | rules) — a rule file or a skill
    directory — by name, each with its file paths."""
    out: dict[str, list[str]] = {}
    for path in sorted(files):
        parts = path.split("/")
        if parts[0] == kind and len(parts) > 1:
            out.setdefault(parts[1], []).append(path)
    return out


class Config(NamedTuple):
    """A snapshot's parsed configuration: a project's profile and policy, or
    the instance's InstanceConfig; the agent roles of either."""

    profile: Profile | None
    policy: Policy | None
    instance: InstanceConfig | None
    agents: dict[str, AgentProfile]


def validate(files: dict[str, str], kind: str = PROJECT) -> Config:
    """Check a whole snapshot of `kind` (PROJECT | INSTANCE); returns its
    parsed configuration. Raises HarnessError."""
    names = (INSTANCE_TOML,) if kind == INSTANCE else CONFIG_FILES
    if names[0] not in files:
        raise HarnessError(f"{names[0]} is required")
    for name in names:
        try:
            tomllib.loads(files.get(name, ""))
        except tomllib.TOMLDecodeError as exc:
            raise HarnessError(f"{name}: {exc}") from exc
    profile = policy = instance = None
    if kind == INSTANCE:
        try:
            instance = parse_instance(files[INSTANCE_TOML])
        except ValueError as exc:
            raise HarnessError(f"{INSTANCE_TOML}: {_why(exc)}") from exc
        template, roles = None, INSTANCE_ROLES
    else:
        try:
            profile = parse_profile(files)
        except ValueError as exc:
            raise HarnessError(f"profile: {_why(exc)}") from exc
        try:
            policy = parse_policy(files.get(POLICY, ""))
        except ValueError as exc:
            raise HarnessError(f"{POLICY}: {_why(exc)}") from exc
        template, roles = profile.pr.template, PROJECT_ROLES
    for path, content in files.items():
        check_path(path, template)
        if len(content) > MAX_FILE_CHARS:
            raise HarnessError(f"{path}: larger than {MAX_FILE_CHARS} characters")
    for required in (GUIDANCE, template) if template else (GUIDANCE,):
        if required not in files:
            raise HarnessError(f"{required} is required")
    missing = [p for p in PR_PLACEHOLDERS if template and p not in files[template]]
    if missing:
        raise HarnessError(f"{template} lacks placeholders: {', '.join(missing)}")
    try:
        agents = parse_agents(files.get(AGENTS, ""), roles)
    except ValueError as exc:
        raise HarnessError(f"{AGENTS}: {exc}") from exc
    for part in KINDS:
        known = {n for e in entries(files, part) for n in (e, e.removesuffix(".md"))}
        for role, agent in agents.items():
            for name in getattr(agent, part) or []:
                if name not in known:
                    raise HarnessError(
                        f"{AGENTS}: [agents.{role}] {part} names unknown {part[:-1]} {name!r}; "
                        f"known: {', '.join(sorted(entries(files, part))) or 'none'}")
    return Config(profile, policy, instance, agents)


_TABLE_HEAD_RE = re.compile(r"^[ \t]*\[", re.MULTILINE)
_RULES_KEY_RE = re.compile(r"^[ \t]*rules[ \t]*=[ \t]*\[", re.MULTILINE)


def _array_end(text: str, start: int) -> tuple[int, int | None]:
    """For the TOML array opening at `start`: the index of its closing `]`
    and of its last significant character (None when empty), strings and
    comments skipped."""
    i, last = start + 1, None
    while i < len(text):
        c = text[i]
        if c == "#":
            i = text.find("\n", i)
            if i < 0:
                break
        elif c in "\"'":
            i += 1
            while i < len(text) and text[i] != c:
                i += 2 if c == '"' and text[i] == "\\" else 1
            last = i
        elif c == "]":
            return i, last
        elif not c.isspace():
            last = i
        i += 1
    raise HarnessError(f"{AGENTS}: an unterminated rules list")


def _add_to_rules(text: str, role: str, name: str) -> str:
    """`name` appended to the `rules = [...]` array of `[agents.<role>]`,
    in the array's own layout (one line, or one item per line)."""
    head = re.search(rf'^[ \t]*\[[ \t]*agents[ \t]*\.[ \t]*"?{role}"?[ \t]*\][ \t]*(?:#.*)?$',
                     text, re.MULTILINE)
    nxt = _TABLE_HEAD_RE.search(text, head.end()) if head else None
    key = _RULES_KEY_RE.search(text, head.end(), nxt.start() if nxt else len(text)) if head else None
    if key is None:
        raise HarnessError(f"{AGENTS}: no `rules = [...]` under [agents.{role}] to add {name!r} to")
    start = key.end() - 1
    close, last = _array_end(text, start)
    item = json.dumps(name)
    if last is None:
        return text[:start + 1] + item + text[start + 1:]
    trailing = text[last] == ","
    if "\n" not in text[start:close]:
        return text[:last + 1] + (f" {item}," if trailing else f", {item}") + text[last + 1:]
    # One item per line: a new line after the last item's (and its comment).
    indent = re.match(r"[ \t]*", text[text.rfind("\n", 0, last) + 1:]).group()
    eol = text.find("\n", last)
    at = close if eol < 0 or eol > close else eol
    return (text[:last + 1] + ("" if trailing else ",") + text[last + 1:at]
            + f"\n{indent}{item}" + ("," if trailing else "") + text[at:])


def grant_rule(agents_toml: str, name: str, roles: list[str]) -> str:
    """`agents_toml` with the rule `name` added to the `rules` list of each
    of `roles` that has a list without it (a role without a table or a list
    already sees every rule). The text is edited in place — comments and
    layout stay, only the touched arrays change — and the result re-parsed:
    HarnessError for an unknown role or a layout this cannot edit (e.g. an
    inline table)."""
    try:
        agents = parse_agents(agents_toml, PROJECT_ROLES)
    except ValueError as exc:
        raise HarnessError(f"{AGENTS}: {exc}") from exc
    unknown = sorted(set(roles) - set(PROJECT_ROLES))
    if unknown:
        raise HarnessError(f"unknown agent roles: {unknown}; known: {', '.join(PROJECT_ROLES)}")
    want = {r: [*agents[r].rules, name] for r in roles
            if r in agents and not agents[r].sees("rules", f"{name}.md")}
    text = agents_toml
    for role in want:
        text = _add_to_rules(text, role, name)
    expected = {r: a.model_copy(update={"rules": want[r]}) if r in want else a
                for r, a in agents.items()}
    try:
        ok = parse_agents(text, PROJECT_ROLES) == expected
    except ValueError:
        ok = False
    if not ok:
        raise HarnessError(f"{AGENTS}: could not add {name!r} to the rules of "
                           f"{', '.join(want)}; edit the lists by hand")
    return text


def _bracket_depth(text: str) -> int:
    """How many `[` the TOML line fragment leaves open (quoted text and a
    comment not counted)."""
    depth, quote = 0, None
    for ch in text:
        if quote:
            quote = None if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif ch == "#":
            break
        else:
            depth += {"[": 1, "]": -1}.get(ch, 0)
    return depth


def with_value(text: str, section: str, key: str, value: bool | int | str | list[str]) -> str:
    """The TOML `text` with `key` of the table `[section]` set to `value`
    (a bool, an int, a string or a list of strings) — the rest of the file,
    its comments and order kept: the key's line (a multi-line array
    included) replaced, else added under the table's header, else the
    table added at the end. HarnessError when the result does not read
    back as the value."""
    rendered = (json.dumps(value) if isinstance(value, bool | int) and not isinstance(value, str)
                else "[" + ", ".join(json.dumps(v, ensure_ascii=False) for v in value) + "]"
                if isinstance(value, list) else json.dumps(value, ensure_ascii=False))
    line = f"{key} = {rendered}"
    lines = text.split("\n")
    header = next((i for i, ln in enumerate(lines) if ln.strip() == f"[{section}]"), None)
    if header is None:
        out = text.rstrip("\n") + f"\n\n[{section}]\n{line}\n"
    else:
        end = next((i for i in range(header + 1, len(lines)) if lines[i].startswith("[")), len(lines))
        at = next((i for i in range(header + 1, end) if re.match(rf"{re.escape(key)}\s*=", lines[i])), None)
        if at is None:
            lines.insert(header + 1, line)
        else:
            stop, depth = at, _bracket_depth(lines[at].split("=", 1)[1])
            while depth > 0 and stop + 1 < end:          # a multi-line array's lines go too
                stop += 1
                depth += _bracket_depth(lines[stop])
            lines[at:stop + 1] = [line]
        out = "\n".join(lines)
    try:
        parsed = tomllib.loads(out)
    except tomllib.TOMLDecodeError as exc:
        raise HarnessError(f"{section}.{key}: {exc}") from None
    if parsed.get(section, {}).get(key) != value:
        raise HarnessError(f"{section}.{key} did not read back as {value!r}")
    return out


def appended(files: dict[str, str], path: str, text: str,
             roles: list[str] | None = None) -> dict[str, str]:
    """`files` with `text` as a new paragraph at the end of `path` (created
    when missing) and, for `roles`, the rule file in their rules lists
    (grant_rule) — what `Harness.append` commits, and the candidate a
    learned rule is replayed against (replay.py)."""
    old = files.get(path, "").rstrip()
    out = {**files, path: f"{old}\n\n{text.strip()}\n" if old else f"{text.strip()}\n"}
    if roles:
        agents = grant_rule(files.get(AGENTS, ""), path.split("/")[1].removesuffix(".md"), roles)
        if agents != files.get(AGENTS, ""):
            out[AGENTS] = agents
    return out


def dir_path(path: str, kind: str = PROJECT) -> str:
    """Where a snapshot path sits in its directory, and how the API names
    it: a project's config files at the root and its harness under
    `harness/`; the instance's files all at the root."""
    return path if kind == INSTANCE or path in CONFIG_FILES else f"harness/{path}"


def read_dir(root: str | Path) -> dict[str, str]:
    """A profile directory as a snapshot: its config files (`<root>/*.toml`,
    pool.toml aside — projects.py imports that) and every text file a
    revision may hold under `<root>/harness/` (anything else is skipped,
    with a warning). A directory with an instance.toml is the instance file
    set: its INSTANCE_FILES at the root."""
    root = Path(root)
    if (root / INSTANCE_TOML).is_file():
        for p in sorted(root.iterdir()):
            if p.name not in INSTANCE_FILES:
                log.warning("instance %s: %s skipped (not an instance file)", root, p.name)
        return {name: (root / name).read_text(encoding="utf-8") for name in INSTANCE_FILES
                if (root / name).is_file()}
    files = {name: (root / name).read_text(encoding="utf-8") for name in CONFIG_FILES
             if (root / name).is_file()}
    for p in sorted(root.glob("*.toml")):
        if p.name not in (*CONFIG_FILES, "pool.toml"):
            log.warning("profile %s: %s skipped (not a project file)", root, p.name)
    template, harness = template_of(files), root / "harness"
    for p in sorted(harness.rglob("*")) if harness.is_dir() else []:
        if not p.is_file() or "__pycache__" in p.parts:
            continue
        rel = p.relative_to(harness).as_posix()
        try:
            check_path(rel, template)
            files[rel] = p.read_text(encoding="utf-8")
        except (HarnessError, UnicodeDecodeError) as exc:
            log.warning("profile %s: harness/%s skipped (%s)", root, rel, exc)
    return files


def write_dir(root: str | Path, files: dict[str, str]) -> None:
    """A snapshot as a profile directory, the layout read_dir reads (an
    export). Refuses a directory that is not empty: a stale file left in it
    would come back with the next import."""
    root = Path(root)
    if root.exists() and any(root.iterdir()):
        raise HarnessError(f"{root} is not empty")
    kind = INSTANCE if INSTANCE_TOML in files else PROJECT
    template = None if kind == INSTANCE else template_of(files)
    for path, content in files.items():
        check_path(path, template)
        target = root / dir_path(path, kind)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def _changed(old: dict[str, str], new: dict[str, str]) -> list[str]:
    return sorted(p for p in set(old) | set(new) if old.get(p) != new.get(p))


def _check_tracker_keys(conn: sqlite3.Connection, project: str, keys: list[str]) -> None:
    """A project's `[tracker] project_keys` must not be another project's —
    an issue belongs to one project (projects.for_issue)."""
    if not keys:
        return
    rows = conn.execute(
        "SELECT project, files FROM harness_revisions WHERE rev IN "
        "(SELECT MAX(rev) FROM harness_revisions GROUP BY project) AND project NOT IN (?, ?)",
        (project, INSTANCE)).fetchall()
    for row in rows:
        try:
            theirs = parse_profile(json.loads(row["files"])).tracker.project_keys
        except ValueError:
            continue
        clash = sorted(set(keys) & set(theirs))
        if clash:
            raise HarnessError(f"{PROFILE}: tracker.project_keys {', '.join(clash)} "
                               f"already belong to project {row['project']!r}")


@dataclass(frozen=True)
class Revision:
    rev: int
    ts: str
    author: str
    reason: str
    files: dict[str, str]
    profile: Profile | None              # a project's (None for the instance)
    policy: Policy | None                # a project's
    instance: InstanceConfig | None      # the instance's (None for a project)
    agents: dict[str, AgentProfile]

    @property
    def template(self) -> str | None:
        """The PR template's path (None for the instance)."""
        return self.profile.pr.template if self.profile else None

    @property
    def roles(self) -> tuple[str, ...]:
        """The agent roles this file set configures."""
        return INSTANCE_ROLES if self.instance else PROJECT_ROLES

    @property
    def guidance(self) -> str:
        return self.files[GUIDANCE]

    def repo_guidance(self, key: str) -> str | None:
        """The installation's CLAUDE.md for the repository `key` (None: none)."""
        return self.files.get(f"repos/{key}.md")

    @property
    def pr_template(self) -> str:
        return self.files[self.template]

    def agent(self, role: str) -> AgentProfile:
        return self.agents.get(role) or AgentProfile()

    def entries(self, kind: str) -> dict[str, list[str]]:
        return entries(self.files, kind)


class Harness:
    """One project's revisions in `harness_revisions` (or the instance's,
    key INSTANCE): the active revision for the readers, history / diff and
    the writes (projects.py hands them out). Synchronous (tiny, indexed
    queries), on its own connection, opened on first use; thread-safe."""

    def __init__(self, path: str, project: str):
        self._path = path
        self.project = project
        self.kind = INSTANCE if project == INSTANCE else PROJECT
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        self._active: Revision | None = None

    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = open_db(self._path)
        return self._conn

    def _snapshot(self, rev: int) -> sqlite3.Row:
        row = self._db().execute("SELECT * FROM harness_revisions WHERE rev = ? AND project = ?",
                                 (rev, self.project)).fetchone()
        if row is None:
            raise KeyError(f"unknown harness revision {rev}")
        return row

    def active(self) -> Revision:
        """The active (highest) revision of the project."""
        with self._lock:
            latest = self._db().execute("SELECT MAX(rev) FROM harness_revisions WHERE project = ?",
                                        (self.project,)).fetchone()[0]
            if latest is None:
                raise KeyError(f"unknown project {self.project!r}")
            if self._active is None or self._active.rev != latest:
                row = self._snapshot(latest)
                files = json.loads(row["files"])
                self._active = Revision(
                    rev=row["rev"], ts=row["ts"], author=row["author"], reason=row["reason"],
                    files=files, **validate(files, self.kind)._asdict())
            return self._active

    def files(self, rev: int) -> dict[str, str]:
        """The snapshot of revision `rev` (KeyError when there is none)."""
        with self._lock:
            return json.loads(self._snapshot(rev)["files"])

    def revisions(self) -> list[tuple[int, str, dict[str, str]]]:
        """Every revision of the project, oldest first: rev, ts and its files."""
        with self._lock:
            rows = self._db().execute(
                "SELECT rev, ts, files FROM harness_revisions WHERE project = ? ORDER BY rev",
                (self.project,)).fetchall()
        return [(r["rev"], r["ts"], json.loads(r["files"])) for r in rows]

    def history(self, limit: int = 100) -> list[dict]:
        """Revisions newest first: rev, ts, author, reason and the paths that
        changed against the revision before."""
        with self._lock:
            rows = self._db().execute(
                "SELECT * FROM harness_revisions WHERE project = ? ORDER BY rev DESC LIMIT ?",
                (self.project, limit + 1)).fetchall()
        snaps = [json.loads(r["files"]) for r in rows]
        return [{"rev": r["rev"], "ts": r["ts"], "author": r["author"], "reason": r["reason"],
                 "changed": _changed(snaps[i + 1] if i + 1 < len(rows) else {}, snaps[i])}
                for i, r in enumerate(rows[:limit])]

    def diff(self, a: int, b: int) -> list[dict]:
        """Per changed path from revision `a` to `b`: status (added / deleted /
        modified) and a unified diff."""
        old, new = self.files(a), self.files(b)
        out = []
        for path in _changed(old, new):
            status = "added" if path not in old else "deleted" if path not in new else "modified"
            lines = difflib.unified_diff(
                old.get(path, "").splitlines(), new.get(path, "").splitlines(),
                f"a/{path}" if path in old else "/dev/null",
                f"b/{path}" if path in new else "/dev/null", lineterm="")
            out.append({"path": path, "status": status, "diff": "\n".join(lines)})
        return out

    # ---------------- writes: each one a new revision ----------------

    def _check_base(self, current: dict, path: str, base_rev: int | None) -> None:
        """Optimistic concurrency, run inside the commit: HarnessConflict when
        `path` differs between revision `base_rev` and the latest one, naming
        the newest revision that changed it. No base_rev: no check."""
        if base_rev is None:
            return
        prev = self.files(base_rev).get(path)
        if current.get(path) == prev:
            return
        changed_in = base_rev
        for row in self._db().execute(
                "SELECT rev, files FROM harness_revisions WHERE project = ? AND rev > ? ORDER BY rev",
                (self.project, base_rev)).fetchall():
            now = json.loads(row["files"]).get(path)
            if now != prev:
                changed_in, prev = row["rev"], now
        raise HarnessConflict(f"{path} changed in revision {changed_in} since revision {base_rev}")

    def write(self, path: str, content: str, *, author: str, reason: str,
              base_rev: int | None = None) -> int | None:
        """Create or replace a file. Returns the new rev, None when nothing
        changed. `base_rev`: the revision the edit started from (conflict check)."""
        check_path(path, self.active().template)

        def change(current: dict) -> dict:
            self._check_base(current, path, base_rev)
            return {**current, path: content}
        return self.commit(change, author, reason)

    def append(self, path: str, text: str, *, author: str, reason: str,
               roles: list[str] | None = None) -> int | None:
        """Add `text` as a new paragraph at the end of a file (created when
        missing). `roles`: the rule file is also added to those roles'
        `rules` lists (grant_rule), in the same revision."""
        check_path(path, self.active().template)
        if roles and not path.startswith("rules/"):
            raise HarnessError(f"{path}: only a rule is granted to roles")
        return self.commit(lambda current: appended(current, path, text, roles), author, reason)

    def delete(self, path: str, *, author: str, reason: str) -> int | None:
        check_path(path, self.active().template)

        def change(current):
            if path not in current:
                raise KeyError(f"no harness file {path}")
            return {p: c for p, c in current.items() if p != path}
        return self.commit(change, author, reason)

    def rollback(self, rev: int, *, author: str, reason: str) -> int | None:
        """A new revision with the files of revision `rev`."""
        return self.replace(self.files(rev), author=author, reason=reason)

    def replace(self, files: dict[str, str], *, author: str, reason: str) -> int | None:
        """A new revision with exactly `files` (an import, a rollback)."""
        return self.commit(lambda current: files, author, reason)

    def commit(self, change: Callable[[dict | None], dict], author: str,
               reason: str) -> int | None:
        """Append `change(files of the project's latest revision, None when
        there is none)` as a new revision in one write transaction — a
        concurrent writer (another process) waits, so no change is lost.
        Returns the new rev, None for a no-op."""
        with self._lock:
            conn = self._db()
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT files FROM harness_revisions WHERE project = ? ORDER BY rev DESC LIMIT 1",
                    (self.project,)).fetchone()
                current = json.loads(row["files"]) if row else None
                files = change(current)
                if files == current:
                    conn.rollback()
                    return None
                config = validate(files, self.kind)
                if config.profile:
                    _check_tracker_keys(conn, self.project, config.profile.tracker.project_keys)
                cur = conn.execute(
                    "INSERT INTO harness_revisions (ts, author, reason, files, project) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (utcnow().isoformat(), author, reason, json.dumps(files, sort_keys=True),
                     self.project))
                conn.commit()
                return int(cur.lastrowid)
            except BaseException:
                conn.rollback()
                raise
