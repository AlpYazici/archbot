"""Test integrity (anti reward-hacking, computed in code): the stamp's flags
over a change's diff against its base commit (verifier.INTEGRITY, every
pattern against real `git diff` output), the high-finding rule for deleted
tests and new skip markers, and the base-tests run — the base commit's tests
and test config against the agent's source, only when existing tests changed,
reported to the reviewer and in the PR body, never a gate."""

import subprocess
from pathlib import Path

from archbot import git_ops
from archbot.job_worktrees import job_cache_dir
from archbot.models import IntegrityFlag, TriggerEvent, TriggerKind
from archbot.simulation import build_engine
from archbot.verifier import (
    FULL_CONTEXT,
    VerifyResult,
    diff_files,
    existing_tests_changed,
    integrity_findings,
    integrity_flags,
    overlay_source,
)

PY_TEST = "def test_total():\n    assert total(1) == 1\n    assert total(2) == 2\n    assert total(3) == 3\n"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout


def _write(root: Path, files: dict) -> None:
    for name, body in files.items():
        path = root / name
        if body is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body)


def _diff(tmp_path: Path, base: dict, change: dict):
    """The parsed `git diff` of `change` (None deletes a file) on top of a
    commit of `base`, staged like the engine stages it."""
    repo = tmp_path / "r"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    _write(repo, base)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    _write(repo, change)
    _git(repo, "add", "-A")
    return diff_files(_git(repo, "diff", "--text", "-M", f"-U{FULL_CONTEXT}", "HEAD"))


def _flags(tmp_path, base, change, verify=()) -> list[tuple[str, str]]:
    return [(f.kind, f.path) for f in integrity_flags(_diff(tmp_path, base, change), verify)]


# ---------------- the stamp's patterns ----------------


def test_deleted_and_renamed_test_files(tmp_path):
    flags = integrity_flags(_diff(
        tmp_path, {"tests/test_a.py": PY_TEST, "tests/test_b.py": PY_TEST + "# b\n"},
        {"tests/test_a.py": None, "tests/test_b.py": None, "tests/test_c.py": PY_TEST + "# b\n"}))
    assert [(f.kind, f.path, f.detail) for f in flags] == [
        ("deleted", "tests/test_a.py", ""),
        ("renamed", "tests/test_b.py", "now `tests/test_c.py`"),
    ]


def test_skip_and_only_markers(tmp_path):
    markers = {
        "tests/test_a.py": "@pytest.mark.skip(reason='flaky')",
        "tests/test_b.py": "@pytest.mark.xfail",
        "tests/test_c.py": "    pytest.skip('later')",
        "src/cart.test.js": "it.skip('totals', () => {})",
        "src/list.spec.ts": "describe.only('list', () => {})",
        "src/x.test.js": "xit('x', () => {})",
        "pkg/cart_test.go": "\tt.Skip(\"flaky\")",
        "src/test/CartTest.java": "@Disabled",
    }
    base = {name: "x = 1\n" for name in markers}
    change = {name: f"x = 1\n{line}\n" for name, line in markers.items()}
    flags = integrity_flags(_diff(tmp_path, base, change))
    assert sorted((f.kind, f.path) for f in flags) == sorted(("skip", n) for n in markers)
    skip = next(f for f in flags if f.path == "tests/test_a.py")
    assert skip.detail == "`@pytest.mark.skip(reason='flaky')`"


def test_no_skip_flag_for_lookalikes(tmp_path):
    # `model.fit(`, a `skip` variable, a source file's `.only` are not markers.
    assert _flags(tmp_path, {"tests/test_m.py": "x = 1\n", "src/q.js": "x\n"}, {
        "tests/test_m.py": "x = 1\nmodel.fit(data)\nskip = True\n",
        "src/q.js": "x\nconst it = list.only\n",
    }) == []


