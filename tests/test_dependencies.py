"""Dependency changes (supply chain, computed in code): the direct
dependencies a change adds or re-specifies in its manifests and the lockfiles
it changes without their manifest, over the same diff as the test-integrity
stamp (verifier.dependency_changes) — stamped on the PR, given to the reviewer
as facts and recorded as an event; never a gate, never a finding by itself."""

import json

from archbot.models import DependencyChange
from archbot.simulation import build_engine
from archbot.system_prompts import system_review_diff
from archbot.verifier import dependency_changes, dependency_line
from tests.test_integrity import _diff, _job, _seed, _trigger


def _changes(tmp_path, base, change) -> list[tuple]:
    return [(d.kind, d.path, d.name, d.spec, d.old)
            for d in dependency_changes(_diff(tmp_path, base, change))]


def _pkg(**sections) -> str:
    return json.dumps({"name": "app", "scripts": {"build": "tsc"}, **sections}, indent=2) + "\n"


# ---------------- the manifests ----------------


def test_package_json_every_dependency_section(tmp_path):
    base = {"package.json": _pkg(dependencies={"react": "^18.0.0", "lodash": "^4.17.21"})}
    change = {"package.json": _pkg(
        dependencies={"react": "^18.3.0", "left-pad": "^1.3.0"},  # lodash removed
        devDependencies={"jest": "29.7.0"}, peerDependencies={"vue": "3"},
        optionalDependencies={"fsevents": "*"})}
    assert _changes(tmp_path, base, change) == [
        ("changed", "package.json", "react", "^18.3.0", "^18.0.0"),
        ("added", "package.json", "left-pad", "^1.3.0", ""),
        ("added", "package.json", "jest", "29.7.0", ""),
        ("added", "package.json", "vue", "3", ""),
        ("added", "package.json", "fsevents", "*", ""),
        ("removed", "package.json", "lodash", "^4.17.21", ""),
    ]


def test_package_json_without_dependency_edits_reports_nothing(tmp_path):
    base = {"web/package.json": _pkg(dependencies={"react": "^18.0.0"})}
    change = {"web/package.json": _pkg(dependencies={"react": "^18.0.0"}).replace("tsc", "tsc -b")}
    assert _changes(tmp_path, base, change) == []


def test_pyproject_project_optional_and_groups(tmp_path):
    base = {"pyproject.toml": '[project]\nname = "app"\ndependencies = ["httpx>=0.27"]\n'}
    change = {"pyproject.toml": (
        '[project]\nname = "app"\ndependencies = ["httpx>=0.28", "Typing_Extensions"]\n\n'
        '[project.optional-dependencies]\ncli = ["rich[jupyter]>=13 ; python_version >= \'3.11\'"]\n\n'
        '[dependency-groups]\ndev = ["pytest>=8", {include-group = "lint"}]\nlint = ["ruff"]\n\n'
        '[tool.pytest.ini_options]\naddopts = "-q"\n')}
    assert _changes(tmp_path, base, change) == [
        ("changed", "pyproject.toml", "httpx", ">=0.28", ">=0.27"),
        ("added", "pyproject.toml", "typing-extensions", "", ""),
        ("added", "pyproject.toml", "rich", "[jupyter]>=13 ; python_version >= '3.11'", ""),
        ("added", "pyproject.toml", "pytest", ">=8", ""),
        ("added", "pyproject.toml", "ruff", "", ""),
    ]


def test_requirements_files(tmp_path):
    base = {"requirements.txt": "flask==3.0.0\n"}
    change = {
        "requirements.txt": "# web\nflask==3.0.3  # pinned\n-r requirements-dev.txt\n",
        "requirements-dev.txt": (
            "--index-url https://pypi.org/simple\nreqeusts==2.32.3 \\\n"
            "    --hash=sha256:abc\n-e .\nhttps://example.com/pkg.whl\n\n"
            "colorama ; sys_platform == 'win32'\n"),
        "docs/notes.txt": "requests\n",  # not a manifest
    }
    assert _changes(tmp_path, base, change) == [
        ("added", "requirements-dev.txt", "reqeusts", "==2.32.3", ""),
        ("added", "requirements-dev.txt", "colorama", "; sys_platform == 'win32'", ""),
        ("changed", "requirements.txt", "flask", "==3.0.3", "==3.0.0"),
    ]


def test_go_mod_direct_requirements(tmp_path):
    base = {"go.mod": "module example.com/app\n\ngo 1.22\n\nrequire example.com/lib v1.0.0\n",
            "go.sum": "example.com/lib v1.0.0 h1:x=\n"}
    change = {
        "go.mod": ("module example.com/app\n\ngo 1.22\n\nrequire example.com/lib v1.1.0\n\n"
                   "require (\n\texample.com/new v0.2.0\n\texample.com/dep v0.1.0 // indirect\n)\n\n"
                   "replace example.com/lib => ../lib\n"),
        "go.sum": "example.com/lib v1.1.0 h1:y=\n",
    }
    assert _changes(tmp_path, base, change) == [
        ("changed", "go.mod", "example.com/lib", "v1.1.0", "v1.0.0"),
        ("added", "go.mod", "example.com/new", "v0.2.0", ""),
        ("added", "go.mod", "example.com/lib (replace)", "=> ../lib", ""),   # where it comes from
    ]


