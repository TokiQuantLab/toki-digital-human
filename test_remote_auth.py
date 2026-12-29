"""CPU-only tests against a temporary app; never import the GPU coordinator."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from fastapi import FastAPI, File, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from starlette.responses import Response
import httpx

from remote_auth import REMEMBER_SECONDS, SESSION_SECONDS, RemoteAuth, install_remote_access


TOKEN = "test-client-token-" + "a" * 48
GATEWAY = "test-private-gateway-" + "b" * 48
REMOTE_HOST = "192.0.2.10:8443"
REMOTE_ORIGIN = "https://" + REMOTE_HOST


class RemoteAuthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="digital-human-auth-test-", dir=os.environ.get("DIGITAL_HUMAN_TEST_HOME"))
        self.root = Path(self.temporary.name)
        (self.root / "static").mkdir()
        (self.root / "static" / "remote-login.html").write_text("<h1>Login</h1>", encoding="utf-8")
        (self.root / "REMOTE-GUIDE.md").write_text("Private guide", encoding="utf-8")
        (self.root / "remote-access").mkdir()
        (self.root / "remote-access" / "DigitalHuman-MacBook.zip").write_bytes(b"private zip")
        self.media = self.root / "media.wav"
        self.media.write_bytes(b"0123456789abcdef")
        self.config_path = self.root / "remote-auth.json"
        self.config = {
            "access_token_sha256": hashlib.sha256(TOKEN.encode()).hexdigest(),
            "gateway_token": GATEWAY, "cookie_secret": "c" * 64,
            "allowed_hosts": [REMOTE_HOST, "127.0.0.1:8443"],
            "allowed_origins": [REMOTE_ORIGIN, "https://127.0.0.1:8443"],
        }
        self.write_config()
        self.app = FastAPI()
        self.auth = install_remote_access(self.app, self.root, self.root, self.config_path)
        self.upload_calls = 0

        @self.app.get("/", response_class=HTMLResponse)
        def index():
            return "<h1>Private console</h1>"

        @self.app.get("/api/voices")
        def voices():
            return [{"id": "private-profile"}]

        @self.app.get("/api/jobs/abc/files/audio")
        def audio():
            return FileResponse(self.media, media_type="audio/wav")

        @self.app.post("/api/jobs")
        async def upload(audio: UploadFile = File(...)):
            self.upload_calls += 1
            return {"bytes": len(await audio.read())}

        @self.app.patch("/api/voices/example")
        def patch():
            return {"changed": True}

        @self.app.delete("/api/voices/example")
        def delete():
            return {"deleted": True}

        @self.app.get("/static/private.txt")
        def static():
            return {"private": True}

        @self.app.api_route("/static/brand.css", methods=["GET", "HEAD"], include_in_schema=False)
        def brand_css():
            return Response("body{color:#102130}", media_type="text/css")

        @self.app.api_route("/static/logo.png", methods=["GET", "HEAD"], include_in_schema=False)
        def brand_logo():
            return Response(b"public-brand-image", media_type="image/png")

        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=("127.0.0.1", 12345)),
            base_url=REMOTE_ORIGIN, headers={"X-Digital-Human-Gateway": GATEWAY},
            follow_redirects=False,
        )

    def write_config(self):
        replacement = self.config_path.with_suffix(".tmp")
        replacement.write_text(json.dumps(self.config), encoding="utf-8")
        replacement.replace(self.config_path)

    async def asyncTearDown(self):
        await self.client.aclose()
        self.temporary.cleanup()

    async def login(self):
        return await self.client.post("/auth/login", data={"token": TOKEN},
                                      headers={"Origin": REMOTE_ORIGIN})

    async def test_gateway_loopback_does_not_bypass_auth(self):
        response = await self.client.get("/api/voices")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers["WWW-Authenticate"], "Bearer")
        self.assertNotIn("private-profile", response.text)
        html = await self.client.get("/", headers={"Accept": "text/html"})
        self.assertEqual((html.status_code, html.headers["location"]), (303, "/auth/login"))

    async def test_real_local_origin_stays_usable(self):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=("127.0.0.1", 1)),
            base_url="http://127.0.0.1:7860",
        ) as local:
            self.assertEqual((await local.get("/api/voices")).status_code, 200)
            self.assertEqual((await local.get("/auth/session")).json(),
                             {"remote": False, "authenticated": True, "expires": None})
            bad = await local.get("/api/voices", headers={"X-Digital-Human-Gateway": "wrong"})
            self.assertEqual(bad.status_code, 403)

    async def test_network_client_cannot_fake_local_host(self):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, client=("192.0.2.11", 1)),
            base_url="http://127.0.0.1:7860",
        ) as network:
            self.assertEqual((await network.get("/api/voices")).status_code, 403)

    async def test_bad_gateway_and_host_are_rejected_before_credentials(self):
        self.assertEqual((await self.client.get("/api/voices", headers={
            "X-Digital-Human-Gateway": "bad", "Authorization": "Bearer " + TOKEN,
        })).status_code, 403)
        self.assertEqual((await self.client.get("/api/voices", headers={
            "Host": "attacker.example:8443", "Authorization": "Bearer " + TOKEN,
        })).status_code, 400)
        self.assertEqual((await self.client.get("/api/voices", headers={
            "Host": "127.0.0.1:7860", "Authorization": "Bearer " + TOKEN,
        })).status_code, 400)

    async def test_bearer_can_read_and_write_without_browser_origin(self):
        headers = {"Authorization": "Bearer " + TOKEN}
        self.assertEqual((await self.client.get("/api/voices", headers=headers)).status_code, 200)
        self.assertEqual((await self.client.patch("/api/voices/example", headers=headers)).status_code, 200)
        self.assertEqual((await self.client.delete("/api/voices/example", headers=headers)).status_code, 200)
        self.assertEqual((await self.client.get("/api/voices", headers={
            "Authorization": "Bearer invalid",
        })).status_code, 401)

    async def test_all_private_downloads_including_range_require_auth(self):
        for path in ("/api/jobs/abc/files/audio", "/static/private.txt", "/openapi.json",
                     "/remote/guide", "/remote/client-kit.zip"):
            response = await self.client.get(path, headers={"Range": "bytes=0-3"})
            self.assertEqual(response.status_code, 401, path)
        response = await self.client.get("/api/jobs/abc/files/audio", headers={
            "Authorization": "Bearer " + TOKEN, "Range": "bytes=0-3",
        })
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, b"0123")
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    async def test_login_brand_assets_are_an_exact_public_whitelist(self):
        for asset in ("/static/logo.png", "/static/brand.css"):
            self.assertEqual((await self.client.get(asset)).status_code, 200)
            self.assertEqual((await self.client.head(asset)).status_code, 200)
            self.assertEqual((await self.client.post(asset)).status_code, 401)
        for path in ("/static/private.txt", "/static/other.css", "/static/brand-theme.json",
                     "/docs/DESIGN.md", "/config/brand-theme.json", "/AGENTS.md", "/DEVELOPMENT.md"):
            self.assertEqual((await self.client.get(path)).status_code, 401)
        self.assertEqual((await self.client.get("/static/logo.png", headers={
            "X-Digital-Human-Gateway": "untrusted",
        })).status_code, 403)

    async def test_auth_before_upload_body_is_read(self):
        receive_called = False

        async def receive():
            nonlocal receive_called
            receive_called = True
            raise AssertionError("Unauthorized request body must not be read")

        messages = []

        async def send(message):
            messages.append(message)

        scope = {"type": "http", "http_version": "1.1", "method": "POST",
                 "scheme": "https", "path": "/api/jobs", "raw_path": b"/api/jobs",
                 "query_string": b"", "root_path": "", "client": ("127.0.0.1", 2),
                 "server": ("192.0.2.10", 8443), "headers": [
                     (b"host", REMOTE_HOST.encode()),
                     (b"x-digital-human-gateway", GATEWAY.encode()),
                     (b"content-type", b"multipart/form-data; boundary=test"),
                     (b"content-length", b"1000000000"),
                 ]}
        await self.app(scope, receive, send)
        self.assertFalse(receive_called)
        self.assertEqual(messages[0]["status"], 401)
        self.assertEqual(self.upload_calls, 0)

    async def test_cookie_login_flags_and_mutating_origin_checks(self):
        response = await self.login()
        self.assertEqual((response.status_code, response.headers["location"]), (303, "/"))
        cookie = response.headers["set-cookie"]
        for flag in ("HttpOnly", "Secure", "SameSite=strict", "Max-Age=43200", "Path=/"):
            self.assertIn(flag, cookie)
        session = (await self.client.get("/auth/session")).json()
        self.assertTrue(session["remote"])
        self.assertTrue(session["authenticated"])
        self.assertGreater(session["expires"], time.time())
        self.assertEqual((await self.client.get("/api/voices")).status_code, 200)
        for origin in (None, "https://evil.example", "null", "http://192.0.2.10:8443",
                       "https://192.0.2.10:8444"):
            headers = {"Origin": origin} if origin is not None else {}
            self.assertEqual((await self.client.patch("/api/voices/example", headers=headers)).status_code, 403)
        self.assertEqual((await self.client.patch("/api/voices/example", headers={
            "Origin": REMOTE_ORIGIN,
        })).status_code, 200)
        # An explicit invalid credential cannot use an otherwise valid cookie.
        self.assertEqual((await self.client.get("/api/voices", headers={
            "Authorization": "Bearer wrong",
        })).status_code, 401)

    async def test_missing_origin_uses_exact_https_referer_only(self):
        valid = await self.client.post("/auth/login", data={"token": TOKEN},
                                       headers={"Referer": REMOTE_ORIGIN + "/auth/login"})
        self.assertEqual(valid.status_code, 303)
        self.assertTrue((await self.client.get("/auth/session")).json()["authenticated"])
        self.assertEqual((await self.client.patch("/api/voices/example", headers={
            "Referer": REMOTE_ORIGIN + "/",
        })).status_code, 200)
        for reference in ("https://evil.example/", REMOTE_ORIGIN + ".evil.example/",
                          "http://" + REMOTE_HOST + "/", "https://127.0.0.1:8443/",
                          "https://user@" + REMOTE_HOST + "/", REMOTE_ORIGIN + "/#fragment"):
            self.assertEqual((await self.client.patch("/api/voices/example", headers={
                "Referer": reference,
            })).status_code, 403)

    async def test_null_or_foreign_origin_never_falls_back_to_referer(self):
        for origin in ("null", "https://evil.example", "https://127.0.0.1:8443"):
            response = await self.client.post("/auth/login", data={"token": TOKEN}, headers={
                "Origin": origin, "Referer": REMOTE_ORIGIN + "/auth/login",
            })
            self.assertEqual(response.status_code, 403)
        self.assertEqual((await self.client.post("/auth/login", data={"token": TOKEN})).status_code, 403)
        duplicate = await self.client.post("/auth/login", data={"token": TOKEN}, headers=[
            ("Origin", REMOTE_ORIGIN), ("Origin", REMOTE_ORIGIN),
        ])
        self.assertEqual(duplicate.status_code, 403)

    async def test_referrer_policy_preserves_native_form_origin(self):
        response = await self.client.get("/auth/login")
        self.assertEqual(response.headers["Referrer-Policy"], "same-origin")
        project = Path(__file__).resolve().parent
        self.assertIn('<meta name="referrer" content="same-origin">',
                      (project / "static/remote-login.html").read_text())
        self.assertIn('Referrer-Policy same-origin', (project / "installer" / "lan.py").read_text())

    async def test_remember_cookie_has_bounded_thirty_day_lifetime(self):
        response = await self.client.post("/auth/login", data={"token": TOKEN, "remember": "true"},
                                          headers={"Origin": REMOTE_ORIGIN})
        self.assertEqual(response.status_code, 303)
        self.assertIn("Max-Age=2592000", response.headers["set-cookie"])
        self.assertIn("expires=", response.headers["set-cookie"].lower())
        for flag in ("HttpOnly", "Secure", "SameSite=strict"):
            self.assertIn(flag, response.headers["set-cookie"])
        remembered = self.client.cookies.get("dh_session")
        ordinary, _ = self.auth.issue_session(self.auth.config())
        now = time.time()
        with mock.patch("remote_auth.time.time", return_value=now + 15 * 86400):
            self.assertIsNone(self.auth.session_expires(ordinary, self.auth.config()))
            self.assertIsNotNone(self.auth.session_expires(remembered, self.auth.config()))
        with mock.patch("remote_auth.time.time", return_value=now + REMEMBER_SECONDS + 1):
            self.assertIsNone(self.auth.session_expires(remembered, self.auth.config()))
        session = (await self.client.get("/auth/session")).json()
        self.assertAlmostEqual(session["expires"] - now, REMEMBER_SECONDS, delta=2)

    async def test_logout_revokes_replayed_cookie_across_auth_restart(self):
        await self.login()
        old_cookie = self.client.cookies.get("dh_session")
        logout = await self.client.post("/auth/logout", headers={"Origin": REMOTE_ORIGIN})
        self.assertEqual(logout.status_code, 303)
        self.assertEqual((await self.client.get("/api/voices", headers={
            "Cookie": "dh_session=" + old_cookie,
        })).status_code, 401)
        restarted = RemoteAuth(self.config_path)
        self.assertIsNone(restarted.session_expires(old_cookie, restarted.config()))
        self.assertEqual((await self.client.get("/api/voices", headers={
            "Authorization": "Bearer " + TOKEN,
        })).status_code, 200)

    async def test_rotation_revokes_remembered_session(self):
        await self.client.post("/auth/login", data={"token": TOKEN, "remember": "true"},
                               headers={"Origin": REMOTE_ORIGIN})
        self.assertEqual((await self.client.get("/api/voices")).status_code, 200)
        self.config["access_token_sha256"] = hashlib.sha256(b"replacement-test-key").hexdigest()
        self.write_config()
        self.assertEqual((await self.client.get("/api/voices")).status_code, 401)

    async def test_login_csrf_invalid_key_and_limiter(self):
        response = await self.client.post("/auth/login", data={"token": TOKEN},
                                          headers={"Origin": "https://evil.example"})
        self.assertEqual(response.status_code, 403)
        for _ in range(5):
            response = await self.client.post("/auth/login", data={"token": "wrong"},
                                              headers={"Origin": REMOTE_ORIGIN})
            self.assertEqual((response.status_code, response.headers["location"]),
                             (303, "/auth/login?error=invalid"))
            self.assertNotIn("set-cookie", response.headers)
        limited = await self.login()
        self.assertEqual(limited.headers["location"], "/auth/login?error=rate_limit")
        self.assertEqual(limited.headers["Retry-After"], "60")

    async def test_logout_clears_session_and_requires_origin(self):
        await self.login()
        self.assertEqual((await self.client.post("/auth/logout")).status_code, 403)
        response = await self.client.post("/auth/logout", headers={"Origin": REMOTE_ORIGIN})
        self.assertEqual(response.headers["location"], "/auth/login")
        self.assertIn("Max-Age=0", response.headers["set-cookie"])
        self.assertFalse((await self.client.get("/auth/session")).json()["authenticated"])

    async def test_config_rotation_rejects_old_token_and_cookie(self):
        await self.login()
        new_token = "new-token-" + "d" * 48
        self.config["access_token_sha256"] = hashlib.sha256(new_token.encode()).hexdigest()
        self.write_config()
        self.assertEqual((await self.client.get("/api/voices")).status_code, 401)
        self.assertEqual((await self.client.get("/api/voices", headers={
            "Authorization": "Bearer " + TOKEN,
        })).status_code, 401)
        self.assertEqual((await self.client.get("/api/voices", headers={
            "Authorization": "Bearer " + new_token,
        })).status_code, 200)

    async def test_missing_or_broken_config_fails_closed_only_for_remote(self):
        for value in (None, "broken", json.dumps({"access_token_sha256": "wrong"})):
            if value is None:
                self.config_path.unlink(missing_ok=True)
            else:
                self.config_path.write_text(value, encoding="utf-8")
            self.assertEqual((await self.client.get("/auth/login")).status_code, 403)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app, client=("127.0.0.1", 1)),
                base_url="http://127.0.0.1:7860",
            ) as local:
                self.assertEqual((await local.get("/api/voices")).status_code, 200)

    async def test_public_auth_status_does_not_reveal_secret(self):
        response = await self.client.get("/auth/session")
        self.assertEqual(response.json(), {"remote": True, "authenticated": False, "expires": None})
        self.assertNotIn(TOKEN, response.text)
        self.assertNotIn(GATEWAY, response.text)
        self.assertEqual((await self.client.get("/auth/login")).status_code, 200)

    async def test_openapi_lists_api_bearer_security_and_hides_login(self):
        response = await self.client.get("/openapi.json", headers={"Authorization": "Bearer " + TOKEN})
        self.assertEqual(response.status_code, 200)
        schema = response.json()
        self.assertEqual(schema["components"]["securitySchemes"]["BearerAuth"]["scheme"], "bearer")
        for path, operations in schema["paths"].items():
            if path.startswith("/api/"):
                for operation in operations.values():
                    self.assertEqual(operation["security"], [{"BearerAuth": []}])
        self.assertNotIn("/auth/login", schema["paths"])
        self.assertNotIn("/remote/guide", schema["paths"])

    async def test_tampered_expired_or_other_cookie_secret_session_is_invalid(self):
        config = self.auth.config()
        cookie, _ = self.auth.issue_session(config)
        self.assertIsNotNone(self.auth.session_expires(cookie, config))
        self.assertIsNone(self.auth.session_expires(cookie + "tampered", config))
        self.assertIsNone(self.auth.session_expires("not.a.cookie", config))
        with mock.patch("remote_auth.time.time", return_value=time.time() + 50000):
            self.assertIsNone(self.auth.session_expires(cookie, config))
        self.config["cookie_secret"] = "e" * 64
        self.write_config()
        self.assertIsNone(self.auth.session_expires(cookie, self.auth.config()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
