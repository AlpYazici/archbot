"""Suite-wide guard: no test may touch the real state directory. Settings
built without explicit paths would default to ~/.archbot/*; point the
env defaults at a per-session temp dir instead, before the test modules are
imported."""

import faulthandler
import resource
import shutil
import tempfile
from pathlib import Path

import pytest

from archbot import runtimes

# Every test builds its own engine and stores on a fresh SQLite file and none
# closes them, so the suite holds ~1,000 database files open by the end — over
# the 1,024 soft limit of a container. The service itself does not grow (one
# set of connections for its lifetime); raise the soft limit to the hard one.
_soft, _hard = resource.getrlimit(resource.RLIMIT_NOFILE)
_want = 65536 if _hard == resource.RLIM_INFINITY else min(65536, _hard)
if _soft < _want:
    resource.setrlimit(resource.RLIMIT_NOFILE, (_want, _hard))

# The environment patch and the temp dir of the run (pytest_configure).
_STATE = pytest.StashKey[tuple]()


@pytest.fixture(autouse=True)
def _hang_watchdog():
    """A test still running after five minutes dumps every thread and ends
    the run, instead of holding CI until the job's timeout (a rare hang in a
    TestClient teardown has been seen there)."""
    faulthandler.dump_traceback_later(300, exit=True)
    yield
    faulthandler.cancel_dump_traceback_later()


def pytest_configure(config):
    """Before collection, so a test module's import-time code is covered too."""
    base = Path(tempfile.mkdtemp(prefix="archbot-state-"))
    mp = pytest.MonkeyPatch()
    for key, name in (
        ("ARCHBOT_DB_PATH", "archbot.db"),
        ("ARCHBOT_BACKUP_DIR", "backups"),
        ("ARCHBOT_REPORTS_DIR", "reports"),
        ("ARCHBOT_WORKSPACES_ROOT", "ws"),
        ("ARCHBOT_AGENT_HOME_ROOT", "agent-home"),
        ("ARCHBOT_KNOWLEDGE_DIR", "knowledge"),
        ("ARCHBOT_ASSISTANT_DIR", "assistant"),
    ):
        mp.setenv(key, str(base / name))
    # No app started by a test polls Jira / GitHub; poller tests opt in.
    mp.setenv("ARCHBOT_POLL_SECONDS", "0")
    # The service image sets the UI dir and a deployment may set a profile / instance
    # dir or the agent runtime; tests run on the package default. An API token / URL from a sops
    # shell must not leak in either. Nor an API key of a runtime: it would be a pool account.
    for key in ("ARCHBOT_PROFILE_DIR", "ARCHBOT_INSTANCE_DIR", "ARCHBOT_UI_DIR", "ARCHBOT_POOL_DIR",
                "ARCHBOT_AGENT_RUNTIME", "ARCHBOT_API_TOKEN", "ARCHBOT_URL",
                *runtimes.CLAUDE.label_vars("api-key").values(),
                *runtimes.OPENAI.label_vars("openai").values()):
        mp.delenv(key, raising=False)
    config.stash[_STATE] = (mp, base)


def pytest_unconfigure(config):
    mp, base = config.stash[_STATE]
    mp.undo()
    shutil.rmtree(base, ignore_errors=True)
