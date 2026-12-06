"""The project scope: which file set the code in a block works in — a
project's, or the installation's own under the reserved key INSTANCE.
`with scope(key):` at the entry points (the Assistant and the Slack runs
under INSTANCE); `scoped()` answers the key in scope, and the projects'
readers (projects.py) resolve it. Imports nothing of the package: the job
store, the harness and the projects all read it."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

# The installation's own file set (instance.toml, guidance.md, agents.toml):
# its reserved key, never a project's.
INSTANCE = "instance"

_SCOPE: ContextVar[str | None] = ContextVar("archbot_project", default=None)


class ProjectScopeError(RuntimeError):
    """A project-scoped read with several projects and none in scope (the
    API answers 400: `project` is required)."""


@contextmanager
def scope(key: str | None) -> Iterator[None]:
    """Run the block (and the tasks it starts) in `key`'s file set: a
    project's key or INSTANCE."""
    token = _SCOPE.set(key)
    try:
        yield
    finally:
        _SCOPE.reset(token)


def scoped() -> str | None:
    """The key in scope: a project's, INSTANCE, or None."""
    return _SCOPE.get()
