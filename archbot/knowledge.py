"""The knowledge layer: every agent can know the whole system without loading
all of it — a small map, then reading on demand with its own Grep/Glob/Read.

Two sources fill the `knowledge` table (event store, the one database):

- **Confluence** (`sync_confluence`): the projects' `[knowledge]` spaces
  (a space two projects list is copied once), never a personal one.
  Incremental: one listing per space gives every page's
  version and parent; only new or changed pages are fetched (bounded
  concurrency; the client honours a 429's Retry-After); rows of pages gone
  upstream are deleted. Storage format becomes text through
  `confluence_storage.storage_to_text` (metadata macros skipped, expand macros kept
  under their title).
  Nothing is ever written to Confluence.
- **Repo maps** (`sync_repo_maps`): one page per registered repository,
  written by the read-only `mapper` role of the repo's project on a base
  snapshot mounted at /repos/<key>, regenerated only when the pool clone's
  default-branch HEAD differs from the stored version.

`render` writes a project's folder `knowledge_dir/<project>/` from the
table — `INDEX.md`, a table of contents (one line per repo of the project
with its purpose; per Confluence space of the project the top two tree
levels with paths and subtree page counts), `repos/<key>.md`,
`confluence/<SPACE>/<page path>.md` — file by file (atomic replace),
leaving no stale file in the trees it owns; other top-level entries are
left alone (later sources). `render_all` renders every project's and the
root `INDEX.md` listing the projects. agent_command mounts a job agent's
project folder read-only at /knowledge, the Assistant's the root.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime
from pathlib import Path

from . import analyst_run, git_ops, project_scope
from .confluence_storage import storage_to_text
from .files import safe_name, write_if_changed
from .git_ops import slugify
from .github import repo_slug
from .models import Phase, utcnow

log = logging.getLogger(__name__)

_FETCH_CONCURRENCY = 4      # page bodies fetched in parallel
_MAP_SECTIONS = ("Purpose", "Stack", "Entry points", "Main directories", "Integrations",
                 "Data stores", "Docs", "Verify and test", "Conventions")
_MANAGED = ("repos", "confluence")   # the folder's trees this module owns
_INDEX_DEPTH = 2            # Confluence tree levels INDEX.md lists per space

_MAP_RE = re.compile(r"<map>\s*(.*?)\s*</map>", re.DOTALL | re.IGNORECASE)
_PURPOSE_RE = re.compile(r"^##\s*Purpose\s*\n+\s*(\S.*)$", re.MULTILINE | re.IGNORECASE)

MAP_SYSTEM = (
    "You write the MAP of one software repository: a one-page orientation for "
    "the engineers and agents who work across the whole system, not its "
    "documentation. The repository is mounted read-only (path in the prompt). "
    "Skim what you need — README, manifests, CI and test config, the directory "
    "layout, the entry points — and do not read everything. Never modify "
    "files. State only what the files show; write `unknown` where they do not. "
    "Output ONLY the map in markdown inside literal <map>...</map> tags, about "
    "one page (at most 80 lines), with exactly these sections in this order:\n"
    + "\n".join(f"## {s}" for s in _MAP_SECTIONS) + "\n"
    "Purpose starts with ONE sentence saying what the repository is for. Entry "
    "points, Main directories and Docs list real paths (`path` — what it is). "
    "Integrations names the other repositories, services and external APIs it "
    "talks to and how (HTTP, queue, shared database, SDK). Verify and test "
    "gives the commands as the manifests / CI define them."
)


# ---------------- Confluence ----------------

def _ancestors(page, by_id: dict) -> list[dict]:
    """The page's ancestors inside its space, root first (cycle-safe)."""
    chain, seen, pid = [], {page.id}, page.parent_id
    while pid in by_id and pid not in seen:
        seen.add(pid)
        parent = by_id[pid]
        chain.append({"id": parent.id, "title": parent.title})
        pid = parent.parent_id
    return chain[::-1]