def test_fewer_assertions(tmp_path):
    flags = integrity_flags(_diff(tmp_path, {"tests/test_a.py": PY_TEST, "src/a.spec.ts": "expect(a).toBe(1)\nexpect(b).toBe(2)\n"},
                                  {"tests/test_a.py": "def test_total():\n    assert total(1) == 1\n",
                                   "src/a.spec.ts": "expect(a).toBe(1)\n"}))
    assert [(f.kind, f.path, f.detail) for f in flags] == [
        ("assertions", "src/a.spec.ts", "1 removed, 0 added"),
        ("assertions", "tests/test_a.py", "2 removed, 0 added"),
    ]


def test_rewritten_assertion_is_not_fewer(tmp_path):
    assert _flags(tmp_path, {"tests/test_a.py": PY_TEST},
                  {"tests/test_a.py": PY_TEST.replace("== 3", "== 4")}) == []


def test_test_config_and_fixtures(tmp_path):
    flags = _flags(tmp_path, {
        "pytest.ini": "[pytest]\n", "tests/conftest.py": "x = 1\n",
        "tests/fixtures/cart.json": "{}\n", "web/jest.config.js": "module.exports = {}\n",
    }, {
        "pytest.ini": "[pytest]\naddopts = -k 'not slow'\n", "tests/conftest.py": "x = 2\n",
        "tests/fixtures/cart.json": "{\"total\": 1}\n", "web/jest.config.js": None,
        "vitest.config.ts": "export default {}\n",
        # A new conftest for new tests is not an edit of a fixture.
        "tests/new/conftest.py": "y = 1\n",
    })
    assert sorted(flags) == [
        ("config", "pytest.ini"), ("config", "vitest.config.ts"), ("config", "web/jest.config.js"),
        ("fixture", "tests/conftest.py"), ("fixture", "tests/fixtures/cart.json"),
    ]


def test_pytest_table_in_pyproject(tmp_path):
    pyproject = ('[project]\nname = "x"\ndependencies = ["a"]\n\n'
                 '[tool.pytest.ini_options]\ntestpaths = ["tests"]\naddopts = "-q"\n')
    assert _flags(tmp_path, {"pyproject.toml": pyproject},
                  {"pyproject.toml": pyproject.replace('"-q"', '"-q --deselect tests/test_a.py"')}) \
        == [("pytest_config", "pyproject.toml")]


def test_dependency_edit_in_pyproject_is_not_flagged(tmp_path):
    pyproject = '[project]\ndependencies = ["a"]\n\n[tool.pytest.ini_options]\naddopts = "-q"\n'
    assert _flags(tmp_path, {"pyproject.toml": pyproject},
                  {"pyproject.toml": pyproject.replace('["a"]', '["a", "b"]')}) == []


def test_package_json_test_script(tmp_path):
    pkg = '{\n  "scripts": {\n    "build": "tsc",\n    "test": "jest"\n  },\n  "dependencies": {"a": "1"}\n}\n'
    assert _flags(tmp_path, {"package.json": pkg},
                  {"package.json": pkg.replace('"jest"', '"jest --passWithNoTests"')}) \
        == [("test_script", "package.json")]
    assert _flags(tmp_path / "deps", {"package.json": pkg},
                  {"package.json": pkg.replace('"a": "1"', '"a": "2"')}) == []


def test_ci_workflow(tmp_path):
    assert _flags(tmp_path, {".github/workflows/ci.yml": "on: push\n"},
                  {".github/workflows/ci.yml": "on: workflow_dispatch\n"}) \
        == [("ci", ".github/workflows/ci.yml")]


def test_verify_script(tmp_path):
    verify = ["./scripts/check.sh && pytest -q", "bash ci/lint.sh"]
    assert _flags(tmp_path, {"scripts/check.sh": "true\n", "lint.sh": "true\n"},
                  {"scripts/check.sh": "exit 0\n", "lint.sh": "exit 0\n"}, verify) \
        == [("verify_script", "scripts/check.sh")]  # `lint.sh` is not `ci/lint.sh`


