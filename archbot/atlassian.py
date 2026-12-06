"""What the two Atlassian Cloud clients share: `jira_client.JiraClient` and
`confluence_client.ConfluenceClient` talk to the same site
(`settings.jira_base_url`) with the same credential (Basic auth: bot email +
API token, both from the environment), and their writes are dry-run gated
alike.
"""

from __future__ import annotations

import logging
from typing import Self

import httpx

from .config import Settings, get_settings


class AtlassianClient:
    """The HTTP client's lifecycle (`async with`; a client passed in stays
    the caller's to close) and the dry-run guard of every write."""

    def __init__(self, settings: Settings | None = None, client: httpx.AsyncClient | None = None):
        self.settings = settings or get_settings()
        self._client = client
        self._owns_client = client is None

    async def __aenter__(self) -> Self:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.settings.jira_base_url,
                timeout=httpx.Timeout(30.0),
                auth=(self.settings.require_jira_bot_email(), self.settings.require_jira_token()),
                headers={"Accept": "application/json", "Content-Type": "application/json"},
            )
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()

    def _writes_enabled(self, what: str, detail: str) -> bool:
        if self.settings.dry_run:
            # Under the client's own logger (archbot.jira_client, ...).
            logging.getLogger(type(self).__module__).info("[dry_run] skipping %s: %s",
                                                          what, detail)
            return False
        return True
