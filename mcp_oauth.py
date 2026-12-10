"""OAuth 2.1 authorization for the Scrapling MCP server.

Why this exists
---------------
`_BearerAuthMiddleware` guards every path except `/health` with a static
`Authorization: Bearer <MCP_AUTH_TOKEN>`. That works for Claude Code and n8n,
which are told the token out of band and simply send it. It cannot work for
claude.ai custom connectors, which follow the MCP authorization spec:

  1. client fetches  /.well-known/oauth-protected-resource
  2. that document names an authorization server
  3. client fetches  /.well-known/oauth-authorization-server
  4. client registers itself (RFC 7591), then runs authorization-code + PKCE

Under the old middleware step 1 returned 401, so the client learned only that
the resource was protected and never where to authenticate. The document needed
to authenticate was itself behind the authentication. The flow dead-ended on
https://claude.ai/settings/mcp/auth_error with nothing actionable in it.

This module supplies the four documents and the two endpoints that flow needs,
and a verifier the middleware calls so issued tokens are accepted alongside the
static one. Nothing about the existing static-token path changes.

Design notes
------------
* This server is both the resource server and the authorization server. There is
  no third-party IdP because there is exactly one user.

* The consent step reuses MCP_AUTH_TOKEN as the credential. Anyone holding that
  token can already call every tool directly, so gating consent behind it adds no
  new trust and, more usefully, no new user store to keep.

* Access tokens are opaque random strings checked against server-side state, not
  JWTs. At one user and a handful of clients, the lookup is free and revocation
  is a dict delete rather than a key-rotation exercise.

* State persists under the datasets volume, so a redeploy does not silently
  log the connector out. That failure would look exactly like this bug again.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlencode, urlparse

log = logging.getLogger("scrapling-mcp.oauth")

# Lifetimes. Deliberately generous: this is a personal server and the whole point
# of the exercise is to stop re-authenticating by hand. Refresh rotation keeps a
# leaked refresh token from being useful indefinitely.
ACCESS_TOKEN_TTL = int(os.environ.get("OAUTH_ACCESS_TOKEN_TTL", str(7 * 24 * 3600)))
REFRESH_TOKEN_TTL = int(os.environ.get("OAUTH_REFRESH_TOKEN_TTL", str(180 * 24 * 3600)))
AUTH_CODE_TTL = 300  # RFC 6749 says "short"; five minutes is the usual reading.

# Paths that must never require a bearer token. The metadata documents are the
# bootstrap for authentication and cannot sit behind it. /authorize and /token
# carry their own credentials (the consent token, the PKCE verifier).
OPEN_PATH_PREFIXES = (
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-authorization-server",
    "/.well-known/openid-configuration",
    "/oauth/",
)
OPEN_PATHS = ("/register", "/authorize", "/token", "/revoke")


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


class OAuthProvider:
    """Authorization-server state plus the request handlers that drive it."""

    def __init__(self, storage_dir: str, static_token: str = "") -> None:
        self.static_token = static_token
        self._lock = threading.RLock()
        self._path = os.path.join(storage_dir, "oauth_state.json")
        self._clients: Dict[str, Dict[str, Any]] = {}
        self._codes: Dict[str, Dict[str, Any]] = {}
        self._access: Dict[str, Dict[str, Any]] = {}
        self._refresh: Dict[str, Dict[str, Any]] = {}
        self._load()

    # -- persistence --------------------------------------------------------
    # Authorization codes are deliberately not persisted: they live 5 minutes and
    # a restart mid-flow should fail closed rather than resume.

    def _load(self) -> None:
        try:
            with open(self._path, "r", encoding="utf-8") as fh:
                blob = json.load(fh)
        except FileNotFoundError:
            return
        except Exception as exc:
            log.warning("Could not read OAuth state (%s: %s). Starting empty, which "
                        "means connected clients must re-authorize.",
                        type(exc).__name__, exc)
            return
        self._clients = blob.get("clients") or {}
        self._access = blob.get("access") or {}
        self._refresh = blob.get("refresh") or {}
        self._expire_locked()
        log.info("OAuth state loaded: %d client(s), %d live access token(s).",
                 len(self._clients), len(self._access))

    def _save_locked(self) -> None:
        tmp = self._path + ".tmp"
        try:
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"clients": self._clients, "access": self._access,
                           "refresh": self._refresh}, fh)
            os.replace(tmp, self._path)
        except Exception as exc:
            # Worth a warning, not a failure: the server still works, the tokens
            # just will not survive a restart.
            log.warning("Could not persist OAuth state (%s: %s). Tokens are now "
                        "memory-only and a redeploy will log connectors out.",
                        type(exc).__name__, exc)

    def _expire_locked(self) -> None:
        now = time.time()
        for store in (self._access, self._refresh, self._codes):
            for key in [k for k, v in store.items() if v.get("expires_at", 0) < now]:
                del store[key]

    # -- verification, called on every request ------------------------------

    def verify(self, token: str) -> bool:
        """True if `token` is a live access token issued by this provider."""
        if not token:
            return False
        with self._lock:
            entry = self._access.get(token)
            if not entry:
                return False
            if entry.get("expires_at", 0) < time.time():
                del self._access[token]
                self._save_locked()
                return False
            return True

    # -- metadata documents -------------------------------------------------

    def protected_resource_metadata(self, issuer: str) -> Dict[str, Any]:
        """RFC 9728. Names the authorization server for this resource."""
        return {
            "resource": issuer,
            "authorization_servers": [issuer],
            "scopes_supported": ["mcp"],
            "bearer_methods_supported": ["header"],
            "resource_documentation": f"{issuer}/health",
        }

    def authorization_server_metadata(self, issuer: str) -> Dict[str, Any]:
        """RFC 8414. S256 only: OAuth 2.1 drops `plain`."""
        return {
            "issuer": issuer,
            "authorization_endpoint": f"{issuer}/authorize",
            "token_endpoint": f"{issuer}/token",
            "registration_endpoint": f"{issuer}/register",
            "revocation_endpoint": f"{issuer}/revoke",
            "scopes_supported": ["mcp"],
            "response_types_supported": ["code"],
            "response_modes_supported": ["query"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
            "code_challenge_methods_supported": ["S256"],
        }

    # -- dynamic client registration (RFC 7591) -----------------------------

    def register_client(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        redirect_uris = body.get("redirect_uris") or []
        if not isinstance(redirect_uris, list) or not redirect_uris:
            return 400, {"error": "invalid_redirect_uri",
                         "error_description": "redirect_uris is required"}
        for uri in redirect_uris:
            parsed = urlparse(str(uri))
            # Loopback over http is allowed for native clients; everything else
            # must be https or the code can be intercepted in transit.
            if parsed.scheme == "https":
                continue
            if parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1"):
                continue
            return 400, {"error": "invalid_redirect_uri",
                         "error_description": f"redirect_uri must be https: {uri}"}

        client_id = _b64url(secrets.token_bytes(16))
        auth_method = body.get("token_endpoint_auth_method") or "none"
        record: Dict[str, Any] = {
            "client_id": client_id,
            "redirect_uris": [str(u) for u in redirect_uris],
            "client_name": str(body.get("client_name") or "unnamed client")[:200],
            "token_endpoint_auth_method": auth_method,
            "created_at": time.time(),
        }
        if auth_method != "none":
            record["client_secret"] = _b64url(secrets.token_bytes(32))

        with self._lock:
            self._clients[client_id] = record
            self._save_locked()
        log.info("Registered OAuth client %r (client_id=%s)",
                 record["client_name"], client_id)

        out = dict(record)
        out["client_id_issued_at"] = int(record["created_at"])
        out.pop("created_at", None)
        return 201, out

    # -- authorization code issuance ----------------------------------------

    def get_client(self, client_id: str) -> Dict[str, Any]:
        with self._lock:
            return dict(self._clients.get(client_id) or {})

    def validate_authorization_request(self, params: Dict[str, str]) -> Optional[str]:
        """Return an error string, or None when the request is usable."""
        client = self._clients.get(params.get("client_id", ""))
        if not client:
            return "Unknown client_id. Remove the connector on the client side and add it again."
        if params.get("redirect_uri") not in client["redirect_uris"]:
            return "redirect_uri does not match the one registered for this client."
        if params.get("response_type") != "code":
            return "Only response_type=code is supported."
        if params.get("code_challenge_method", "") != "S256":
            return "PKCE with code_challenge_method=S256 is required."
        if not params.get("code_challenge"):
            return "code_challenge is required."
        return None

    def issue_code(self, params: Dict[str, str]) -> str:
        code = _b64url(secrets.token_bytes(32))
        with self._lock:
            self._codes[code] = {
                "client_id": params.get("client_id"),
                "redirect_uri": params.get("redirect_uri"),
                "code_challenge": params.get("code_challenge"),
                "resource": params.get("resource"),
                "expires_at": time.time() + AUTH_CODE_TTL,
            }
        return code

    def consent_credential_ok(self, supplied: str) -> bool:
        """The consent gate. Constant-time so the token cannot be timed out of it."""
        if not self.static_token:
            # No static token configured means nothing to check against. Refuse
            # rather than authorize everyone, which would be a silent downgrade.
            return False
        return hmac.compare_digest((supplied or "").strip(), self.static_token)

    # -- token endpoint ------------------------------------------------------

    def exchange_code(self, form: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
        code = form.get("code", "")
        with self._lock:
            self._expire_locked()
            entry = self._codes.pop(code, None)  # single use, popped either way
            if not entry:
                return 400, {"error": "invalid_grant",
                             "error_description": "authorization code is unknown or expired"}
            if entry["client_id"] != form.get("client_id"):
                return 400, {"error": "invalid_grant",
                             "error_description": "code was issued to a different client"}
            if entry["redirect_uri"] != form.get("redirect_uri"):
                return 400, {"error": "invalid_grant",
                             "error_description": "redirect_uri does not match the request"}

            # Confidential clients registered a secret; make it mean something.
            # Public clients (claude.ai and most MCP clients) register with
            # token_endpoint_auth_method=none and rest on PKCE alone.
            client = self._clients.get(entry["client_id"]) or {}
            expected_secret = client.get("client_secret")
            if expected_secret and not hmac.compare_digest(
                    str(form.get("client_secret", "")), expected_secret):
                return 401, {"error": "invalid_client",
                             "error_description": "client_secret is wrong or missing"}

            verifier = form.get("code_verifier", "")
            if not verifier:
                return 400, {"error": "invalid_request",
                             "error_description": "code_verifier is required"}
            digest = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
            if not hmac.compare_digest(digest, entry["code_challenge"] or ""):
                return 400, {"error": "invalid_grant",
                             "error_description": "PKCE verification failed"}

            return 200, self._mint_locked(entry["client_id"])

    def refresh(self, form: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
        token = form.get("refresh_token", "")
        with self._lock:
            self._expire_locked()
            entry = self._refresh.pop(token, None)  # rotate: the old one dies here
            if not entry:
                return 400, {"error": "invalid_grant",
                             "error_description": "refresh token is unknown or expired"}
            if form.get("client_id") and entry["client_id"] != form.get("client_id"):
                return 400, {"error": "invalid_grant",
                             "error_description": "refresh token belongs to another client"}
            return 200, self._mint_locked(entry["client_id"])

    def _mint_locked(self, client_id: str) -> Dict[str, Any]:
        now = time.time()
        access = _b64url(secrets.token_bytes(32))
        refresh = _b64url(secrets.token_bytes(32))
        self._access[access] = {"client_id": client_id,
                                "expires_at": now + ACCESS_TOKEN_TTL}
        self._refresh[refresh] = {"client_id": client_id,
                                  "expires_at": now + REFRESH_TOKEN_TTL}
        self._save_locked()
        return {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": ACCESS_TOKEN_TTL,
            "refresh_token": refresh,
            "scope": "mcp",
        }

    def revoke(self, token: str) -> None:
        with self._lock:
            self._access.pop(token, None)
            self._refresh.pop(token, None)
            self._save_locked()


# ---------------------------------------------------------------------------
# Issuer resolution
# ---------------------------------------------------------------------------
# Every metadata document has to advertise the URL the client actually reached,
# not the container's internal bind address. Behind Railway's proxy that means
# trusting X-Forwarded-*, which is safe here because the only way in is through
# that proxy. OAUTH_ISSUER overrides it for a custom domain.

def resolve_issuer(request) -> str:
    override = os.environ.get("OAUTH_ISSUER", "").strip().rstrip("/")
    if override:
        return override
    headers = request.headers
    host = headers.get("x-forwarded-host") or headers.get("host") or "localhost"
    proto = headers.get("x-forwarded-proto") or request.url.scheme or "https"
    # A public hostname on http would make every redirect_uri check moot.
    if host not in ("localhost", "127.0.0.1") and not host.startswith("localhost:"):
        proto = "https"
    return f"{proto}://{host}".rstrip("/")


# ---------------------------------------------------------------------------
# Consent page
# ---------------------------------------------------------------------------

_CONSENT_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>Authorize {client_name}</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
  :root {{ color-scheme: light dark; }}
  body {{ font: 15px/1.55 ui-sans-serif, system-ui, -apple-system, sans-serif;
         max-width: 30rem; margin: 12vh auto; padding: 0 1.5rem; }}
  h1 {{ font-size: 1.25rem; margin: 0 0 .35rem; }}
  p  {{ color: #6b7280; margin: 0 0 1.25rem; }}
  .client {{ font-weight: 600; color: inherit; }}
  label {{ display: block; font-size: .8rem; font-weight: 600;
           text-transform: uppercase; letter-spacing: .04em; margin-bottom: .4rem; }}
  input {{ width: 100%; padding: .6rem .7rem; font: inherit; font-family: ui-monospace,
           SFMono-Regular, Menlo, monospace; border: 1px solid #9ca3af;
           border-radius: .4rem; background: transparent; color: inherit; }}
  button {{ margin-top: 1rem; width: 100%; padding: .65rem; font: inherit;
            font-weight: 600; border: 0; border-radius: .4rem;
            background: #2563eb; color: #fff; cursor: pointer; }}
  .err {{ background: #fef2f2; border: 1px solid #fecaca; color: #991b1b;
          padding: .6rem .7rem; border-radius: .4rem; margin-bottom: 1rem;
          font-size: .875rem; }}
  @media (prefers-color-scheme: dark) {{
    .err {{ background: #2a1215; border-color: #7f1d1d; color: #fca5a5; }}
  }}
  footer {{ margin-top: 1.75rem; font-size: .8rem; color: #9ca3af; }}
</style></head><body>
<h1>Authorize <span class="client">{client_name}</span></h1>
<p>It is asking to use the Scrapling MCP server: scraping, browser automation
   and saved workflows.</p>
{error_block}
<form method="POST" action="/authorize">
  {hidden}
  <label for="t">Server auth token</label>
  <input id="t" name="consent_token" type="password" autocomplete="off"
         autofocus placeholder="MCP_AUTH_TOKEN">
  <button type="submit">Authorize</button>
</form>
<footer>This is the same value as <code>MCP_AUTH_TOKEN</code> on the service.</footer>
</body></html>
"""


def consent_page(client_name: str, params: Dict[str, str], error: str = "") -> str:
    from html import escape
    hidden = "\n  ".join(
        f'<input type="hidden" name="{escape(k)}" value="{escape(v)}">'
        for k, v in params.items() if v
    )
    error_block = f'<div class="err">{escape(error)}</div>' if error else ""
    return _CONSENT_HTML.format(client_name=escape(client_name or "this client"),
                                hidden=hidden, error_block=error_block)


def redirect_with_code(redirect_uri: str, code: str, state: str = "") -> str:
    query = {"code": code}
    if state:
        query["state"] = state
    joiner = "&" if "?" in redirect_uri else "?"
    return f"{redirect_uri}{joiner}{urlencode(query)}"
