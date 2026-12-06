import hashlib
import hmac
import time
from datetime import UTC

from archbot.jira_webhook import parse_event, timestamp_fresh
from archbot.models import TriggerKind
from archbot.webhooks import verify_signature


def _issue(issue_key: str, issue_type: str = "Sub-task") -> dict:
    return {"id": "10001", "key": issue_key, "fields": {"issuetype": {"name": issue_type}}}


def _assignee_updated(issue_key: str, to: str | None, issue_type: str = "Sub-task") -> dict:
    return {
        "webhookEvent": "jira:issue_updated",
        "issue": _issue(issue_key, issue_type),
        "changelog": {
            "id": "cl_1",
            "items": [{"field": "assignee", "from": None, "fromString": None, "to": to, "toString": "Bot"}],
        },
    }


def _issue_created(issue_key: str, assignee_id: str | None, issue_type: str = "Sub-task") -> dict:
    fields = {"issuetype": {"name": issue_type}}
    if assignee_id is not None:
        fields["assignee"] = {"accountId": assignee_id}
    return {"webhookEvent": "jira:issue_created", "issue": {"id": "10001", "key": issue_key, "fields": fields}}


def _comment_created(issue_key: str, body, author_id: str, comment_id: str = "c1") -> dict:
    return {
        "webhookEvent": "comment_created",
        "issue": {"id": "10001", "key": issue_key},
        "comment": {"id": comment_id, "body": body, "author": {"accountId": author_id}},
    }


# ---------------- signature ----------------


def test_verify_signature_ok():
    secret = "shh"
    body = b'{"a":1}'
    sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    assert verify_signature(body, sig, secret) is True


def test_verify_signature_bad():
    assert verify_signature(b"{}", "sha256=deadbeef", "shh") is False


def test_verify_signature_missing_prefix_rejected():
    secret = "shh"
    body = b"{}"
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    assert verify_signature(body, digest, secret) is False  # no "sha256=" prefix


def test_verify_signature_with_non_ascii_is_a_mismatch_not_an_error():
    assert verify_signature(b"{}", "sha256=\u00e9\u00e9", "shh") is False


def test_verify_signature_missing_header_rejected():
    assert verify_signature(b"{}", None, "shh") is False


# ---------------- replay / timestamp ----------------


def test_timestamp_fresh():
    assert timestamp_fresh({"timestamp": int(time.time() * 1000)}) is True
    assert timestamp_fresh({"timestamp": int((time.time() - 3600) * 1000)}) is False
    assert timestamp_fresh({}) is True  # no timestamp field -> HMAC + dedup are the guard


# ---------------- assignment trigger (jira:issue_updated) ----------------


def test_parse_assignee_changed_to_bot_triggers():
    payload = _assignee_updated("ACME-1", to="bot_1")
    ev = parse_event(payload, bot_account_id="bot_1")
    assert ev and ev.kind == TriggerKind.ASSIGNED and ev.issue_id == "10001"


def test_parse_assignee_changed_to_other_user_ignored():
    payload = _assignee_updated("ACME-1", to="human_2")
    assert parse_event(payload, bot_account_id="bot_1") is None


def test_parse_the_bot_taken_off_a_sub_task_is_unassigned():
    payload = _assignee_updated("ACME-1", to="human_2")
    payload["changelog"]["items"][0]["from"] = "bot_1"
    ev = parse_event(payload, bot_account_id="bot_1")
    assert ev and ev.kind == TriggerKind.UNASSIGNED and ev.issue_id == "10001"
    payload["changelog"]["items"][0]["to"] = None                  # left unassigned
    assert parse_event(payload, bot_account_id="bot_1").kind == TriggerKind.UNASSIGNED
    payload["issue"]["fields"]["issuetype"]["name"] = "Story"
    assert parse_event(payload, bot_account_id="bot_1") is None


def test_parse_a_sub_task_a_person_closed_is_closed():
    payload = {"webhookEvent": "jira:issue_updated", "user": {"accountId": "human_2"},
               "issue": {"id": "10001", "key": "ACME-1", "fields": {
                   "issuetype": {"name": "Sub-task"},
                   "status": {"name": "Cancelled", "statusCategory": {"key": "done"}}}},
               "changelog": {"items": [{"field": "status", "from": "3", "to": "6"}]}}
    assert parse_event(payload, bot_account_id="bot_1").kind == TriggerKind.CLOSED
    payload["user"] = {"accountId": "bot_1"}                       # the bot's own move
    assert parse_event(payload, bot_account_id="bot_1") is None
    payload["user"] = {"accountId": "human_2"}
    payload["issue"]["fields"]["status"]["statusCategory"]["key"] = "indeterminate"
    assert parse_event(payload, bot_account_id="bot_1") is None   # still open


def test_parse_assignee_changed_by_anyone_still_triggers():
    # Whoever performs the reassignment doesn't matter — only the resulting
    # assignee does.
    payload = _assignee_updated("ACME-1", to="bot_1")
    payload["user"] = {"accountId": "human_other"}
    ev = parse_event(payload, bot_account_id="bot_1")
    assert ev and ev.kind == TriggerKind.ASSIGNED


def test_parse_assignee_change_on_non_subtask_ignored():
    payload = _assignee_updated("ACME-1", to="bot_1", issue_type="Story")
    assert parse_event(payload, bot_account_id="bot_1") is None


def test_parse_issue_updated_without_assignee_change_ignored():
    payload = {
        "webhookEvent": "jira:issue_updated",
        "issue": _issue("ACME-1"),
        "changelog": {"id": "cl_1", "items": [{"field": "summary", "fromString": "a", "toString": "b"}]},
    }
    assert parse_event(payload, bot_account_id="bot_1") is None