async def _sync_space(cf, es, key: str, name: str, pages: list, stored: dict, stats: dict) -> None:
    by_id = {p.id: p for p in pages}
    sem = asyncio.Semaphore(_FETCH_CONCURRENCY)

    async def one(p) -> None:
        meta = {"space": key, "space_name": name, "ancestors": _ancestors(p, by_id),
                "modified": p.updated}
        old = stored.get(p.id)
        if old and old["version"] == str(p.version):
            stats["unchanged"] += 1
            if old["title"] != p.title or old["meta"] != meta:   # moved in the tree
                await es.put_knowledge("confluence", p.id, title=p.title, url=p.url,
                                       version=str(p.version), content=None, meta=meta)
            return
        async with sem:
            full = await cf.get_page(p.id)
        await es.put_knowledge("confluence", p.id, title=full.title, url=full.url or p.url,
                               version=str(full.version), content=storage_to_text(full.storage, keep_expand=True),
                               meta=meta)
        stats["fetched"] += 1

    results = await asyncio.gather(*(one(p) for p in pages), return_exceptions=True)
    stats["errors"] += [f"{key}/{p.id}: {r}" for p, r in zip(pages, results) if isinstance(r, Exception)]


def _spaces(engine, project: str | None = None) -> list[str]:
    """The Confluence spaces `project` lists — None: every project's, each
    once."""
    p = engine.projects
    keys = p.keys() if project is None else [project]
    return list(dict.fromkeys(s for k in keys
                              for s in p.get(k).active().profile.knowledge.confluence_spaces))


async def sync_confluence(engine) -> dict:
    """Bring the Confluence copy up to date (see the module docstring). A
    space that cannot be listed keeps its rows; rows of a space no project
    lists any more go."""
    spaces = _spaces(engine)
    es = engine.events
    stored = {r["key"]: r for r in await es.knowledge_items("confluence")}
    stats: dict = {"spaces": {}, "fetched": 0, "unchanged": 0, "deleted": 0, "errors": []}
    listed: set[str] = set()
    upstream: set[str] = set()
    if spaces:
        async with engine.confluence_factory() as cf:
            for key in spaces:
                try:
                    space = await cf.space(key)
                    if space is None or space.get("type") == "personal":
                        raise ValueError("no such space" if space is None else "a personal space")
                    pages = await cf.space_pages(str(space["id"]))
                except Exception as exc:  # noqa: BLE001 — one space never stops the others
                    stats["errors"].append(f"{key}: {exc}")
                    continue
                listed.add(key)
                upstream.update(p.id for p in pages)
                stats["spaces"][key] = len(pages)
                await _sync_space(cf, es, key, space.get("name") or key, pages, stored, stats)
    gone = [k for k, r in stored.items() if k not in upstream
            and (r["meta"].get("space") in listed or r["meta"].get("space") not in spaces)]
    await es.delete_knowledge("confluence", gone)
    stats["deleted"] = len(gone)
    return stats


# ---------------- repo maps ----------------

def _base(repo, settings) -> str:
    return repo.base_branch or settings.base_branch


async def _head(repo, settings) -> str:
    """The pool clone's default-branch HEAD, fetched first (a failed fetch
    falls back to the last fetched state)."""
    if not await git_ops.is_git_repo(repo.local_path):
        raise RuntimeError(f"no clone at {repo.local_path} (archbot pool-sync)")
    try:
        await git_ops.fetch(repo.local_path, "origin", _base(repo, settings))
    except git_ops.GitError as exc:
        log.warning("knowledge: fetching %s failed, using the last fetched state: %s", repo.key, exc)
    return (await git_ops.run_git(["rev-parse", f"origin/{_base(repo, settings)}"],
                                  cwd=repo.local_path))[1]


def _purpose(map_md: str) -> str:
    """The first sentence of the map's Purpose section."""
    m = _PURPOSE_RE.search(map_md)
    return re.split(r"(?<=[.!?])\s", m.group(1).strip(), maxsplit=1)[0][:200] if m else ""