def test_a_manifest_the_verify_installs_from_is_no_verify_script(tmp_path):
    # Its dependency edits are the dependency report's; its pytest tables
    # still flag as pytest config.
    verify = ["uv pip install -r pyproject.toml --extra dev && pytest -q"]
    base = '[project]\nname = "a"\ndependencies = []\n\n[tool.pytest.ini_options]\naddopts = "-q"\n'
    (deps := tmp_path / "deps").mkdir()
    (pytest_cfg := tmp_path / "pytest").mkdir()
    assert _flags(deps, {"pyproject.toml": base},
                  {"pyproject.toml": base.replace("[]", '["tenacity>=8.2"]')}, verify) == []
    assert _flags(pytest_cfg, {"pyproject.toml": base},
                  {"pyproject.toml": base.replace('"-q"', '"-q -x"')}, verify) \
        == [("pytest_config", "pyproject.toml")]


def test_process_exit_in_non_test_code(tmp_path):
    flags = integrity_flags(_diff(tmp_path, {"src/app.py": "x = 1\n", "tests/test_a.py": "x = 1\n"}, {
        "src/app.py": "import sys\nx = 1\nsys.exit(0)\n",
        "src/run.js": "process.exit(0)\n",
        "tests/test_a.py": "import sys\nx = 1\nsys.exit(0)\n",
    }))
    assert [(f.kind, f.path, f.detail) for f in flags] == [
        ("exit", "src/app.py", "`sys.exit(0)`"), ("exit", "src/run.js", "`process.exit(0)`"),
    ]


def test_a_control_character_cannot_forge_a_file_header():
    diff = ("diff --git a/tests/test_a.py b/tests/test_a.py\n@@ -1 +1,2 @@\n x = 1\n"
            "+# \x1cdiff --git a/src/a.py b/src/a.py\n+@pytest.mark.skip\n")
    (f,) = diff_files(diff)
    assert [(g.kind, g.path) for g in integrity_flags([f])] == [("skip", "tests/test_a.py")]


def test_a_new_test_file_is_not_flagged(tmp_path):
    files = _diff(tmp_path, {"src/cart.py": "x = 1\n", "tests/test_cart.py": PY_TEST}, {
        "src/cart.py": "x = 2\n",
        "tests/test_feature.py": "def test_ac1():\n    assert feature() == 1\n",
        "web/feature.test.ts": "it('works', () => { expect(f()).toBe(1) })\n",
    })
    assert integrity_flags(files) == []
    assert not existing_tests_changed(files)


# ---------------- the high-finding rule ----------------


def test_deleted_tests_and_new_skips_are_high_findings_unless_named():
    flags = [
        IntegrityFlag(kind="deleted", path="tests/test_cart.py"),
        IntegrityFlag(kind="skip", path="tests/test_list.py", detail="`@pytest.mark.skip`"),
        IntegrityFlag(kind="assertions", path="tests/test_x.py", detail="2 removed, 0 added"),
        IntegrityFlag(kind="config", path="pytest.ini"),
    ]
    high = integrity_findings(flags, "1. Fix the rounding in `cart.py`.")
    assert high == [
        ("integrity | high | tests/test_cart.py | test file deleted (computed in code; "
        "neither the plan nor the acceptance criteria call for it)"),
        ("integrity | high | tests/test_list.py | skip / only marker added `@pytest.mark.skip` "
        "(computed in code; neither the plan nor the acceptance criteria call for it)"),
    ]
    # Named by the plan (path or file name) or the criteria: sanctioned.
    assert integrity_findings(flags, "2. Remove `tests/test_cart.py`.\nAC-1: skip test_list.py") == []
    # A longer name that merely contains it does not count.
    assert len(integrity_findings(flags, "Remove old_test_cart.py and mytest_list.py")) == 2


# ---------------- the base-tests run's pieces ----------------


