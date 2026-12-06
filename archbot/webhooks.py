"""The inbound webhooks, fail-closed, one HMAC secret each (missing -> 503,
bad signature -> 401, body over `max_webhook_body_bytes` -> 413): Jira
`/webhook`, GitHub `/webhook/github`, deploy notifications `/webhook/deploy`.

Returns 200 fast (Jira retries 408/429/5xx otherwise): a handler only
verifies the signature and enqueues the event (the GitHub and deploy ones
record it once by its delivery id); the worker pool does the real work.
Parsing lives in jira_webhook.py / github_webhook.py (the poller feeds its
changes through the same parsers).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging

from fastapi import APIRouter, Request, Response

from . import github_webhook
from .config import Settings
from .event_bus import bus
from .jira_webhook import parse_event, timestamp_fresh
from .models import DeployEvent

log = logging.getLogger(__name__)

router = APIRouter()

_SIG_PREFIX = "sha256="


def verify_signature(raw_body: bytes, signature: str | None, secret: str) -> bool:
    """Constant-time check of a `sha256=<hex>` HMAC header over the raw body
    against `secret` (every webhook here signs that way)."""
    if not signature or not signature.startswith(_SIG_PREFIX):
        return False
    digest = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    # Bytes: a header with non-ASCII in it is a mismatch, not a TypeError.
    return hmac.compare_digest(digest.encode(), signature[len(_SIG_PREFIX):].encode())


async def _read_capped(request: Request, settings: Settings) -> bytes | None:
    """The raw body, or None when over the cap. Content-Length is only a
    fast path; the real cap is enforced on the stream so a chunked /
    spoofed-length body can't exhaust memory before signature checks."""
    cap = settings.max_webhook_body_bytes
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > cap:
        return None
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > cap:
            return None
    return bytes(buf)


@router.post("/webhook/github")
async def webhook_github(request: Request) -> Response:
    settings = request.app.state.settings
    raw = await _read_capped(request, settings)
    if raw is None:
        return Response(status_code=413, content="payload too large")
    secret = settings.github_webhook_secret
    if not secret:
        log.error("rejected github webhook: GITHUB_WEBHOOK_SECRET not configured")
        return Response(status_code=503, content="webhook secret not configured")
    if not verify_signature(raw, request.headers.get("x-hub-signature-256"), secret):
        log.warning("rejected github webhook: missing/bad signature")
        return Response(status_code=401, content="bad signature")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return Response(status_code=400, content="bad json")
    if not isinstance(payload, dict):
        return Response(status_code=400, content="payload must be an object")
    delivery = request.headers.get("x-github-delivery") or ""
    name = request.headers.get("x-github-event") or ""
    if not delivery:
        return Response(status_code=400, content="missing delivery id")
    ev = github_webhook.parse(
        name, delivery, payload, request.app.state.projects.instance_config.origins,
        settings.branch_prefix,
    )
    if ev is None:
        return {"ok": True, "ignored": True}
    if not await github_webhook.ingest(
        request.app.state.engine.events, ev, request.app.state.queue.enqueue_nowait
    ):
        return {"ok": True, "duplicate": True}
    return {"ok": True, "queued": ev.kind}


@router.post("/webhook/deploy")
async def webhook_deploy(request: Request) -> Response:
    """Deploy notifications (generic JSON, see models.DeployEvent), HMAC
    `X-Signature-256: sha256=<hex>` with DEPLOY_WEBHOOK_SECRET."""
    settings = request.app.state.settings
    raw = await _read_capped(request, settings)
    if raw is None:
        return Response(status_code=413, content="payload too large")
    secret = settings.deploy_webhook_secret
    if not secret:
        return Response(status_code=503, content="webhook secret not configured")
    if not verify_signature(raw, request.headers.get("x-signature-256"), secret):
        return Response(status_code=401, content="bad signature")
    try:
        ev = DeployEvent.model_validate_json(raw)
    except ValueError:
        return Response(status_code=400, content="bad payload")
    engine = request.app.state.engine
    fresh = await engine.events.record_event(
        "deploy", f"deploy.{ev.status}", origin="unknown", delivery_id=f"deploy:{ev.delivery_id}",
        repo=ev.repo, payload=ev.model_dump(),
    )
    if not fresh:
        return {"ok": True, "duplicate": True}
    bus.publish({"type": "factory"})
    if ev.status == "success":
        request.app.state.queue.enqueue_nowait(ev)
    return {"ok": True}


@router.post("/webhook")
async def webhook(request: Request) -> Response:
    settings = request.app.state.settings
    raw = await _read_capped(request, settings)
    if raw is None:
        return Response(status_code=413, content="payload too large")

    secret = settings.jira_webhook_secret
    # Fail closed: with no secret configured we cannot authenticate the
    # sender at all — refuse to serve the endpoint rather than silently
    # accept unsigned requests.
    if not secret:
        log.error("rejected webhook: JIRA_WEBHOOK_SECRET not configured")
        return Response(status_code=503, content="webhook secret not configured")

    sig = request.headers.get("x-hub-signature")
    if not verify_signature(raw, sig, secret):
        log.warning("rejected webhook: missing/bad signature")
        return Response(status_code=401, content="bad signature")

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return Response(status_code=400, content="bad json")
    if not isinstance(payload, dict):  # non-dict JSON must not crash us
        return Response(status_code=400, content="payload must be an object")

    if not timestamp_fresh(payload):
        log.warning("rejected webhook: stale timestamp")
        return Response(status_code=401, content="stale")

    trigger = parse_event(payload, request.app.state.bot_account_id)
    if trigger is None:
        return {"ok": True, "ignored": True}

    request.app.state.queue.enqueue_nowait(trigger)
    log.info("enqueued %s for %s", trigger.kind.value, trigger.issue_id)
    return {"ok": True, "queued": trigger.kind.value}
