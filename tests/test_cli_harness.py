"""`archbot harness ls|show|edit|history|diff|rollback` end to end against
the real harness API: revisions authored `cli`, `$EDITOR` round trips on a
temp copy (a fake editor script), a rejected copy re-opened or kept, exit
codes, `--json`."""

import json
import re
import shlex
import sys
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_cli_client import TOKEN, _bridge
from typer.testing import CliRunner

from archbot import cli, client

runner = CliRunner()

# A fake $EDITOR: runs one of the scripted edits on the file it is given and
# counts its calls (`<tmp>/editor.n`).
_EDITOR = '''import pathlib, sys
f, n = pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[0]).with_name("editor.n")
calls = int(n.read_text()) if n.exists() else 0
n.write_text(str(calls + 1))
mode = sys.argv[1].split(",")[min(calls, len(sys.argv[1].split(",")) - 1)]
saved = pathlib.Path(sys.argv[0]).with_name("original")
if calls == 0:
    saved.write_text(f.read_text())
if mode == "append":
    f.write_text(saved.read_text() + "Run the tests first.\\n")
elif mode == "comment":
    f.write_text(saved.read_text() + "# tuned\\n")
elif mode == "bad":
    f.write_text('[agents.reviewer]\\nskills = ["nope"]\\n')
elif mode == "fail":
    f.write_text("half done\\n")
    sys.exit(3)
'''


@pytest.fixture
def api(tmp_path, monkeypatch):
    from test_harness import _app

    _, app = _app(tmp_path)
    temp = tmp_path / "tmp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    monkeypatch.setenv("ARCHBOT_API_TOKEN", TOKEN)
    real = client.Client
    with TestClient(app) as tc:
        monkeypatch.setattr(client, "Client", lambda: real(transport=_bridge(tc)))
        yield tc, temp


def _editor(tmp_path, monkeypatch, modes: str) -> None:
    script = tmp_path / "editor.py"
    script.write_text(_EDITOR)
    monkeypatch.setenv("EDITOR", f"{shlex.quote(sys.executable)} {shlex.quote(str(script))} {modes}")


def _run(*args, input=None):
    r = runner.invoke(cli.app, ["harness", *args], input=input)
    assert TOKEN not in r.output and TOKEN not in (r.stderr or "")
    return r


def test_read_commands_text_and_json(api):
    r = _run("ls")
    assert r.exit_code == 0 and r.stdout.startswith("harness rev 1\nPATH")
    assert "guidance.md" in r.stdout and "rules/migrations.md" in r.stdout
    assert "profile.toml" in r.stdout and "pool.toml" not in r.stdout   # the project's files
    data = json.loads(_run("ls", "--json").stdout)
    assert data["rev"] == 1 and {"path": "agents.toml", "kind": "config"}.items() <= data["files"][0].items()
    guidance = _run("show", "guidance.md")
    tc, _ = api
    content = tc.get("/api/factory/harness/file", params={"path": "harness/guidance.md"}).json()["content"]
    assert guidance.stdout == content.removesuffix("\n") + "\n"
    assert _run("show", "harness/guidance.md", "--json").stdout == _run("show", "guidance.md", "--json").stdout
    assert json.loads(_run("show", "guidance.md", "--json").stdout) == {
        "path": "guidance.md", "rev": 1, "content": content}
    missing = _run("show", "rules/nope.md")
    assert missing.exit_code == 1 and "404 no harness/rules/nope.md in harness revision 1" in missing.stderr
    assert _run("ls", "--rev", "9").exit_code == 1
    assert _run("diff", "1").stdout.strip() == "no differences between rev 1 and rev 1"