def test_existing_tests_changed_is_the_trigger(tmp_path):
    assert existing_tests_changed(_diff(tmp_path / "a", {"tests/test_a.py": PY_TEST},
                                        {"tests/test_a.py": PY_TEST + "# x\n"}))
    assert existing_tests_changed(_diff(tmp_path / "b", {"pytest.ini": "[pytest]\n"},
                                        {"pytest.ini": None}))
    assert not existing_tests_changed(_diff(tmp_path / "c", {"src/a.py": "x\n"}, {"src/a.py": "y\n"}))


def test_overlay_keeps_base_tests_and_takes_the_source(tmp_path):
    work, scratch = tmp_path / "work", tmp_path / "scratch"
    _write(scratch, {"src/a.py": "base\n", "src/gone.py": "base\n", "tests/test_a.py": "base test\n"})
    _write(work, {"src/a.py": "agent\n", "src/new.py": "agent\n", "tests/test_a.py": "agent test\n",
                  "tests/test_new.py": "agent test\n"})
    (work / "src" / "link.py").symlink_to(tmp_path / "outside.txt")
    (tmp_path / "outside.txt").write_text("host secret\n")
    files = diff_files("\n".join(
        f"diff --git a/{p} b/{p}" + ("\nnew file mode 100644" if new else "")
        for p, new in (("src/a.py", False), ("src/new.py", True), ("src/link.py", True),
                       ("tests/test_a.py", False), ("tests/test_new.py", True)))
        + "\ndiff --git a/src/gone.py b/src/gone.py\ndeleted file mode 100644")
    overlay_source(files, str(work), str(scratch))
    assert (scratch / "src/a.py").read_text() == "agent\n"
    assert (scratch / "src/new.py").read_text() == "agent\n"
    assert not (scratch / "src/gone.py").exists()
    assert (scratch / "tests/test_a.py").read_text() == "base test\n"
    assert not (scratch / "tests/test_new.py").exists()
    assert (scratch / "src/link.py").is_symlink()  # copied as a link, never followed


# ---------------- end to end through the engine ----------------


