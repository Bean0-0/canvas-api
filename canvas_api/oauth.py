"""OAuth for the public MCP endpoint, on top of the MCP SDK's authorization server.

Remote MCP clients such as ChatGPT can't send a fixed API key. The SDK serves the OAuth metadata,
dynamic client registration, PKCE and the token endpoint; this provider stores clients and tokens
and adds one page, /consent, where you approve a client by pasting one of this service's API keys.

A token is tied to the API key that approved it: remove that key from the key file and every
client it approved loses access. Deleting oauth.json revokes all clients at once.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import secrets
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

from mcp.server.auth.provider import (AccessToken, AuthorizationCode, AuthorizationParams, RefreshToken,
                                      TokenError, construct_redirect_uri)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

log = logging.getLogger(__name__)

ACCESS_TTL = 3600
REFRESH_TTL = 90 * 86400
CODE_TTL = 300
PENDING_TTL = 900
MAX_CLIENTS = 50
MAX_FAILURES = 10  # wrong keys per FAILURE_WINDOW before the consent page refuses
FAILURE_WINDOW = 600


def key_hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class GrantedCode(AuthorizationCode):
    key: str  # hash of the API key that approved it


class GrantedRefreshToken(RefreshToken):
    key: str


class CanvasOAuthProvider:
    """OAuthAuthorizationServerProvider backed by a small JSON file (`oauth.json`, mode 0600)."""

    def __init__(self, path: Path, public_url: Callable[[], str], check_key: Callable[[str | None], bool],
                 key_hashes: Callable[[], set[str]]):
        self.path = path
        self.public_url = public_url
        self.check_key = check_key
        self.key_hashes = key_hashes
        self.pending: dict[str, tuple[float, str, AuthorizationParams]] = {}
        self.codes: dict[str, GrantedCode] = {}
        self.failures: list[float] = []

    # ------------------------------------------------------------------ storage

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            data = {}
        except ValueError:
            log.warning("%s is not valid JSON; starting with no OAuth clients", self.path)
            data = {}
        data.setdefault("clients", {})
        data.setdefault("tokens", {})
        return data

    def _save(self, data: dict) -> None:
        now = time.time()
        data["tokens"] = {h: t for h, t in data["tokens"].items() if t["expires_at"] > now}
        tmp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, self.path)

    def _issue(self, data: dict, client_id: str, scopes: list[str], key: str,
               resource: str | None) -> OAuthToken:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = int(time.time())
        common = {"client_id": client_id, "scopes": scopes, "key": key, "resource": resource}
        data["tokens"][key_hash(access)] = {"kind": "access", "expires_at": now + ACCESS_TTL, **common}
        data["tokens"][key_hash(refresh)] = {"kind": "refresh", "expires_at": now + REFRESH_TTL, **common}
        self._save(data)
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_TTL,
                          refresh_token=refresh, scope=" ".join(scopes) or None)

    # ------------------------------------------------------------------ clients

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        info = self._load()["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(info) if info else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        data = self._load()
        clients = data["clients"]
        clients[client_info.client_id] = client_info.model_dump(mode="json", exclude_none=True)
        if len(clients) > MAX_CLIENTS:
            # Registration is open to anyone, so cap it; drop the oldest clients without live tokens.
            in_use = {t["client_id"] for t in data["tokens"].values()}
            idle = sorted((c.get("client_id_issued_at") or 0, cid) for cid, c in clients.items()
                          if cid not in in_use and cid != client_info.client_id)
            for _, cid in idle[:len(clients) - MAX_CLIENTS]:
                del clients[cid]
        self._save(data)
        log.info("registered OAuth client %s (%s)", client_info.client_id, client_info.client_name)

    # ------------------------------------------------------------ authorization

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        """Called after the SDK validated the request; send the browser to our consent page."""
        now = time.time()
        self.pending = {k: v for k, v in self.pending.items() if v[0] > now}
        request_id = secrets.token_urlsafe(24)
        self.pending[request_id] = (now + PENDING_TTL, client.client_id, params)
        return f"{self.public_url()}/consent?request={request_id}"

    async def consent(self, request: Request) -> Response:
        """GET shows the approval form; POST checks the API key and redirects back with a code."""
        form = await request.form() if request.method == "POST" else {}
        request_id = str(form.get("request") or request.query_params.get("request") or "")
        pending = self.pending.get(request_id)
        if not pending or pending[0] < time.time():
            return _page("This sign-in link has expired",
                         "<p>Go back to the app and connect again.</p>", status=400)
        _, client_id, params = pending
        client = await self.get_client(client_id)
        if client is None:
            return _page("Unknown app", "<p>Go back to the app and connect again.</p>", status=400)

        error = ""
        if request.method == "POST":
            now = time.time()
            self.failures = [t for t in self.failures if t > now - FAILURE_WINDOW]
            if len(self.failures) >= MAX_FAILURES:
                return _page("Too many attempts", "<p>Wait ten minutes and try again.</p>", status=429)
            if form.get("action") == "deny":
                del self.pending[request_id]
                return RedirectResponse(construct_redirect_uri(
                    str(params.redirect_uri), error="access_denied", state=params.state), status_code=302)
            api_key = str(form.get("api_key") or "").strip()
            if self.check_key(api_key):
                del self.pending[request_id]
                code = secrets.token_urlsafe(32)
                self.codes = {k: c for k, c in self.codes.items() if c.expires_at > now}
                self.codes[code] = GrantedCode(
                    code=code, scopes=params.scopes or [], expires_at=now + CODE_TTL, client_id=client_id,
                    code_challenge=params.code_challenge, redirect_uri=params.redirect_uri,
                    redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                    resource=params.resource, key=key_hash(api_key))
                log.info("approved OAuth client %s (%s)", client_id, client.client_name)
                return RedirectResponse(construct_redirect_uri(
                    str(params.redirect_uri), code=code, state=params.state, iss=self.public_url()),
                    status_code=302)
            self.failures.append(now)
            log.warning("OAuth consent: wrong API key for client %s", client_id)
            error = '<p class="error">That key isn\'t valid.</p>'

        name = html.escape(client.client_name or "An app")
        target = html.escape(urlsplit(str(params.redirect_uri)).netloc)
        body = f"""