def test_edit_round_trip_then_history_diff_and_rollback(api, tmp_path, monkeypatch):
    _, temp = api
    _editor(tmp_path, monkeypatch, "append")
    r = _run("edit", "rules/tests.md", "--reason", "a tests rule")      # a new file
    assert r.exit_code == 0, r.output
    assert r.stdout.strip() == "harness rev 3: rules/tests.md"   # rev 2: the instance
    assert _run("show", "rules/tests.md").stdout == "Run the tests first.\n"
    assert list(temp.iterdir()) == []                                  # the temp copy is gone

    (tmp_path / "editor.n").unlink()
    r = _run("edit", "guidance.md", input="tighten the guidance\n")    # reason asked for
    assert r.exit_code == 0, r.output
    assert "harness rev 4: guidance.md" in r.stdout
    assert _run("show", "guidance.md").stdout.endswith("Run the tests first.\n")

    history = json.loads(_run("history", "--json").stdout)
    assert [(h["rev"], h["author"], h["reason"], h["changed"]) for h in history[:2]] == [
        (4, "cli", "tighten the guidance", ["guidance.md"]),
        (3, "cli", "a tests rule", ["rules/tests.md"])]
    text = _run("history", "--limit", "1").stdout.splitlines()
    assert text[0].split() == ["REV", "WHEN", "AUTHOR", "REASON", "CHANGED"] and len(text) == 2
    assert text[1].split()[0] == "4" and "tighten the guidance" in text[1]

    assert "rules/tests.md" not in _run("ls", "--rev", "1").stdout
    assert _run("show", "rules/tests.md", "--rev", "1").exit_code == 1
    diff = _run("diff", "1", "3").stdout
    assert diff.startswith("== rules/tests.md (added) ==") and "+Run the tests first." in diff
    assert [f["path"] for f in json.loads(_run("diff", "1", "--json").stdout)["files"]] == [
        "guidance.md", "rules/tests.md"]                                 # to the active rev

    assert _run("rollback", "1").exit_code == 2                         # a reason is required
    r = _run("rollback", "1", "--reason", "back to the seed")
    assert r.exit_code == 0 and r.stdout.strip() == "harness rev 5: rollback to rev 1"
    assert _run("rollback", "1", "--reason", "again").stdout.strip() == (
        "no change: rev 1 matches the active harness (rev 5)")
    assert json.loads(_run("history", "--json").stdout)[0]["author"] == "cli"


def test_edit_without_a_change_saves_nothing(api, tmp_path, monkeypatch):
    _, temp = api
    _editor(tmp_path, monkeypatch, "keep")
    r = _run("edit", "guidance.md", "--reason", "x")
    assert r.exit_code == 0 and r.stdout.strip() == "no change"
    assert list(temp.iterdir()) == []
    assert json.loads(_run("history", "--json").stdout)[0]["rev"] == 1


def _kept(stderr: str) -> Path:
    return Path(re.search(r"your copy is kept in (\S+)", stderr).group(1))


def test_a_rejected_edit_is_shown_and_kept(api, tmp_path, monkeypatch):
    _editor(tmp_path, monkeypatch, "bad")
    r = _run("edit", "agents.toml", "--reason", "x", input="n\n")
    assert r.exit_code == 1
    assert "error: 400 agents.toml: [agents.reviewer] skills names unknown skill 'nope'" in r.stderr
    assert "edit again?" in r.stdout
    kept = _kept(r.stderr)
    assert kept.read_text() == '[agents.reviewer]\nskills = ["nope"]\n'
    assert json.loads(_run("history", "--json").stdout)[0]["rev"] == 1   # nothing saved


def test_a_rejected_edit_can_be_edited_again(api, tmp_path, monkeypatch):
    _, temp = api
    _editor(tmp_path, monkeypatch, "bad,comment")
    r = _run("edit", "agents.toml", "--reason", "tune the roles", input="y\n")
    assert r.exit_code == 0, r.output
    assert "error: 400" in r.stderr and r.stdout.strip().endswith("harness rev 3: agents.toml")
    assert (tmp_path / "editor.n").read_text() == "2" and list(temp.iterdir()) == []


def test_a_conflicting_edit_is_refused_and_kept(api, tmp_path, monkeypatch):
    tc, _ = api
    _editor(tmp_path, monkeypatch, "comment")
    real = client.harness_put

    def racing(c, path, content, reason, base_rev=None):   # someone else saves first
        tc.put("/api/factory/harness/file", json={"path": path, "content": "theirs\n", "reason": "x"})
        return real(c, path, content, reason, base_rev)
    monkeypatch.setattr(client, "harness_put", racing)
    r = _run("edit", "guidance.md", "--reason", "mine")
    assert r.exit_code == 1 and "error: 409 guidance.md changed in revision" in r.stderr
    assert "# tuned" in _kept(r.stderr).read_text()
    assert _run("show", "guidance.md").stdout == "theirs\n"


def test_a_failing_editor_keeps_the_copy(api, tmp_path, monkeypatch):
    _editor(tmp_path, monkeypatch, "fail")
    r = _run("edit", "guidance.md", "--reason", "x")
    assert r.exit_code == 1 and "error: the editor exited with 3" in r.stderr
    assert _kept(r.stderr).read_text() == "half done\n"