async def _map_repo(engine, repo, others: list[str]) -> str | None:
    """Write and store one repo map; returns why it failed, None when stored."""
    snapshot = await engine.sandbox.prepare_snapshot(repo, "map")
    try:
        sha = (await git_ops.run_git(["rev-parse", "HEAD"], cwd=snapshot))[1]
        base = _base(repo, engine.settings)
        path = f"/repos/{repo.key}" if engine.settings.run_agent_in_container else snapshot
        prompt = (f"Repository `{repo.key}` ({base} at {sha[:12]}) is mounted read-only at {path}. "
                  f"The other repositories of the system: {', '.join(others) or 'none'}. "
                  "Write its map.")
        job = analyst_run.loop_job(f"map-{repo.key}-{utcnow():%Y%m%d}",
                                   f"Repository map · {repo.key}", repo.key)
        await engine.store.save(job)
        result = await analyst_run.run(engine, job, "mapper", MAP_SYSTEM, prompt,
                                       analyst_run.workdir(engine, "map"),
                                       related={repo.key: snapshot}, knowledge=False)
        m = _MAP_RE.search(result.text or "") if result.ok else None
        body = m.group(1) if m and _PURPOSE_RE.search(m.group(1)) else None
        job.phase = Phase.DONE if body else Phase.ERROR
        await engine.store.save(job)
        if body is None:
            return result.error or "no <map> with a Purpose section in the answer"
        slug = repo_slug(repo.remote)
        await engine.events.put_knowledge(
            "repo", repo.key, title=repo.key, url=f"https://github.com/{slug}" if slug else "",
            version=sha, content=body, meta={"purpose": _purpose(body), "base": base})
        return None
    finally:
        await engine.sandbox.cleanup(snapshot)


async def sync_repo_maps(engine) -> dict:
    """Map the registered repositories whose default-branch HEAD moved (or
    that have no map) — each by its project's mapper, naming the project's
    other repos; drop the maps of repositories no longer registered. The
    brakes (pause, token ceiling, no account) hold back new maps."""
    es = engine.events
    stored = {r["key"]: r for r in await es.knowledge_items("repo")}
    keys = [r.key for r in engine.registry.repos]
    stats: dict = {"generated": [], "unchanged": [], "failed": {},
                   "removed": [k for k in stored if k not in keys]}
    await es.delete_knowledge("repo", stats["removed"])
    for repo in engine.registry.repos:
        try:
            if (stored.get(repo.key) or {}).get("version") == await _head(repo, engine.settings):
                stats["unchanged"].append(repo.key)
                continue
            others = [r.key for r in engine.registry.for_project(repo.project) if r.key != repo.key]
            with project_scope.scope(repo.project):
                error = await engine.brakes() or await _map_repo(engine, repo, others)
        except Exception as exc:  # noqa: BLE001 — one repository never stops the others
            error = str(exc)
        if error:
            stats["failed"][repo.key] = error
        else:
            stats["generated"].append(repo.key)
    return stats


# ---------------- the folder ----------------

def _page_paths(pages: list[dict]) -> dict[str, str]:
    """Page id → its file under confluence/: `<SPACE>/<ancestor slugs>/<slug>.md`.
    A sibling whose slug is taken gets its id appended (lowest id first)."""
    segment: dict[str, str] = {}
    taken: set[tuple] = set()
    for p in sorted(pages, key=lambda p: (len(p["key"]), p["key"])):
        anc = p["meta"].get("ancestors") or []
        place = (p["meta"].get("space"), anc[-1]["id"] if anc else None)
        slug = slugify(p["title"], 60)
        if (*place, slug) in taken:
            slug = f"{slug}-{p['key']}"
        taken.add((*place, slug))
        segment[p["key"]] = slug
    return {p["key"]: "/".join([
        safe_name(p["meta"].get("space") or "space"),
        *(segment.get(a["id"]) or slugify(a["title"], 60) for a in p["meta"].get("ancestors") or []),
        segment[p["key"]],
    ]) + ".md" for p in pages}


def _page_file(p: dict) -> str:
    m = p["meta"]
    trail = " / ".join([a["title"] for a in m.get("ancestors") or []] + [p["title"]])
    return (f"# {p['title']}\n\n> Confluence {m.get('space')} · version {p['version']} · "
            f"modified {m.get('modified') or 'unknown'} · {p['url'] or 'no link'}\n"
            f"> Path: {trail}\n\n{p['content'] or ''}\n")


def _repo_file(r: dict) -> str:
    link = f" · {r['url']}" if r["url"] else ""
    return (f"# {r['key']}\n\n> Repository map · {r['meta'].get('base')} at {(r['version'] or '')[:12]}"
            f" · generated {r['updated_at'][:10]}{link}\n\n{r['content'] or ''}\n")