<p><b>{name}</b> wants to use your Canvas account through this server. It will be able to
read your courses, grades and files, and submit or post when you confirm in the app.</p>
<p class="muted">You'll be sent back to <b>{target}</b>.</p>
{error}
<form method="post">
  <input type="hidden" name="request" value="{html.escape(request_id)}">
  <label for="k">canvas-api key</label>
  <input id="k" name="api_key" type="password" autocomplete="off" autofocus required>
  <p class="muted">Get it with <code>ssh &lt;server&gt; canvas-api-key</code>.</p>
  <div class="row">
    <button type="submit" name="action" value="allow">Allow</button>
    <button type="submit" name="action" value="deny" formnovalidate class="secondary">Deny</button>
  </div>
</form>"""
        return _page("Connect to Canvas", body, status=401 if error else 200)

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> GrantedCode | None:
        code = self.codes.get(authorization_code)
        return code if code and code.client_id == client.client_id else None

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: GrantedCode) -> OAuthToken:
        if self.codes.pop(authorization_code.code, None) is None:
            raise TokenError("invalid_grant", "authorization code already used")
        return self._issue(self._load(), client.client_id, authorization_code.scopes,
                           authorization_code.key, authorization_code.resource)

    # ------------------------------------------------------------------- tokens

    def _token(self, token: str, kind: str) -> dict | None:
        entry = self._load()["tokens"].get(key_hash(token))
        if (not entry or entry["kind"] != kind or entry["expires_at"] < time.time()
                or entry["key"] not in self.key_hashes()):
            return None
        return entry

    async def load_refresh_token(self, client: OAuthClientInformationFull,
                                 refresh_token: str) -> GrantedRefreshToken | None:
        entry = self._token(refresh_token, "refresh")
        if not entry or entry["client_id"] != client.client_id:
            return None
        return GrantedRefreshToken(token=refresh_token, client_id=entry["client_id"], scopes=entry["scopes"],
                                   expires_at=entry["expires_at"], key=entry["key"])

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: GrantedRefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        data = self._load()
        old = data["tokens"].pop(key_hash(refresh_token.token), None)  # refresh tokens rotate
        if old is None:
            raise TokenError("invalid_grant", "refresh token already used")
        return self._issue(data, client.client_id, scopes, refresh_token.key, old.get("resource"))

    async def load_access_token(self, token: str) -> AccessToken | None:
        if self.check_key(token):  # a plain API key works too, for clients that can send a header
            return AccessToken(token=token, client_id="api-key", scopes=[])
        entry = self._token(token, "access")
        if not entry:
            return None
        return AccessToken(token=token, client_id=entry["client_id"], scopes=entry["scopes"],
                           expires_at=entry["expires_at"], resource=entry.get("resource"))

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        data = self._load()
        if data["tokens"].pop(key_hash(token.token), None) is not None:
            self._save(data)


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
  :root {{ color-scheme: light dark; --fg: #1d1d1f; --bg: #f5f5f7; --card: #fff; --muted: #6e6e73;
          --accent: #500000; --line: #d2d2d7; --err: #b3261e; }}
  @media (prefers-color-scheme: dark) {{
    :root {{ --fg: #f5f5f7; --bg: #111; --card: #1c1c1e; --muted: #a1a1a6; --accent: #c88; --line: #3a3a3c;
            --err: #f28b82; }} }}
  body {{ margin: 0; background: var(--bg); color: var(--fg); font: 16px/1.5 system-ui, sans-serif; }}
  main {{ max-width: 420px; margin: 10vh auto; padding: 28px; background: var(--card);
         border: 1px solid var(--line); border-radius: 14px; }}
  @media (max-width: 480px) {{ main {{ margin: 16px; padding: 20px; }} }}
  h1 {{ font-size: 1.3rem; margin: 0 0 12px; }}
  label {{ display: block; font-weight: 600; margin-top: 16px; }}
  input[type=password] {{ width: 100%; box-sizing: border-box; padding: 10px; margin-top: 6px; font: inherit;
                          border: 1px solid var(--line); border-radius: 8px; background: transparent; color: inherit; }}
  .muted {{ color: var(--muted); font-size: .9rem; }}
  .error {{ color: var(--err); font-weight: 600; }}
  .row {{ display: flex; gap: 10px; margin-top: 18px; }}
  button {{ flex: 1; padding: 10px; font: inherit; font-weight: 600; border-radius: 8px; cursor: pointer;
           border: 1px solid var(--accent); background: var(--accent); color: #fff; }}
  button.secondary {{ background: transparent; color: var(--fg); border-color: var(--line); }}
</style></head>
<body><main><h1>{html.escape(title)}</h1>{body}</main></body></html>"""
    return HTMLResponse(page, status_code=status, headers={
        "Cache-Control": "no-store",
        "X-Frame-Options": "DENY",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
        "Referrer-Policy": "no-referrer",
    })
