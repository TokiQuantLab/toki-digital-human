"""Authentication for the HTTPS gateway; the original loopback console stays local.

The gateway secret is an upstream-only marker, never a client credential. Every
marked request is authenticated even though the reverse proxy uses loopback.
"""
from __future__ import annotations

import base64
from collections import defaultdict, deque
from dataclasses import dataclass
import hashlib
import hmac
import ipaddress
import json
import logging
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Form, Request, HTTPException
from fastapi.openapi.utils import get_openapi
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from starlette.datastructures import Headers
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send


GATEWAY_HEADER = "x-digital-human-gateway"
COOKIE_NAME = "dh_session"
SESSION_SECONDS = 12 * 60 * 60
REMEMBER_SECONDS = 30 * 24 * 60 * 60
LOCAL_HOSTS = {"127.0.0.1:7860", "localhost:7860"}
AUTH_STATE_KEY = "digital_human_auth"
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
PUBLIC_STATIC_ASSETS = frozenset({"/static/logo.png", "/static/brand.css"})
logger = logging.getLogger("digital-human.remote-auth")


@dataclass(frozen=True)
class RemoteConfig:
    token_hash: str
    gateway_token: str
    cookie_secret: str
    allowed_hosts: frozenset[str]
    allowed_origins: frozenset[str]


