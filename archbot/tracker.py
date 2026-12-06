"""Tracker abstraction.

The engine (archbot/engine/) and every other module talk to the issue tracker
ONLY through this Protocol — never to a concrete client. `JiraClient`
(jira_client.py) implements it; another tracker client can implement the same
shape without the engine changing. Structural typing (no inheritance needed):
any object with the async methods below satisfies `Tracker`.
"""

from __future__ import annotations

from typing import Protocol, Self, runtime_checkable

from .models import Comment, IssueContext, Person


@runtime_checkable
class Tracker(Protocol):
    async def __aenter__(self) -> Self: ...

    async def __aexit__(self, *exc: object) -> None: ...

    async def get_issue(self, issue_id: str) -> IssueContext: ...

    # The poller's reads: an issue's comments (with author and time) and its
    # latest change histories [{id, created, items}], oldest first.
    async def comments(self, issue_id: str) -> list[Comment]: ...

    async def changelog(self, issue_id: str) -> list[dict]: ...

    # `mention`: the person the body's `adf.MENTION` placeholder addresses.
    async def post_comment(
        self, issue_id: str, body: str, mention: Person | None = None
    ) -> str | None: ...

    async def transition(self, issue: IssueContext, status_name: str) -> bool: ...

    async def log_work(self, issue_id: str, seconds: int, comment: str) -> bool: ...

    async def set_field(self, issue_id: str, field: str, value: object) -> bool: ...

    async def search(self, jql: str, limit: int = 300) -> list[dict]: ...

    async def create_issue(self, project: str, issue_type: str, summary: str, description: str,
                           labels: list[str] | None = None, parent: str | None = None) -> str | None: ...

    async def attach(
        self, issue_id: str, url: str, title: str, subtitle: str | None = None
    ) -> str | None: ...

    # A file onto the issue as an attachment (the screenshots of a UI
    # change): its attachment id, None when nothing was sent (dry run).
    async def upload_attachment(
        self, issue_id: str, filename: str, data: bytes, content_type: str
    ) -> str | None: ...

    # An attachment the bot uploaded, removed (a revision's screenshots
    # replace the earlier ones).
    async def delete_attachment(self, attachment_id: str) -> None: ...

    async def download_file(self, url: str, max_bytes: int) -> bytes | None: ...

    async def me(self) -> str: ...
