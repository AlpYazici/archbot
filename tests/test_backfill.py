"""Metrics baseline backfill: PR history becomes the same event shapes the
webhook writes, with real timestamps and origins, idempotently; metrics
read it like live data."""

from datetime import UTC, datetime, timedelta

from archbot.backfill import record_prs
from archbot.eventstore import EventStore
from archbot.instance import OriginsProfile
from archbot.metrics import compute

NOW = datetime.now(UTC)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


PRS = [
    {"number": 1, "url": "https://github.com/o/r/pull/1", "title": "a", "headRefName": "feature/a",
     "author": {"login": "alice"}, "additions": 1500, "deletions": 10, "isDraft": False,
     "createdAt": _iso(NOW - timedelta(days=3)), "mergedAt": _iso(NOW - timedelta(days=2)),
     "closedAt": _iso(NOW - timedelta(days=2)), "reviews": []},
    {"number": 2, "url": "https://github.com/o/r/pull/2", "title": "b", "headRefName": "arch-bot/X-1",
     "author": {"login": "bot"}, "additions": 20, "deletions": 5, "isDraft": False,
     "createdAt": _iso(NOW - timedelta(days=5)), "mergedAt": _iso(NOW - timedelta(days=4)),
     "closedAt": _iso(NOW - timedelta(days=4)),
     "reviews": [{"state": "APPROVED", "author": {"login": "bob"},
                  "submittedAt": _iso(NOW - timedelta(days=4, hours=2))}],
     # the opening push, then a human commit on the bot's branch
     "commits": [{"oid": "c1", "committedDate": _iso(NOW - timedelta(days=5, hours=1)),
                  "authors": [{"login": "bot"}]},
                 {"oid": "c2", "committedDate": _iso(NOW - timedelta(days=4, hours=12)),
                  "authors": [{"login": "carol"}]}]},
]


async def test_backfill_is_idempotent_and_feeds_metrics(tmp_path):
    es = EventStore(str(tmp_path / "e.db"))
    n1 = await record_prs(es, "o/r", PRS, OriginsProfile(), "arch-bot/")
    n2 = await record_prs(es, "o/r", PRS, OriginsProfile(), "arch-bot/")
    assert n1 == 6 and n2 == 0
    opened = await es.events(kind_prefix="github.pull_request.opened")
    assert {e["origin"] for e in opened} == {"human", "agent"}
    pushes = await es.events(kind_prefix="github.pull_request.synchronize")
    assert [e["delivery_id"] for e in pushes] == ["backfill:o/r#2:commit:c2"]
    report = await compute(es, days=30)
    by_key = {m.key: m for m in report.metrics}
    assert by_key["human_correction"].value == 1.0 and by_key["rework_rate"].value == 1.0
    assert by_key["merge_rate"].by_origin == {"agent": 1.0, "human": 1.0}
    lead = next(m for m in report.metrics if m.sample and "lead" in m.title.lower())
    assert lead.value is not None
    assert any(m.value for m in report.metrics if "size" in m.title.lower() or "unreviewed" in m.title.lower())
    assert by_key