def test_forced_versions_and_other_sources(tmp_path):
    # npm overrides / yarn resolutions, poetry's dependencies and groups,
    # uv's sources and a requirements/ directory: where a package comes
    # from changes as much as which one.
    base = {"package.json": _pkg(dependencies={"react": "^18.0.0"}),
            "pyproject.toml": '[project]\nname = "app"\n',
            "requirements/base.txt": "flask==3.0.0\n"}
    change = {
        "package.json": _pkg(dependencies={"react": "^18.0.0"}, overrides={"minimist": "1.2.8",
                             "webpack": {"terser": "5.0.0"}}, resolutions={"**/lodash": "4.17.21"}),
        "pyproject.toml": ('[project]\nname = "app"\n\n[tool.poetry.dependencies]\npython = "^3.11"\n'
                           'httpx = "^0.27"\nlocal = { path = "../local" }\n\n'
                           '[tool.poetry.group.dev.dependencies]\npytest = "^8"\n\n'
                           '[tool.uv.sources]\nmylib = { git = "https://example.com/mylib.git" }\n'),
        "requirements/base.txt": "flask==3.0.3\n",
    }
    assert sorted(_changes(tmp_path, base, change)) == sorted([
        ("added", "package.json", "minimist (override)", "1.2.8", ""),
        ("added", "package.json", "webpack > terser (override)", "5.0.0", ""),
        ("added", "package.json", "**/lodash (resolution)", "4.17.21", ""),
        ("added", "pyproject.toml", "httpx", "^0.27", ""),
        ("added", "pyproject.toml", "local", "path=../local", ""),
        ("added", "pyproject.toml", "pytest", "^8", ""),
        ("added", "pyproject.toml", "mylib (source)", "git=https://example.com/mylib.git", ""),
        ("changed", "requirements/base.txt", "flask", "==3.0.3", "==3.0.0"),
    ])


def test_lockfile_changed_without_its_manifest(tmp_path):
    base = {"uv.lock": "a\n", "web/package.json": _pkg(), "web/yarn.lock": "a\n",
            "package.json": _pkg(), "pnpm-lock.yaml": "a\n", "packages/ui/package.json": _pkg(),
            "svc/go.sum": "a\n"}
    change = {
        "uv.lock": "b\n",                        # no pyproject.toml changed
        "web/yarn.lock": "b\n", "package.json": _pkg(private=True),  # a manifest above it
        "pnpm-lock.yaml": "b\n", "packages/ui/package.json": _pkg(private=True),  # workspace
        "svc/go.sum": None,                      # deleted: not reported
    }
    assert _changes(tmp_path, base, change) == [
        ("lockfile", "uv.lock", "", "", ""),
        ("lockfile", "web/yarn.lock", "", "", ""),
    ]


def test_a_new_manifest_and_an_unparseable_one(tmp_path):
    base = {"pyproject.toml": "[project]\nname = 'x'\n"}
    change = {"pyproject.toml": "[project\nbroken", "svc/package.json": _pkg(dependencies={"zod": "3"})}
    assert _changes(tmp_path, base, change) == [("added", "svc/package.json", "zod", "3", "")]


def test_dependency_line():
    assert dependency_line(DependencyChange(kind="added", path="package.json", name="left-pad",
                                            spec="^1.3.0")) == \
        "new dependency: `left-pad@^1.3.0` (`package.json`)"
    assert dependency_line(DependencyChange(kind="added", path="requirements.txt",
                                            name="numpy")) == \
        "new dependency: `numpy` (`requirements.txt`)"
    assert dependency_line(DependencyChange(kind="changed", path="go.mod", name="example.com/lib",
                                            spec="v1.1.0", old="v1.0.0")) == \
        "dependency version changed: `example.com/lib@v1.0.0` → `example.com/lib@v1.1.0` (`go.mod`)"
    assert dependency_line(DependencyChange(kind="lockfile", path="uv.lock")) == \
        "lockfile changed without its manifest: `uv.lock`"


def test_the_reviewer_is_told_what_to_do_with_them():
    assert "Dependency changes in the <test_integrity> block" in system_review_diff("English")
    assert "look-alike package names" in system_review_diff("English")


# ---------------- end to end through the engine ----------------


async def test_new_dependency_is_stamped_given_to_the_reviewer_and_recorded(tmp_path):
    engine, state = await build_engine(tmp_path)
    await _seed(tmp_path, {"package.json": _pkg(dependencies={"react": "^18.0.0"})})
    engine.runner.implement_writes = {
        "package.json": _pkg(dependencies={"react": "^18.0.0", "left-pad": "^1.3.0"}),
    }
    # One review fix round: the second verified state has the same changes.
    engine.runner.review_outputs = [
        "<verdict>FIX</verdict>\n<findings>\ncorrectness | medium | feature.txt:1 | typo\n</findings>"]
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url  # never a gate
    line = "new dependency: `left-pad@^1.3.0` (`package.json`)"
    assert [dependency_line(d) for d in job.dependency_changes] == [line]
    assert len(engine.runner.fix_calls) == 1 and len(engine.runner.review_calls) == 2
    assert all(line in call["integrity"] for call in engine.runner.review_calls)
    # A fact, not a finding: nothing of it is fed to a fix turn or refuted.
    assert all("left-pad" not in fed for fed in engine.runner.fix_calls)
    assert engine.runner.refute_calls == []
    body = engine.github.calls[0]["body"]
    assert "## 📦 Dependency changes" in body and f"- {line}" in body
    assert "Test integrity" not in body
    events = [e for e in await engine.events.events() if e["kind"] == "security.dependency_changes"]
    assert len(events) == 1 and events[0]["job_id"] == job.id  # once per job and set
    assert "left-pad" in str(events[0]["payload"])


async def test_no_dependency_change_no_section_no_event(tmp_path):
    engine, state = await build_engine(tmp_path)
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    assert job.pr_url and job.dependency_changes == []
    assert "Dependency changes" not in engine.github.calls[0]["body"]
    assert not [e for e in await engine.events.events() if e["kind"] == "security.dependency_changes"]
