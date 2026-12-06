"""GitHub credentials for host-side git and gh: a GitHub App, when configured.

With `github_app_id` and the app's private key (PEM, from the environment) set, an
installation access token is minted per repository OWNER (the app is
installed in every organization that holds target repositories). The
installation id of an owner is looked up with a short-lived RS256 JWT
(`GET /orgs/{owner}/installation`, falling back to `/users/{owner}/...`),
then a token is minted for it and cached until shortly before it expires
(GitHub gives one hour). It reaches the subprocesses through the ENVIRONMENT
only — `GH_TOKEN` for gh, and an `http.extraheader` for git via `GIT_CONFIG_*`
variables — never through argv, so it never shows up in `ps` or logs.

Without an app configured, `env()` returns nothing and git / gh use the
host's own credentials (a gh login or an ambient GH_TOKEN). The same holds
for owners that cannot be determined (local paths, other hosts).

The token never reaches an agent: sandbox containers get a scrubbed env.
"""

from __future__ import annotations

import base64
import logging
import re
import time
from datetime import datetime

import httpx
import jwt

log = logging.getLogger(__name__)

_API = "https://api.github.com"
_settings = None
_installations: dict[str, str] = {}              # owner (lowercase) -> installation id
_tokens: dict[str, tuple[str, float]] = {}       # owner (lowercase) -> (token, expires_at epoch)

_URL_OWNER_RE = re.compile(r"github\.com[:/]([^/\s]+)/[^/\s]+")


class GitHubAuthError(RuntimeError):
    pass


def configure(settings) -> None:
    """Called once at startup (server, CLI) with the active settings."""
    global _settings
    _settings = settings
    _installations.clear()
    _tokens.clear()


def enabled() -> bool:
    s = _settings
    return bool(s and s.github_app_id and s.github_app_private_key)


def owner_of(url: str | None) -> str | None:
    """Owner of a github.com remote or PR URL (https or ssh); None for anything
    else (local path, another host)."""
    m = _URL_OWNER_RE.search(url or "")
    return m.group(1) if m else None


def app_jwt(app_id: str, private_key: str, now: float | None = None) -> str:
    now = int(now or time.time())
    # iat 60 s in the past absorbs clock skew; GitHub caps exp at 10 minutes.
    return jwt.encode({"iat": now - 60, "exp": now + 540, "iss": str(app_id)},
                      private_key, algorithm="RS256")


def _headers() -> dict[str, str]:
    s = _settings
    return {"Authorization": f"Bearer {app_jwt(s.github_app_id, s.github_app_private_key)}",
            "Accept": "application/vnd.github+json"}


async def _installation_id(owner: str, client: httpx.AsyncClient) -> str:
    if owner not in _installations:
        for kind in ("orgs", "users"):
            r = await client.get(f"{_API}/{kind}/{owner}/installation", headers=_headers())
            if r.status_code != 404:
                r.raise_for_status()
                _installations[owner] = str(r.json()["id"])
                break
        else:
            raise GitHubAuthError(f"the GitHub App is not installed on '{owner}'")
    return _installations[owner]


async def _mint(owner: str, client: httpx.AsyncClient) -> tuple[str, float]:
    iid = await _installation_id(owner, client)
    r = await client.post(f"{_API}/app/installations/{iid}/access_tokens", headers=_headers())
    if r.status_code == 404:
        # The app was reinstalled (a new installation id): look it up again.
        _installations.pop(owner, None)
        iid = await _installation_id(owner, client)
        r = await client.post(f"{_API}/app/installations/{iid}/access_tokens", headers=_headers())
    r.raise_for_status()
    data = r.json()
    try:
        exp = datetime.fromisoformat(data.get("expires_at", "")).timestamp()
    except ValueError:
        exp = time.time() + 3000
    return data["token"], exp


async def token(owner: str | None, client: httpx.AsyncClient | None = None) -> str | None:
    """Installation token for `owner` (None without an app or an owner)."""
    if not enabled() or not owner:
        return None
    key = owner.lower()
    cached = _tokens.get(key)
    if cached and cached[1] - time.time() > 300:
        return cached[0]
    own = client is None
    client = client or httpx.AsyncClient(timeout=20)
    try:
        _tokens[key] = await _mint(key, client)
    finally:
        if own:
            await client.aclose()
    log.info("minted a GitHub App installation token for %s (expires %s)", key, int(_tokens[key][1]))
    return _tokens[key][0]


async def env(owner: str | None) -> dict[str, str]:
    """Environment additions for a git / gh subprocess working on a repository
    of `owner` ({} without an app or without a known owner)."""
    tok = await token(owner)
    if not tok:
        return {}
    basic = base64.b64encode(f"x-access-token:{tok}".encode()).decode()
    return {
        "GH_TOKEN": tok,
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
    }
