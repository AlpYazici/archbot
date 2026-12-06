"""Who may call /api: the guard middleware and the dashboard's session endpoints.

With `api_token` set, every /api call must carry it: `Authorization: Bearer
<token>` (the CLI) or the session cookie /api/login sets (the dashboard; the
browser sends it on the SSE stream too). The cookie holds a random session
id, never the token; the server keeps the sessions (`api.sessions` in the
settings table, the ids hashed): one ends at its expiry or its sign-out —
a copied cookie stops working then too —, and rotating the token ends them
all. Comparisons are constant-time; the token is never logged or returned;
a failed sign-in is logged with its client address.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import secrets
import time

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

log = logging.getLogger(__name__)

COOKIE = "archbot_session"
# A browser stays signed in this long (a sign-in per browser, not per visit).
SESSION_DAYS = 90
# The sessions kept at most (the newest).
_MAX_SESSIONS = 100
_SESSIONS = "api.sessions"
# Served without a token: signing in and out.
OPEN_PATHS = ("/api/login", "/api/logout")

router = APIRouter(prefix="/api")


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def _fingerprint(token: str) -> str:
    """Which token the sessions belong to (an HMAC, never the token)."""
    return hmac.new(token.encode(), b"archbot-session", hashlib.sha256).hexdigest()


def _id_hash(session_id: str) -> str:
    return hashlib.sha256(session_id.encode()).hexdigest()


async def _sessions(request: Request, token: str) -> dict[str, float]:
    """The live sessions (hashed id -> issued, epoch seconds) of `token`."""
    data = await request.app.state.engine.store.get_setting(_SESSIONS) or {}
    if not _same(data.get("token") or "", _fingerprint(token)):
        return {}
    oldest = time.time() - SESSION_DAYS * 86400
    return {k: t for k, t in (data.get("ids") or {}).items() if t > oldest}


async def _save(request: Request, token: str, ids: dict[str, float]) -> None:
    newest = dict(sorted(ids.items(), key=lambda kv: kv[1])[-_MAX_SESSIONS:])
    await request.app.state.engine.store.set_setting(
        _SESSIONS, {"token": _fingerprint(token), "ids": newest})


async def authorized(request: Request, token: str) -> bool:
    """True iff the request carries the token (bearer header) or a live
    session's cookie."""
    scheme, _, given = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and _same(given.strip(), token):
        return True
    cookie = request.cookies.get(COOKIE)
    return bool(cookie) and _id_hash(cookie) in await _sessions(request, token)


_LOOPBACK = ("127.0.0.1", "localhost", "::1")
_SAFE_METHODS = ("GET", "HEAD", "OPTIONS")


def _from(request: Request, nets) -> bool:
    """Whether the request comes from one of `nets` (the sandboxes') — an
    IPv4-mapped IPv6 address as its IPv4 one, and a link-local address
    (nothing a person's browser comes from) always."""
    try:
        ip = ipaddress.ip_address(request.client.host) if request.client else None
    except ValueError:
        return False
    if ip is None:
        return False
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_link_local or any(ip in net for net in nets)


async def guard(request: Request, call_next):
    """The /api middleware: refuses a call that may not reach /api, passes on the rest."""
    settings = request.app.state.settings
    # /api is RCE-capable (clones repos, steers agents). With a token set
    # every call (the SSE stream included) must carry it; without one it
    # is served only on a loopback bind; `api_open` serves it to anyone.
    # /health and the HMAC webhooks are not /api and stay as they are.
    # Whatever the sign-in, a call that changes something carries a JSON
    # body or the clients' X-Archbot-Client header — what a web page of
    # another origin cannot send without a CORS preflight, so it cannot
    # approve, stop or edit through a signed-in browser (or an open API).
    # Never to an agent: a request from the sandboxes' network is refused
    # whatever the sign-in (the API open included).
    if (request.url.path.startswith("/api")
            and _from(request, getattr(request.app.state, "sandbox_nets", ()))):
        return JSONResponse({"detail": "not from the sandbox network"}, status_code=403)
    if (request.url.path.startswith("/api") and request.method not in _SAFE_METHODS
            and "x-archbot-client" not in request.headers
            and not request.headers.get("content-type", "").startswith("application/json")):
        return JSONResponse({"detail": "a JSON body or the X-Archbot-Client header is required"},
                            status_code=403)
    if request.url.path.startswith("/api") and not settings.api_open:
        if settings.api_token:
            if (request.url.path not in OPEN_PATHS
                    and not await authorized(request, settings.api_token)):
                return JSONResponse({"detail": "API token required"}, status_code=401,
                                    headers={"WWW-Authenticate": "Bearer"})
        elif settings.host not in _LOOPBACK:
            return JSONResponse(
                {"detail": "/api requires ARCHBOT_API_TOKEN on a non-loopback bind"},
                status_code=403)
    return await call_next(request)


class LoginIn(BaseModel):
    token: str = Field(max_length=4096)


@router.post("/login")
async def login(body: LoginIn, request: Request, response: Response) -> dict:
    """Token → the HttpOnly session cookie (Secure when served over https)."""
    token = request.app.state.settings.api_token
    if not token:
        raise HTTPException(400, detail="no API token configured")
    if not _same(body.token, token):
        log.warning("failed sign-in from %s", request.client.host if request.client else "?")
        raise HTTPException(401, detail="wrong token")
    session_id = secrets.token_urlsafe(32)
    ids = await _sessions(request, token)
    ids[_id_hash(session_id)] = time.time()
    await _save(request, token, ids)
    response.set_cookie(COOKIE, session_id, path="/", httponly=True,
                        max_age=SESSION_DAYS * 86400, samesite="strict",
                        secure=request.url.scheme == "https")
    return {"ok": True}


@router.post("/logout")
async def logout(request: Request, response: Response) -> dict:
    """Ends this browser's session on the server, not only its cookie."""
    token, cookie = request.app.state.settings.api_token, request.cookies.get(COOKIE)
    if token and cookie:
        ids = await _sessions(request, token)
        if ids.pop(_id_hash(cookie), None) is not None:
            await _save(request, token, ids)
    response.delete_cookie(COOKIE, path="/", httponly=True, samesite="strict",
                           secure=request.url.scheme == "https")
    return {"ok": True}


@router.get("/session")
async def session(request: Request) -> dict:
    """Reached only past the guard: 200 = this caller may use the API;
    `token` = an API token guards it (so signing out means something)."""
    s = request.app.state.settings
    return {"ok": True, "token": bool(s.api_token) and not s.api_open}