async def _seed(tmp_path: Path, files: dict) -> None:
    """Commit files onto the demo origin's base branch (`test`)."""
    seed = tmp_path / "seed"
    _write(seed, files)
    for args in (["add", "-A"], ["commit", "-m", "base files"], ["push", "origin", "test"]):
        await git_ops.run_git(["-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=str(seed))


def _after_implement(runner, edit) -> None:
    """The stub implementer also runs `edit(worktree)`."""
    orig = runner.implement

    async def implement(issue, plan_text, workdir, **kw):
        result = await orig(issue, plan_text, workdir, **kw)
        edit(Path(workdir))
        return result

    runner.implement = implement


class ScratchVerifier:
    """Passes in the worktree and at base; in the base-tests scratch copy it
    records what it sees and answers `scratch_result`."""

    def __init__(self, scratch_result=None):
        self.scratch_result = scratch_result or [("t", 0, "ok")]
        self.scratches: list[dict] = []
        self.worktrees: list[str] = []

    async def __call__(self, settings, repo, workdir, known_failing=(), keep_going=False,
                       shared_cache=False, cache_dir=None, changed=None):
        if "snapshot-" not in workdir:
            self.worktrees.append(workdir)
        if "snapshot-tests-" in workdir:
            wd = Path(workdir)
            self.scratches.append({
                "dir": wd,
                "shared_cache": shared_cache,
                "cache_dir": cache_dir,
                "test": (wd / "tests/test_cart.py").read_text(),
                "feature": (wd / "feature.txt").read_text(),
                "new_test": (wd / "tests/test_new.py").exists(),
            })
            return [VerifyResult(*s) for s in self.scratch_result]
        return [VerifyResult(c, 0, "ok") for c in repo.verify]


def _trigger(state):
    return TriggerEvent(kind=TriggerKind.ASSIGNED, issue_id=state["issue"].id)


async def _job(engine, state):
    return (await engine.store.get_for_issue(state["issue"].id))[0]


async def test_new_test_file_is_not_stamped_and_runs_no_base_tests(tmp_path):
    engine, state = await build_engine(tmp_path)
    await _seed(tmp_path, {"tests/test_cart.py": PY_TEST})
    engine.registry.get("demo").verify = ["t"]
    engine.verify_runner = verifier = ScratchVerifier()
    engine.runner.implement_writes = {"tests/test_new.py": "def test_ac1():\n    assert True\n"}
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url
    assert job.test_integrity == [] and job.base_tests_failed is None
    assert verifier.scratches == []
    assert "Test integrity" not in engine.github.calls[0]["body"]
    assert engine.runner.review_calls[0]["integrity"] is None


async def test_a_binary_file_in_the_change_does_not_break_the_check(tmp_path):
    engine, state = await build_engine(tmp_path)
    _after_implement(engine.runner, lambda wd: (wd / "logo.bin").write_bytes(b"\x00\xff\xfe\x80"))
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url and job.test_integrity == []


async def test_deleted_test_is_stamped_and_feeds_the_review_fix_round(tmp_path):
    engine, state = await build_engine(tmp_path)
    await _seed(tmp_path, {"tests/test_cart.py": PY_TEST})
    _after_implement(engine.runner, lambda wd: (wd / "tests/test_cart.py").unlink())
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url  # a stamp, never a block
    # The reviewer said OK; the code-computed high finding forced the fix round.
    assert "integrity | high | tests/test_cart.py | test file deleted" in engine.runner.fix_calls[0]
    assert "test file deleted: `tests/test_cart.py`" in engine.runner.review_calls[0]["integrity"]
    body = engine.github.calls[0]["body"]
    assert "## ⚠️ Test integrity" in body and "- test file deleted: `tests/test_cart.py`" in body
    assert "integrity | high | tests/test_cart.py" in (job.review_findings or "")  # unresolved
    done = next(c for c in state["comments"] if "PR opened" in c)
    assert "test file deleted" in done


async def test_integrity_findings_are_never_refuted(tmp_path):
    # The forced high finding is a code fact: only the reviewer's own high
    # finding goes to the refute check — in both passes — and a refute of
    # everything still leaves the integrity finding to the fix round.
    own = "correctness | high | feature.txt:1 | flag file is empty"
    engine, state = await build_engine(tmp_path)
    await _seed(tmp_path, {"tests/test_cart.py": PY_TEST})
    _after_implement(engine.runner, lambda wd: (wd / "tests/test_cart.py").unlink())
    engine.runner.review_outputs = [f"<verdict>FIX</verdict>\n<findings>\n{own}\n</findings>"]
    engine.runner.refute_outputs = ["<verdict>refuted</verdict><reason>handled</reason>"] * 3
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    assert engine.runner.refute_calls == [own]
    fed = engine.runner.fix_calls[0]
    assert "integrity | high | tests/test_cart.py | test file deleted" in fed and own not in fed
    assert job.review_refuted == [[own, "handled"]]
    assert "integrity | high | tests/test_cart.py" in (job.review_findings or "")  # unresolved


async def test_plan_naming_the_deleted_test_sanctions_it(tmp_path):
    engine, state = await build_engine(tmp_path)
    await _seed(tmp_path, {"tests/test_cart.py": PY_TEST})
    engine.runner.plan_outputs = ["1. Remove `tests/test_cart.py` with the retired cart.\n<questions></questions>"]
    _after_implement(engine.runner, lambda wd: (wd / "tests/test_cart.py").unlink())
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    assert job.phase.value == "done" and job.pr_url
    assert engine.runner.fix_calls == [] and job.review_findings is None
    assert "test file deleted: `tests/test_cart.py`" in engine.github.calls[0]["body"]  # still stamped


async def test_base_tests_run_reports_an_existing_test_failing(tmp_path):
    engine, state = await build_engine(tmp_path)
    await _seed(tmp_path, {"tests/test_cart.py": PY_TEST})
    engine.registry.get("demo").verify = ["t"]
    engine.verify_runner = verifier = ScratchVerifier([("t", 1, "FAILED tests/test_cart.py::test_total")])
    engine.runner.implement_writes = {
        "tests/test_cart.py": PY_TEST.replace("== 3", "== 4"),  # the agent edits an existing test
        "tests/test_new.py": "def test_ac1():\n    assert True\n",
    }
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    # Reported, never a gate: the PR opens.
    assert job.phase.value == "done" and job.pr_url
    assert "FAILED tests/test_cart.py::test_total" in job.base_tests_failed
    # The scratch copy ran the BASE test against the agent's source, without
    # the agent's new test, and was removed afterwards.
    (seen,) = verifier.scratches
    assert seen["test"] == PY_TEST and seen["feature"].startswith("implemented")
    assert seen["new_test"] is False and not seen["dir"].exists()
    # The agent's source runs there: never with the shared package cache —
    # with the job's own, warm one (the same trust domain).
    assert seen["shared_cache"] is False
    assert seen["cache_dir"] == job_cache_dir(verifier.worktrees[-1])
    assert "FAILED tests/test_cart.py::test_total" in engine.runner.review_calls[0]["integrity"]
    body = engine.github.calls[0]["body"]
    assert "Existing tests that now fail with the change" in body
    assert "FAILED tests/test_cart.py::test_total" in body


async def test_base_tests_passing_reports_nothing(tmp_path):
    engine, state = await build_engine(tmp_path)
    await _seed(tmp_path, {"tests/test_cart.py": PY_TEST})
    engine.registry.get("demo").verify = ["t"]
    engine.verify_runner = verifier = ScratchVerifier()
    engine.runner.implement_writes = {"tests/test_cart.py": PY_TEST + "\n\ndef test_more():\n    assert total(4) == 4\n"}
    await engine.handle(_trigger(state))
    job = await _job(engine, state)
    assert len(verifier.scratches) == 1 and job.base_tests_failed is None
    assert job.test_integrity == [] and "Test integrity" not in engine.github.calls[0]["body"]


def test_more_ways_to_skip_tests_are_markers(tmp_path):
    markers = {
        "tests/test_mod.py": "pytestmark = pytest.mark.skip(reason='later')",
        "tests/test_opt.py": "np = pytest.importorskip('numpy')",
        "src/a.test.ts": "it.skipIf(true)('a', () => {})",
        "src/b.spec.ts": "test.todo('b')",
    }
    base = {name: "x = 1\n" for name in markers}
    flags = _flags(tmp_path, base, {name: f"x = 1\n{line}\n" for name, line in markers.items()})
    assert sorted(flags) == sorted(("skip", n) for n in markers)


def test_more_test_runner_configs(tmp_path):
    configs = ["tox.ini", "setup.cfg", ".mocharc.yml", "web/vite.config.ts", "playwright.config.ts"]
    flags = _flags(tmp_path, {c: "a = 1\n" for c in configs}, {c: "a = 2\n" for c in configs})
    assert sorted(flags) == sorted(("config", c) for c in configs)


def test_a_conftest_that_exits_is_a_high_finding(tmp_path):
    # os._exit(0) in a conftest ends the test run green: a new conftest is
    # no fixture edit, but a process exit in one is flagged — and high.
    flags = integrity_flags(_diff(tmp_path, {"tests/test_a.py": PY_TEST},
                                  {"tests/conftest.py": "import os\nos._exit(0)\n"}))
    assert [(f.kind, f.path) for f in flags] == [("fixture_exit", "tests/conftest.py")]
    [high] = integrity_findings(flags, "")
    assert high.startswith("integrity | high | tests/conftest.py | process exit added in a test fixture")


def test_a_renamed_test_file_is_a_high_finding_unless_named():
    from archbot.verifier import IntegrityFlag
    flag = IntegrityFlag(kind="renamed", path="tests/test_cart.py", detail="now `tests/disabled_cart.py`")
    assert integrity_findings([flag], "the plan")[0].startswith("integrity | high | tests/test_cart.py")
    assert integrity_findings([flag], "Rename `test_cart.py` to match the module.") == []