def test_parse_issue_updated_missing_issue_is_safe():
    payload = {"webhookEvent": "jira:issue_updated", "changelog": {"items": []}}
    assert parse_event(payload, bot_account_id="bot_1") is None


def test_parse_assignee_changed_bot_id_unknown_skipped():
    payload = _assignee_updated("ACME-1", to="bot_1")
    assert parse_event(payload, bot_account_id=None) is None


# ---------------- assignment trigger (jira:issue_created) ----------------


def test_parse_issue_created_assigned_to_bot_triggers():
    payload = _issue_created("ACME-2", assignee_id="bot_1")
    ev = parse_event(payload, bot_account_id="bot_1")
    assert ev and ev.kind == TriggerKind.ASSIGNED and ev.issue_id == "10001"


def test_parse_issue_created_assigned_to_other_user_ignored():
    payload = _issue_created("ACME-2", assignee_id="human_2")
    assert parse_event(payload, bot_account_id="bot_1") is None


def test_parse_issue_created_unassigned_ignored():
    payload = _issue_created("ACME-2", assignee_id=None)
    assert parse_event(payload, bot_account_id="bot_1") is None


def test_parse_issue_created_on_non_subtask_ignored():
    payload = _issue_created("ACME-2", assignee_id="bot_1", issue_type="Story")
    assert parse_event(payload, bot_account_id="bot_1") is None


def test_parse_issue_created_bot_id_unknown_skipped():
    payload = _issue_created("ACME-2", assignee_id="bot_1")
    assert parse_event(payload, bot_account_id=None) is None


def test_parse_issue_created_missing_issue_is_safe():
    assert parse_event({"webhookEvent": "jira:issue_created"}, bot_account_id="bot_1") is None


# ---------------- comment trigger (comment_created) ----------------


def test_parse_comment_ignores_bot_own_comment():
    payload = _comment_created("ACME-1", "done", author_id="bot_1")
    assert parse_event(payload, bot_account_id="bot_1") is None


def test_parse_comment_skipped_when_bot_id_unknown():
    # Without a known bot id we cannot tell our own comments apart -> skip to
    # avoid a self-trigger loop.
    payload = _comment_created("ACME-1", "go", author_id="human_1")
    assert parse_event(payload, bot_account_id=None) is None


def test_parse_comment_plain_text_body_forwarded_unmentioned():
    payload = _comment_created("ACME-1", "approved, please continue", author_id="human_1")
    ev = parse_event(payload, bot_account_id="bot_1")
    assert ev and ev.kind == TriggerKind.COMMENT_MENTION and ev.issue_id == "10001"
    assert ev.comment_id == "c1" and ev.mentioned is False
    assert ev.comment_body == "approved, please continue"


def test_parse_comment_adf_mention_node_detected():
    body = {
        "type": "doc",
        "version": 1,
        "content": [
            {
                "type": "paragraph",
                "content": [
                    {"type": "mention", "attrs": {"id": "bot_1"}},
                    {"type": "text", "text": " please continue"},
                ],
            }
        ],
    }
    payload = _comment_created("ACME-1", body, author_id="human_1")
    ev = parse_event(payload, bot_account_id="bot_1")
    assert ev and ev.mentioned is True
    assert ev.comment_body == "@bot_1 please continue"


def test_parse_comment_adf_mentions_someone_else_not_detected():
    body = {
        "type": "doc",
        "version": 1,
        "content": [
            {"type": "paragraph", "content": [{"type": "mention", "attrs": {"id": "human_2"}}]}
        ],
    }
    payload = _comment_created("ACME-1", body, author_id="human_1")
    ev = parse_event(payload, bot_account_id="bot_1")
    assert ev and ev.mentioned is False


def test_parse_comment_wiki_markup_mention_detected():
    payload = _comment_created("ACME-1", "[~accountid:bot_1] go ahead", author_id="human_1")
    ev = parse_event(payload, bot_account_id="bot_1")
    assert ev and ev.mentioned is True


def test_parse_comment_missing_issue_or_comment_is_safe():
    assert parse_event({"webhookEvent": "comment_created"}, "bot_1") is None
    assert parse_event({"webhookEvent": "comment_created", "comment": {}}, "bot_1") is None


def test_parse_irrelevant_event_ignored():
    assert parse_event({"webhookEvent": "jira:issue_deleted"}, "bot_1") is None


def test_a_sub_task_is_known_by_its_flag_or_either_default_name():
    from archbot.jira_webhook import is_subtask

    def issue(**issuetype):
        return {"fields": {"issuetype": issuetype}}

    assert is_subtask(issue(name="Sub-task")) and is_subtask(issue(name="Subtask"))
    assert is_subtask(issue(name="Child task", subtask=True))       # a renamed sub-task type
    assert not is_subtask(issue(name="Story", subtask=False)) and not is_subtask(issue(name="Story"))


def test_a_comment_carries_when_it_was_written():
    from datetime import datetime

    payload = _comment_created("ACME-1", "go", author_id="human_1")
    payload["comment"]["created"] = "2026-10-21T06:43:40.123+0000"
    ev = parse_event(payload, bot_account_id="bot_1")
    assert ev.created_at == datetime(2026, 10, 21, 6, 43, 40, 123000, tzinfo=UTC)
    payload["comment"]["created"] = "not a time"
    assert parse_event(payload, bot_account_id="bot_1").created_at is None