def _below(children: dict, key: str) -> int:
    """Pages in the subtree under `key`."""
    return sum(1 + _below(children, c["key"]) for c in children.get(key, []))


def _tree(children: dict, parent: str | None, depth: int, paths: dict, lines: list[str]) -> None:
    """The top `_INDEX_DEPTH` levels of the page tree as an indented list,
    titles in alphabetical order, each with the size of its subtree; the
    folder of an unlisted subtree is named so it can be globbed."""
    for p in sorted(children.get(parent, []), key=lambda x: x["title"].casefold()):
        line = f"{'  ' * depth}- {p['title']} — `confluence/{paths[p['key']]}`"
        below = _below(children, p["key"])
        if below:
            line += f" · {below} page{'s' if below > 1 else ''} below"
            if depth + 1 == _INDEX_DEPTH:
                line += f" in `confluence/{paths[p['key']].removesuffix('.md')}/`"
        lines.append(line)
        if depth + 1 < _INDEX_DEPTH:
            _tree(children, p["key"], depth + 1, paths, lines)


def _index(repo_keys: list[str], repos: dict, pages: list[dict], paths: dict, now: datetime) -> str:
    lines = ["# Knowledge index", "",
             (f"A read-only copy of the system's knowledge, rendered {now:%Y-%m-%d %H:%M} UTC. "
             "Paths are relative to this folder: open a file with Read, search with Grep / Glob. "
             f"Each Confluence space is listed {_INDEX_DEPTH} levels deep; deeper pages are files "
             "in the folders named next to their parents."),
             "", f"## Repositories ({len(repo_keys)})", ""]
    for key in repo_keys:
        r = repos.get(key)
        lines.append(f"- **{key}** — `repos/{safe_name(key)}.md` — "
                     f"{r['meta'].get('purpose') or 'no purpose line'}" if r
                     else f"- **{key}** — no map yet")
    by_space: dict[str, list[dict]] = {}
    for p in pages:
        by_space.setdefault(p["meta"].get("space") or "?", []).append(p)
    if by_space:
        lines += ["", "## Confluence"]
    for space in sorted(by_space):
        group = by_space[space]
        ids = {p["key"] for p in group}
        children: dict[str | None, list[dict]] = {}
        for p in group:
            anc = p["meta"].get("ancestors") or []
            children.setdefault(anc[-1]["id"] if anc and anc[-1]["id"] in ids else None, []).append(p)
        name = group[0]["meta"].get("space_name") or space
        lines += ["", f"### {space} · {name} ({len(group)} pages)", ""]
        _tree(children, None, 0, paths, lines)
    return "\n".join(lines) + "\n"


def _prune(root: Path, trees, files: dict) -> int:
    """Remove every file under `root`'s `trees` that `files` does not hold
    (and the folders left empty); returns the files removed."""
    removed = 0
    for tree in trees:
        # Deepest first: a folder is looked at after everything inside it.
        for path in sorted((root / tree).rglob("*"), reverse=True):
            if path.is_dir():
                if not any(path.iterdir()):
                    path.rmdir()
            elif path.relative_to(root).as_posix() not in files:
                path.unlink()
                removed += 1
        if (root / tree).is_dir() and not any((root / tree).iterdir()):
            (root / tree).rmdir()
    return removed


def render(items: list[dict], repo_keys: list[str], root: Path, now: datetime | None = None) -> dict:
    """Write one knowledge folder from the table rows (`items` with content)
    and remove every file of the owned trees no row produces any more."""
    repos = {r["key"]: r for r in items if r["source"] == "repo"}
    pages = [r for r in items if r["source"] == "confluence"]
    paths = _page_paths(pages)
    files = {f"repos/{safe_name(k)}.md": _repo_file(r) for k, r in repos.items()}
    files.update({f"confluence/{paths[p['key']]}": _page_file(p) for p in pages})
    files["INDEX.md"] = _index(repo_keys, repos, pages, paths, now or utcnow())
    written = sum(write_if_changed(root / rel, text) for rel, text in files.items())
    return {"files": len(files), "written": written, "removed": _prune(root, _MANAGED, files)}