class RemoteAuth:
    def __init__(self, path: Path | None = None):
        self.path = path or Path(os.environ.get(
            "DIGITAL_HUMAN_REMOTE_AUTH", str(Path.home()/".config/digital-human/private/remote-auth.json")))
        self._attempts: dict[str, deque[float]] = defaultdict(deque)
        self._attempt_lock = threading.Lock()
        self.session_store = self.path.with_name("remote-session-revocations.sqlite3")

    def config(self) -> RemoteConfig | None:
        """Reload atomically replaced configuration on each request, fail closed."""
        try:
            if self.path.stat().st_size > 65536:
                return None
            value = json.loads(self.path.read_text(encoding="utf-8"))
            token_hash = value["access_token_sha256"].lower()
            gateway = value["gateway_token"]
            cookie_secret = value["cookie_secret"]
            hosts = frozenset(row.lower() for row in value["allowed_hosts"])
            origins = frozenset(value["allowed_origins"])
            if (len(token_hash) != 64 or any(c not in "0123456789abcdef" for c in token_hash)
                    or not isinstance(gateway, str) or len(gateway) < 32
                    or not isinstance(cookie_secret, str) or len(cookie_secret) < 32
                    or not hosts or not origins):
                return None
            # The authority, including port, is explicit. Wildcards are invalid.
            for host in hosts:
                parsed = urlsplit("https://" + host)
                if (parsed.netloc != host or not parsed.hostname or parsed.username
                        or parsed.password or parsed.path or parsed.query or parsed.fragment
                        or "*" in host or parsed.port is None):
                    return None
            for origin in origins:
                parsed = urlsplit(origin)
                if (parsed.scheme != "https" or parsed.netloc.lower() not in hosts
                        or parsed.path or parsed.query or parsed.fragment):
                    return None
            return RemoteConfig(token_hash, gateway, cookie_secret, hosts, origins)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return None

    @staticmethod
    def token_valid(token: str, config: RemoteConfig) -> bool:
        if not token or len(token) > 4096:
            return False
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        return hmac.compare_digest(digest, config.token_hash)

    @staticmethod
    def _encode(value: bytes) -> str:
        return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")

    def issue_session(self, config: RemoteConfig, *, remember: bool = False) -> tuple[str, int]:
        now = int(time.time())
        expires = now + (REMEMBER_SECONDS if remember else SESSION_SECONDS)
        payload = self._encode(json.dumps({
            "iat": now, "exp": expires, "token_hash": config.token_hash,
            "nonce": secrets.token_urlsafe(16),
        }, separators=(",", ":")).encode("utf-8"))
        signature = hmac.new(config.cookie_secret.encode("utf-8"),
                             payload.encode("ascii"), hashlib.sha256).hexdigest()
        return payload + "." + signature, expires

    def _session_claims(self, cookie: str, config: RemoteConfig) -> dict[str, Any] | None:
        try:
            if not cookie or len(cookie) > 2048:
                return None
            payload, signature = cookie.split(".")
            expected = hmac.new(config.cookie_secret.encode("utf-8"),
                                payload.encode("ascii"), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(signature, expected):
                return None
            value = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
            expires, issued = value["exp"], value["iat"]
            now = int(time.time())
            if (type(expires) is not int or type(issued) is not int
                    or issued > now + 60 or expires <= now
                    or expires - issued not in (SESSION_SECONDS, REMEMBER_SECONDS)
                    or not isinstance(value["token_hash"], str)
                    or not isinstance(value.get("nonce"), str) or not 20 <= len(value["nonce"]) <= 128
                    or not hmac.compare_digest(value["token_hash"], config.token_hash)):
                return None
            return value
        except (ValueError, TypeError, KeyError, UnicodeError):
            return None

    def _session_db(self) -> sqlite3.Connection:
        # Only revocation hashes and expiry timestamps are stored, never API
        # tokens or cookies. This private WSL directory lives in the E: VHD.
        connection = sqlite3.connect(self.session_store, timeout=5)
        try:
            self.session_store.chmod(0o600)
            connection.execute("CREATE TABLE IF NOT EXISTS revoked_sessions "
                               "(nonce_hash TEXT PRIMARY KEY, expires INTEGER NOT NULL)")
            connection.commit()
            return connection
        except Exception:
            connection.close()
            raise

    def session_expires(self, cookie: str, config: RemoteConfig) -> int | None:
        claims = self._session_claims(cookie, config)
        if claims is None:
            return None
        try:
            connection = self._session_db()
            try:
                revoked = connection.execute(
                    "SELECT 1 FROM revoked_sessions WHERE nonce_hash=? AND expires>?",
                    (hashlib.sha256(claims["nonce"].encode()).hexdigest(), int(time.time())),
                ).fetchone()
            finally:
                connection.close()
            return None if revoked else claims["exp"]
        except (OSError, sqlite3.Error):
            return None  # A broken revocation store must not re-enable sessions.

    def revoke_session(self, cookie: str, config: RemoteConfig) -> None:
        claims = self._session_claims(cookie, config)
        if claims is None:
            return
        connection = self._session_db()
        try:
            with connection:
                connection.execute("DELETE FROM revoked_sessions WHERE expires<=?", (int(time.time()),))
                connection.execute("INSERT OR REPLACE INTO revoked_sessions VALUES (?,?)", (
                    hashlib.sha256(claims["nonce"].encode()).hexdigest(), claims["exp"],
                ))
        finally:
            connection.close()

    def login_allowed(self, client: str) -> bool:
        """Bound in-memory failed/successful login attempts: five per minute/IP."""
        now = time.monotonic()
        with self._attempt_lock:
            for key in list(self._attempts):
                queue = self._attempts[key]
                while queue and queue[0] <= now - 60:
                    queue.popleft()
                if not queue:
                    del self._attempts[key]
            # A LAN deployment should never have this many clients. Do not let
            # arbitrary source addresses grow the dictionary without a bound.
            if client not in self._attempts and len(self._attempts) >= 1024:
                return False
            queue = self._attempts[client]
            if len(queue) >= 5:
                return False
            queue.append(now)
            return True


class RemoteAuthMiddleware:
    def __init__(self, app: ASGIApp, auth: RemoteAuth):
        self.app, self.auth = app, auth

    @staticmethod
    def _loopback(scope: Scope) -> bool:
        try:
            return bool(scope.get("client") and ipaddress.ip_address(scope["client"][0]).is_loopback)
        except ValueError:
            return False

    @staticmethod
    def _unauthorized(scope: Scope) -> Response:
        headers = Headers(scope=scope)
        # Only top-level pages navigate to login. Media, API and schema callers
        # receive an explicit 401 rather than an HTML file masquerading as media.
        path = scope.get("path", "")
        if (scope["method"] == "GET" and not path.startswith(("/api/", "/openapi.json"))
                and (path == "/" or "text/html" in headers.get("accept", ""))):
            return RedirectResponse("/auth/login", status_code=303)
        return JSONResponse({"detail": "需要有效的访问令牌或登录会话。"}, status_code=401,
                            headers={"WWW-Authenticate": "Bearer"})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            # There are no websocket features. Never silently create an
            # unauthenticated future upgrade path.
            await send({"type": "websocket.close", "code": 1008})
            return
        headers = Headers(scope=scope)
        gateway_values = headers.getlist(GATEWAY_HEADER)
        host_values = headers.getlist("host")
        host = host_values[0].lower() if len(host_values) == 1 else ""
        local = not gateway_values and self._loopback(scope) and host in LOCAL_HOSTS
        scope.setdefault("state", {})[AUTH_STATE_KEY] = {
            "remote": not local, "authenticated": local, "expires": None,
        }
        if local:
            await self.app(scope, receive, send)
            return
        config = self.auth.config()
        if (config is None or len(gateway_values) != 1
                or not hmac.compare_digest(gateway_values[0].encode("utf-8"),
                                           config.gateway_token.encode("utf-8"))):
            await JSONResponse({"detail": "此入口未获授权。"}, status_code=403)(scope, receive, send)
            return
        if host not in config.allowed_hosts:
            await JSONResponse({"detail": "服务器地址不受信任。"}, status_code=400)(scope, receive, send)
            return

        def origin_valid() -> bool:
            values = headers.getlist("origin")
            target = "https://" + host
            if values:
                # An explicit null/foreign/duplicate Origin is always rejected.
                # Referer is a fallback only when Origin is entirely absent.
                return len(values) == 1 and values[0] == target and target in config.allowed_origins
            references = headers.getlist("referer")
            if len(references) != 1:
                return False
            try:
                reference = urlsplit(references[0])
                return (not reference.username and not reference.password and not reference.fragment
                        and "\\" not in references[0] and reference.scheme == "https"
                        and reference.netloc.lower() == host and target in config.allowed_origins)
            except ValueError:
                return False

        # A supplied but malformed bearer header must never fall back to a
        # cookie, avoiding surprises for automation and token-rotation checks.
        bearer = False
        authorization_values = headers.getlist("authorization")
        if authorization_values:
            if len(authorization_values) == 1:
                scheme, _, token = authorization_values[0].partition(" ")
                bearer = scheme.lower() == "bearer" and self.auth.token_valid(token, config)
            authenticated, expires = bearer, None
        else:
            request = Request(scope)
            expires = self.auth.session_expires(request.cookies.get(COOKIE_NAME, ""), config)
            authenticated = expires is not None
        scope["state"][AUTH_STATE_KEY].update(authenticated=authenticated, expires=expires)
        path, method = scope["path"], scope["method"]
        public = ((method == "GET" and path in ("/auth/login", "/auth/session"))
                  or (method == "POST" and path == "/auth/login")
                  or (method in ("GET", "HEAD") and path in PUBLIC_STATIC_ASSETS))
        if method in UNSAFE_METHODS:
            # Login/logout always need the configured browser origin. Cookie
            # writes require it too. Bearer clients need no browser CSRF header.
            if ((path in ("/auth/login", "/auth/logout") or (authenticated and not bearer))
                    and not origin_valid()):
                origin_values = headers.getlist("origin")
                origin_kind = ("missing" if not origin_values else "null" if origin_values == ["null"]
                               else "untrusted_or_duplicate")
                # Only classifications are logged: no raw Referer URL, request
                # body, Authorization, cookie, access token or proxy nonce.
                fetch_site = headers.get("sec-fetch-site", "missing")
                if fetch_site not in ("same-origin", "same-site", "cross-site", "none", "missing"):
                    fetch_site = "other"
                logger.warning("CSRF rejected: method=%s route=%s origin=%s referer_present=%s "
                               "fetch_site=%s forwarded_https=%s forwarded_host_matches=%s",
                               method, path if path in ("/auth/login", "/auth/logout") else "private_api",
                               origin_kind, bool(headers.getlist("referer")), fetch_site,
                               headers.get("x-forwarded-proto") == "https",
                               headers.get("x-forwarded-host", "").lower() == host)
                await JSONResponse({"detail": "请求来源不受信任。"}, status_code=403)(scope, receive, send)
                return
        if not public and not authenticated:
            await self._unauthorized(scope)(scope, receive, send)
            return

        async def secure_send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                response_headers = list(message.get("headers", []))
                response_headers.extend([
                    (b"cache-control", b"no-store"),
                    (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"same-origin"),
                    (b"x-content-type-options", b"nosniff"),
                ])
                message["headers"] = response_headers
            await send(message)

        await self.app(scope, receive, secure_send)


def install_remote_access(app: FastAPI, project_dir: Path, home: Path,
                          config_path: Path | None = None) -> RemoteAuth:
    auth = RemoteAuth(config_path)
    app.add_middleware(RemoteAuthMiddleware, auth=auth)

    @app.get("/auth/login", include_in_schema=False)
    def login_page() -> FileResponse:
        return FileResponse(project_dir / "static" / "remote-login.html", media_type="text/html")

    @app.post("/auth/login", include_in_schema=False)
    def login(request: Request, token: str = Form(""), remember: bool = Form(False)) -> Response:
        state = getattr(request.state, AUTH_STATE_KEY)
        if not state["remote"]:
            return RedirectResponse("/", status_code=303)
        config = auth.config()
        client = request.client.host if request.client else "unknown"
        if not auth.login_allowed(client):
            return RedirectResponse("/auth/login?error=rate_limit", status_code=303,
                                    headers={"Retry-After": "60"})
        if config is None or not auth.token_valid(token, config):
            return RedirectResponse("/auth/login?error=invalid", status_code=303)
        cookie, _ = auth.issue_session(config, remember=remember)
        lifetime = REMEMBER_SECONDS if remember else SESSION_SECONDS
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(COOKIE_NAME, cookie, max_age=lifetime,
                            expires=lifetime if remember else None,
                            secure=True, httponly=True, samesite="strict", path="/")
        return response

    @app.get("/auth/session", include_in_schema=False)
    def session(request: Request) -> dict[str, Any]:
        return getattr(request.state, AUTH_STATE_KEY)

    @app.post("/auth/logout", include_in_schema=False)
    def logout(request: Request) -> Response:
        config = auth.config()
        if config is not None:
            try:
                auth.revoke_session(request.cookies.get(COOKIE_NAME, ""), config)
            except (OSError, sqlite3.Error):
                return JSONResponse({"detail": "无法安全撤销会话，请稍后重试。"}, status_code=503)
        response = RedirectResponse("/auth/login", status_code=303)
        response.delete_cookie(COOKIE_NAME, path="/", secure=True,
                               httponly=True, samesite="strict")
        return response

    @app.get("/remote/guide", include_in_schema=False)
    def guide() -> FileResponse:
        return FileResponse(project_dir / "REMOTE-GUIDE.md", media_type="text/markdown; charset=utf-8")

    @app.get("/remote/client-kit.zip", include_in_schema=False)
    def client_kit() -> FileResponse:
        return FileResponse(home / "remote-access" / "DigitalHuman-MacBook.zip",
                            media_type="application/zip", filename="DigitalHuman-MacBook.zip")

    @app.get("/remote/web-source.zip", include_in_schema=False)
    def web_source() -> FileResponse:
        return FileResponse(home / "remote-access" / "DigitalHuman-WebSource.zip",
                            media_type="application/zip", filename="DigitalHuman-WebSource.zip")

    def secure_openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            schema = get_openapi(title=app.title, version=app.version,
                                 description=app.description, routes=app.routes)
            schema.setdefault("components", {}).setdefault("securitySchemes", {})["BearerAuth"] = {
                "type": "http", "scheme": "bearer",
                "description": "局域网 HTTPS 入口需要访问令牌；网页也可使用已登录的安全会话。",
            }
            for path, operations in schema.get("paths", {}).items():
                if path.startswith("/api/"):
                    for operation in operations.values():
                        if isinstance(operation, dict) and "responses" in operation:
                            operation["security"] = [{"BearerAuth": []}]
                            operation["responses"].setdefault("401", {"description": "访问令牌或会话无效"})
            app.openapi_schema = schema
        return app.openapi_schema

    app.openapi = secure_openapi
    return auth
