"""Factory event store — the record every loop reads from.

"An event that is not recorded did not happen." Every signal (tracker and
GitHub webhooks, CI and deploy events, the bot's own transitions) is an
`events` row; every agent invocation is a `runs` row with its usage and the
context it was given, and its steps are `messages` of the job's conversation
(next to the human messages) — or of an Assistant thread (`assistant_threads`,
assistant.py); every finished attempt of a job is a `job_outcomes` row. Work
candidates, learnings and the replay set (the failed jobs a learned rule is
replayed against, replay.py) are the night observer's outputs;
`knowledge` holds the Confluence copy and the repo maps (knowledge.py).

The append-mostly history in the one database file (`settings.db_path`),
next to the live state of `store.JobStore` (jobs, settings, repos): its own
connection (`store.connect`), same thread+lock pattern. `backup()` copies
the whole file with SQLite's online backup API, `prune()` applies the
retention period to event payloads (personal-data hygiene: the row stays for
metrics, the raw payload goes) and `prune_messages()` to the conversations
(the rows go).
"""

from __future__ import annotations

from .conversations import ConversationsPart
from .events import EventsPart
from .knowledge_items import KnowledgeItemsPart
from .learning import LearningPart
from .runs import RunsPart
from .slack_archive import SlackArchivePart
from .upkeep import UpkeepPart

__all__ = ["NO_LIMIT", "EventStore"]

# The `limit` of a read that wants every row (`events`, `messages`).
NO_LIMIT = 10_000_000


class EventStore(EventsPart, RunsPart, ConversationsPart, LearningPart, SlackArchivePart,
                 KnowledgeItemsPart, UpkeepPart):
    """The factory event store: one object, composed of its parts."""