def _projects_index(rows: list[tuple[str, str, int, int]], now: datetime) -> str:
    lines = ["# Knowledge index", "",
             (f"A read-only copy of the system's knowledge, one folder per project, rendered "
             f"{now:%Y-%m-%d %H:%M} UTC. Paths are relative to this folder: each project's "
             "`INDEX.md` lists its repositories and Confluence spaces; open a file with Read, "
             "search with Grep / Glob."), "", f"## Projects ({len(rows)})", ""]
    lines += [f"- **{key}** · {name} — `{key}/INDEX.md` — {n_repos} repositor"
              f"{'y' if n_repos == 1 else 'ies'}, {n_spaces} Confluence space"
              f"{'' if n_spaces == 1 else 's'}" for key, name, n_repos, n_spaces in rows]
    return "\n".join(lines) + "\n"


def render_all(engine, items: list[dict], now: datetime | None = None) -> dict:
    """Every project's folder (`knowledge_dir/<project>/`: its repos' maps and
    its spaces' pages) and the root `INDEX.md` of the projects."""
    root, p, now = Path(engine.settings.knowledge_dir), engine.projects, now or utcnow()
    out, rows = {"files": 0, "written": 0, "removed": 0}, []
    for key in p:
        repo_keys = [r.key for r in engine.registry.for_project(key)]
        spaces = _spaces(engine, key)
        mine = [i for i in items if (i["key"] in repo_keys if i["source"] == "repo"
                                     else i["meta"].get("space") in spaces)]
        for k, v in render(mine, repo_keys, root / key, now).items():
            out[k] += v
        rows.append((key, p.get(key).active().profile.name, len(repo_keys), len(spaces)))
    out["files"] += 1
    out["written"] += write_if_changed(root / "INDEX.md", _projects_index(rows, now))
    return out


async def sync(engine, *, confluence: bool = True, repos: bool = True) -> dict:
    """The nightly knowledge step: Confluence copy, repo maps, the folders
    re-rendered, and an `archbot.knowledge` heartbeat with the counts."""
    out: dict = {}
    if confluence:
        try:
            out["confluence"] = await sync_confluence(engine)
        except Exception as exc:  # noqa: BLE001 — e.g. no credentials: the maps still run
            out["confluence"] = {"errors": [str(exc)]}
    if repos:
        out["repos"] = await sync_repo_maps(engine)
    out["render"] = render_all(engine, await engine.events.knowledge_items(content=True))
    await engine.record(engine.events.record_event(
        "archbot", "archbot.knowledge", origin="agent", payload=out))
    return out


async def status(engine, project: str | None = None) -> dict:
    """`GET /api/factory/knowledge`: the folder, the sources with their item
    counts, the last sync and every registered repo's map version and age —
    of the whole installation, or of `project` (its folder, spaces, repos)."""
    configured = _spaces(engine, project)
    registered = engine.registry.repos if project is None else engine.registry.for_project(project)
    keys = {r.key for r in registered}
    items = await engine.events.knowledge_items()
    pages = [r for r in items if r["source"] == "confluence"
             and (project is None or r["meta"].get("space") in configured)]
    maps = {r["key"]: r for r in items if r["source"] == "repo" and (project is None or r["key"] in keys)}
    spaces: dict[str, int] = {}
    for p in pages:
        spaces[p["meta"].get("space") or "?"] = spaces.get(p["meta"].get("space") or "?", 0) + 1
    last = await engine.events.events(kind_prefix="archbot.knowledge", limit=1)
    now = utcnow()
    folder = Path(engine.settings.knowledge_dir) / (project or "")
    return {
        "dir": str(folder) if project else engine.settings.knowledge_dir,
        "rendered": (folder / "INDEX.md").is_file(),
        "sources": {"confluence": {"configured": configured, "items": len(pages), "spaces": spaces},
                    "repo": {"items": len(maps)}},
        "last_sync": {"ts": last[0]["ts"], "result": json.loads(last[0]["payload"] or "{}")}
        if last else None,
        "repos": [{
            "key": r.key,
            "project": r.project,
            "version": maps[r.key]["version"] if r.key in maps else None,
            "updated_at": maps[r.key]["updated_at"] if r.key in maps else None,
            "age_hours": round((now - datetime.fromisoformat(maps[r.key]["updated_at"]))
                               .total_seconds() / 3600, 1) if r.key in maps else None,
            "purpose": maps[r.key]["meta"].get("purpose") if r.key in maps else None,
        } for r in registered],
    }
