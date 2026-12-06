"""Read-only nightly-routine artefacts for the dashboard Monitor screen:
observer / retro reports and database backups."""

from fastapi.testclient import TestClient
from test_github_webhook import FakeEngine as _Base

from archbot.config import Settings
from archbot.server import create_app


class FakeEngine(_Base):
    async def paused(self):
        return False


def _client(tmp_path):
    reports, backups = tmp_path / "reports", tmp_path / "backups"
    reports.mkdir()
    backups.mkdir()
    (reports / "observer-20261009.md").write_text("# Factory observer\n")
    (reports / "retro-20261005.md").write_text("# Factory retro\n")
    (reports / "notes.md").write_text("x")
    (reports / "ignored.txt").write_text("x")
    (reports / "sub").mkdir()
    (reports / "sub" / "nested.md").write_text("x")
    (tmp_path / "secret.md").write_text("outside")
    (backups / "archbot-20261009-001500.db").write_bytes(b"db")
    (backups / "other.db").write_bytes(b"x")
    (backups / "notes-20261008-001500.db").write_bytes(b"db")       # another prefix: not listed
    settings = Settings(reports_dir=str(reports), backup_dir=str(backups))
    return TestClient(create_app(settings, engine=FakeEngine(str(tmp_path / "e.db"))))


def test_reports_list_and_read(tmp_path):
    with _client(tmp_path) as c:
        rows = c.get("/api/factory/reports").json()
        assert {r["name"]: r["kind"] for r in rows} == {
            "observer-20261009.md": "observer", "retro-20261005.md": "retro", "notes.md": "other"}
        assert all(r["size"] > 0 and r["mtime"] for r in rows)
        body = c.get("/api/factory/reports/file", params={"name": "retro-20261005.md"}).json()
        assert body == {"name": "retro-20261005.md", "content": "# Factory retro\n"}


def test_report_file_rejects_paths_and_non_markdown(tmp_path):
    with _client(tmp_path) as c:
        get = lambda n: c.get("/api/factory/reports/file", params={"name": n}).status_code
        assert get("../secret.md") == 400
        assert get("sub/nested.md") == 400
        assert get("..\\secret.md") == 400
        assert get("ignored.txt") == 400
        assert get("missing.md") == 404


def test_backups_list(tmp_path):
    with _client(tmp_path) as c:
        assert [b["name"] for b in c.get("/api/factory/backups").json()] == ["archbot-20261009-001500.db"]


def test_missing_dirs_are_empty(tmp_path):
    settings = Settings(reports_dir=str(tmp_path / "none"), backup_dir=str(tmp_path / "none2"))
    with TestClient(create_app(settings, engine=FakeEngine(str(tmp_path / "e.db")))) as c:
        assert c.get("/api/factory/reports").json() == []
        assert c.get("/api/factory/backups").json() == []
