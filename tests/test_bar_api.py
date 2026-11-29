"""Isolated Google-session API tests; never use a production account or database."""
import json
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer
from yarl import URL

from ktv_sync.auth import CloudAuth
import ktv_sync.bar_orders as _bar_orders
_bar_orders.BAR_ADMIN_EMAIL = "owner@example.com"  # 测试用的吧台管理员，正式运行时来自 KTV_BAR_ADMIN_EMAIL
from ktv_sync.bar_orders import BAR_ADMIN_EMAIL
from ktv_sync.google_login import GoogleLogin
from ktv_sync.server import Controller, Store, make_app

CLIENT_ID = "1234567890-bartest.apps.googleusercontent.com"
TOKEN = "eyJhbGciOiJSUzI1NiJ9.eyJ0ZXN0Ijp0cnVlfQ.signature"


class Catalog:
    async def search(self, *args):
        return []


class BarAPITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.claims = {}
        await self.start_app()

    async def start_app(self, google_enabled=True, configured=True):
        def verify(token, client_id):
            if token != TOKEN or client_id != CLIENT_ID:
                raise ValueError("invalid test credential")
            return dict(self.claims)
        self.google = GoogleLogin(Path(self.temp.name), CLIENT_ID if configured else None,
                                  base_path="/ktv", secure=False, verifier=verify) if google_enabled else None
        self.controller = Controller(None, Catalog(), Store(Path(self.temp.name)))
        self.cloud = CloudAuth(None, "publisher-" + "p" * 30, "https://ktv.test", "/ktv")
        app = make_app(self.controller, start_poller=False, base_path="/ktv",
                       cloud_auth=self.cloud, google_login=self.google)
        self.client = TestClient(TestServer(app), headers={"Host": "ktv.test"}, cookie_jar=CookieJar(unsafe=True))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def login(self, sub="alice-sub", email="alice@example.com", name="朋友甲"):
        self.client.session.cookie_jar.clear()
        response = await self.client.post("/ktv/api/auth/google/challenge", json={})
        self.assertEqual(response.status, 200, await response.text())
        challenge = await response.json()
        self.claims = {"sub": sub, "email": email, "name": name, "email_verified": True,
                       "aud": CLIENT_ID, "iss": "https://accounts.google.com", "nonce": challenge["nonce"],
                       "iat": int(time.time()), "exp": int(time.time()) + 3600}
        response = await self.client.post("/ktv/api/auth/google", json={
            "credential": TOKEN, "csrfToken": challenge["csrfToken"]})
        self.assertEqual(response.status, 200, await response.text())
        return await response.json()

    async def get(self, path, status=200, **kwargs):
        response = await self.client.get("/ktv/api/" + path, **kwargs)
        self.assertEqual(response.status, status, await response.text())
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        return await response.json()

    async def post(self, path, body, csrf=None, status=200, headers=None):
        headers = dict(headers or {})
        if csrf is not None:
            headers["X-KTV-CSRF"] = csrf
        response = await self.client.post("/ktv/api/" + path, json=body, headers=headers)
        self.assertEqual(response.status, status, await response.text())
        return await response.json()

    def body(self, **extra):
        return dict(requestId="bar-order-1", items=[{"drinkId": "gin-tonic", "quantity": 1}], note="少冰", **extra)

    async def submit(self, account, **extra):
        return await self.post("bar/orders", self.body(**extra), account["csrfToken"])

    async def test_menu_public_private_routes_reject_anonymous_and_publisher(self):
        menu = await self.get("bar/menu")
        self.assertEqual(len(menu["drinks"]), 18)
        self.assertNotIn(BAR_ADMIN_EMAIL, json.dumps(menu))
        self.assertNotIn("price", json.dumps(menu).lower())
        for path in ("bar/orders", "bar/admin/orders"):
            self.assertEqual((await self.get(path, 401))["code"], "login_required")
        paths = ("bar/orders", "bar/orders/" + "a" * 32 + "/cancel",
                 "bar/admin/orders/" + "a" * 32 + "/status")
        for headers in ({}, {"Authorization": "Bearer " + self.cloud.publisher_token}):
            for path in paths:
                result = await self.post(path, self.body(actor={"email": BAR_ADMIN_EMAIL}, isAdmin=True),
                                         "fake", 401, headers)
                self.assertEqual(result["code"], "login_required")
        self.assertIsNone(self.controller.bar_orders)

    async def test_user_identity_is_server_supplied_and_orders_stay_private(self):
        alice = await self.login()
        a = (await self.submit(alice, user={"id": "fake", "email": BAR_ADMIN_EMAIL},
                               status="completed", isAdmin=True))["order"]
        self.assertEqual(a["user"]["id"], alice["user"]["id"])
        self.assertEqual(a["status"], "pending")
        bob = await self.login("bob-sub", "bob@example.com", "朋友乙")
        b = (await self.submit(bob))["order"]
        own = await self.get("bar/orders", params={"userId": alice["user"]["id"], "isAdmin": "true"})
        self.assertEqual([row["id"] for row in own["orders"]], [b["id"]])
        self.assertNotIn(a["id"], json.dumps(own))
        self.assertNotIn("email", json.dumps(own))
        await self.post("bar/orders/" + a["id"] + "/cancel", {"expectedVersion": 1}, bob["csrfToken"], 404)
        await self.get("bar/admin/orders", 403)
        await self.post("bar/admin/orders/" + a["id"] + "/status",
                        {"status": "completed", "expectedVersion": 1, "email": BAR_ADMIN_EMAIL},
                        bob["csrfToken"], 403)
        self.client.session.cookie_jar.clear()
        state = await self.get("state")
        ws = await self.client.ws_connect("/ktv/ws")
        pushed = await ws.receive_json()
        await ws.close()
        for data in (state, pushed):
            for private in (a["id"], b["id"], "少冰", "alice@example.com", BAR_ADMIN_EMAIL):
                self.assertNotIn(private, json.dumps(data, ensure_ascii=False))

    async def test_exact_admin_role_independent_of_gift_admin(self):
        account = await self.login(name=BAR_ADMIN_EMAIL)
        self.assertFalse(account["isBarAdmin"])
        alias = await self.login("alias-sub", "owner+bar@example.com")
        self.assertFalse(alias["isBarAdmin"])
        admin = await self.login("admin-sub", BAR_ADMIN_EMAIL.upper(), "主人")
        self.assertTrue(admin["isBarAdmin"])
        self.assertFalse(admin["isAdmin"])
        state = await self.get("account")
        self.assertTrue(state["isBarAdmin"])
        self.assertFalse(state["isAdmin"])
        await self.get("bar/admin/orders")
        guest = await self.login()
        self.assertFalse(guest["isBarAdmin"])
        await self.get("bar/admin/orders", 403)

    async def test_csrf_origin_and_encoded_paths_cannot_bypass(self):
        alice = await self.login()
        row = (await self.submit(alice))["order"]
        admin = await self.login("admin-sub", BAR_ADMIN_EMAIL)
        cases = (("bar/orders", self.body()),
                 ("bar/orders/" + row["id"] + "/cancel", {"expectedVersion": 1}),
                 ("bar/admin/orders/" + row["id"] + "/status", {"status": "completed", "expectedVersion": 1}))
        for path, body in cases:
            for csrf in (None, "wrong"):
                self.assertEqual((await self.post(path, body, csrf, 403))["code"], "csrf_invalid")
            response = await self.client.post("/ktv/api/" + path, json=body,
                headers={"Origin": "https://evil.test", "X-KTV-CSRF": admin["csrfToken"]})
            self.assertEqual(response.status, 403)
        encoded = URL("/ktv/api/%62ar/admin/orders/" + row["id"] + "/%73tatus", encoded=True)
        response = await self.client.post(encoded, json={"status": "completed", "expectedVersion": 1})
        self.assertEqual(response.status, 403)
        self.client.session.cookie_jar.clear()
        response = await self.client.post(encoded, json={})
        self.assertEqual(response.status, 401)

    async def test_admin_workflow_status_counts_versions_and_retry(self):
        alice = await self.login()
        created = await self.submit(alice)
        row = created["order"]
        repeated = await self.submit(alice)
        self.assertFalse(repeated["changed"])
        self.assertEqual(repeated["order"]["id"], row["id"])
        conflict = self.body()
        conflict["note"] = "不同备注"
        await self.post("bar/orders", conflict, alice["csrfToken"], 409)
        admin = await self.login("admin-sub", BAR_ADMIN_EMAIL)
        listing = await self.get("bar/admin/orders")
        self.assertEqual(listing["counts"]["pending"], 1)
        path = "bar/admin/orders/" + row["id"] + "/status"
        preparing = await self.post(path, {"status": "preparing", "expectedVersion": 1}, admin["csrfToken"])
        self.assertEqual(preparing["order"]["version"], 2)
        await self.post(path, {"status": "completed", "expectedVersion": 1}, admin["csrfToken"], 409)
        completed = await self.post(path, {"status": "completed", "expectedVersion": 2}, admin["csrfToken"])
        self.assertTrue(completed["changed"])
        repeat = await self.post(path, {"status": "completed", "expectedVersion": 2}, admin["csrfToken"])
        self.assertFalse(repeat["changed"])
        await self.post(path, {"status": "cancelled", "expectedVersion": 3}, admin["csrfToken"], 409)
        listing = await self.get("bar/admin/orders", params={"status": "completed"})
        self.assertEqual(listing["counts"]["completed"], 1)
        self.assertNotIn("email", json.dumps(listing))
        await self.login()
        self.assertEqual((await self.get("bar/orders"))["orders"][0]["status"], "completed")

    async def test_owner_can_cancel_only_pending_and_repeat_safely(self):
        alice = await self.login()
        row = (await self.submit(alice))["order"]
        path = "bar/orders/" + row["id"] + "/cancel"
        cancelled = await self.post(path, {"expectedVersion": 1}, alice["csrfToken"])
        self.assertEqual(cancelled["order"]["status"], "cancelled")
        self.assertFalse((await self.post(path, {"expectedVersion": 1}, alice["csrfToken"]))["changed"])

    async def test_restart_preserves_orders_and_idempotency(self):
        alice = await self.login()
        row = (await self.submit(alice))["order"]
        await self.client.close()
        await self.start_app()
        alice = await self.login()
        retry = await self.submit(alice)
        self.assertFalse(retry["changed"])
        self.assertEqual(retry["order"], row)

    async def test_google_disabled_or_unconfigured_fails_closed(self):
        for google_enabled, configured in ((False, False), (True, False)):
            await self.client.close()
            await self.start_app(google_enabled, configured)
            await self.get("bar/orders", 401)
            await self.get("bar/admin/orders", 401)
            await self.post("bar/orders", self.body(actor={"id": "fake", "email": BAR_ADMIN_EMAIL}),
                            "fake", 401)
            self.assertIsNone(self.controller.bar_orders)
            self.assertFalse((await self.get("account"))["isBarAdmin"])
            self.assertEqual(len((await self.get("bar/menu"))["drinks"]), 18)

    async def test_storage_failure_isolated_and_returns_no_internals(self):
        alice = await self.login()
        with patch("ktv_sync.server.BarOrders", side_effect=sqlite3.OperationalError("secret-db-path")):
            result = await self.post("bar/orders", self.body(), alice["csrfToken"], 503)
        self.assertNotIn("secret-db-path", json.dumps(result))
        self.assertTrue((await self.get("health"))["ok"])
        self.assertEqual((await self.get("bar/orders", 503))["code"], "bar_unavailable")
        self.controller._bar_retry_at = 0
        row = (await self.submit(alice))["order"]
        with patch.object(self.controller.bar_orders, "list_for", side_effect=sqlite3.OperationalError("secret-sql")):
            result = await self.get("bar/orders", 503)
        self.assertNotIn("secret-sql", json.dumps(result))
        self.assertTrue((await self.get("health"))["ok"])
        self.controller._bar_retry_at = 0
        self.assertEqual((await self.get("bar/orders"))["orders"][0]["id"], row["id"])

    async def test_malformed_and_oversize_payloads_and_paging(self):
        alice = await self.login()
        await self.post("bar/orders", [], alice["csrfToken"], 400)
        for items in ([], [{"drinkId": "not-a-drink", "quantity": 1}],
                      [{"drinkId": "gin-tonic", "quantity": True}]):
            payload = self.body()
            payload["items"] = items
            await self.post("bar/orders", payload, alice["csrfToken"], 400)
        payload = self.body()
        payload["note"] = "x" * 170
        await self.post("bar/orders", payload, alice["csrfToken"], 400)
        response = await self.client.post("/ktv/api/bar/orders", data=b"x" * 8193,
                                          headers={"X-KTV-CSRF": alice["csrfToken"]})
        self.assertEqual(response.status, 413)
        for params in ({"limit": "0"}, {"limit": "101"}, {"offset": "-1"}, {"offset": "no"}):
            await self.get("bar/orders", 400, params=params)
        self.assertIsNone(self.controller.bar_orders.list_for(alice["user"])["nextOffset"])

    async def test_bar_routes_use_base_path_and_no_private_configuration(self):
        response = await self.client.get("/ktv/bar", allow_redirects=False)
        self.assertEqual(response.status, 302)
        self.assertEqual(response.headers["Location"], "/ktv/bar/")
        for path in ("/ktv/bar/", "/ktv/bar/admin/", "/ktv/bar/admin"):
            response = await self.client.get(path)
            self.assertEqual(response.status, 200, await response.text())
            html = await response.text()
            self.assertNotIn("__KTV_BASE_PATH__", html)
            self.assertNotIn(BAR_ADMIN_EMAIL, html)
            self.assertIn("/ktv/bar/bar.js?v=", html)
        for path in ("/ktv/bar/bar.js", "/ktv/bar/bar.css"):
            response = await self.client.get(path)
            self.assertEqual(response.status, 200)
        response = await self.client.get("/ktv/bar/bar_menu.json")
        self.assertEqual(response.status, 404)

    async def test_all_menu_images_match_versioned_files_and_reject_other_paths(self):
        menu = await self.get("bar/menu")
        self.assertEqual(len(menu["drinks"]), 18)
        static = Path(__file__).resolve().parents[1] / "ktv_sync" / "static" / "drinks"
        versions = set()
        for drink in menu["drinks"]:
            payload = (static / (drink["id"] + ".webp")).read_bytes()
            self.assertEqual(payload[:4], b"RIFF")
            self.assertEqual(payload[8:12], b"WEBP")
            version = hashlib.sha256(payload).hexdigest()[:16]
            versions.add(version)
            self.assertEqual(drink["imageVersion"], version)
            path = "/ktv/bar/drinks/" + drink["id"] + ".webp"
            response = await self.client.get(path + "?v=" + version)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers.get("Content-Type"), "image/webp")
            self.assertEqual(response.headers.get("Cache-Control"), "public, max-age=31536000, immutable")
            self.assertEqual(await response.read(), payload)
        self.assertEqual(len(versions), 18, "Each cocktail must have its own image")
        for suffix in ("", "?v=outdated"):
            response = await self.client.get("/ktv/bar/drinks/gin-tonic.webp" + suffix)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        for path in ("unknown.webp", "gin-tonic.png", "bar_menu.json", "config.json", "%2e%2e%2fbar.js", "gin-tonic.webp%2f..%2fbar.js"):
            response = await self.client.get(URL("/ktv/bar/drinks/" + path, encoded=True))
            self.assertEqual(response.status, 404)
        self.cloud.requires_viewer = True
        response = await self.client.get("/ktv/bar/drinks/gin-tonic.webp")
        self.assertEqual(response.status, 401)
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")

    async def test_missing_image_does_not_disable_menu_or_ordering(self):
        await self.client.close()
        original = Path.read_bytes
        def read_without_one_picture(path):
            if path.name == "gin-tonic.webp":
                raise FileNotFoundError("test-only unavailable photo")
            return original(path)
        with patch.object(Path, "read_bytes", read_without_one_picture):
            await self.start_app()
        menu = await self.get("bar/menu")
        self.assertEqual(len(menu["drinks"]), 18)
        self.assertNotIn("imageVersion", next(d for d in menu["drinks"] if d["id"] == "gin-tonic"))
        response = await self.client.get("/ktv/bar/drinks/gin-tonic.webp")
        self.assertEqual(response.status, 404)
        account = await self.login()
        self.assertTrue((await self.submit(account))["ok"])
        self.assertTrue((await self.get("health"))["ok"])

    async def test_viewer_protected_images_never_enter_shared_caches(self):
        menu = await self.get("bar/menu")
        version = next(d["imageVersion"] for d in menu["drinks"] if d["id"] == "gin-tonic")
        path = "/ktv/bar/drinks/gin-tonic.webp?v=" + version
        self.cloud.requires_viewer = True
        self.cloud.viewer_token = "viewer-" + "v" * 30
        response = await self.client.get(path)
        self.assertEqual(response.status, 401)
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        response = await self.client.post("/ktv/api/login", json={"token": self.cloud.viewer_token})
        self.assertEqual(response.status, 200)
        cookie = response.cookies[self.cloud.cookie_name]
        response = await self.client.get(path, headers={"Cookie": self.cloud.cookie_name + "=" + cookie.value})
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers.get("Content-Type"), "image/webp")
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        self.cloud.logout(cookie.value)
        response = await self.client.get(path, headers={"Cookie": self.cloud.cookie_name + "=" + cookie.value})
        self.assertEqual(response.status, 401)
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")

    async def test_notifications_require_verified_admin_and_remain_private(self):
        path = "bar/admin/notifications"
        self.assertEqual((await self.get(path, 401))["code"], "login_required")
        response = await self.client.get("/ktv/api/" + path,
            headers={"Authorization": "Bearer " + self.cloud.publisher_token})
        self.assertEqual(response.status, 401)
        alice = await self.login(name=BAR_ADMIN_EMAIL)
        await self.get(path, 403, params={"email": BAR_ADMIN_EMAIL, "isAdmin": "true"})
        self.assertIsNone(self.controller.bar_orders)
        order = (await self.submit(alice))["order"]
        admin = await self.login("admin-sub", BAR_ADMIN_EMAIL)
        summary = await self.get(path)
        self.assertEqual(summary, {"userId": admin["user"]["id"], "pendingCount": 1,
                                   "preparingCount": 0, "totalCount": 1, "latestSequence": 1})
        self.assertEqual(set(summary), {"userId", "pendingCount", "preparingCount", "totalCount", "latestSequence"})
        for private in (order["id"], "少冰", BAR_ADMIN_EMAIL, "alice@example.com"):
            self.assertNotIn(private, json.dumps(summary, ensure_ascii=False))
        response = await self.client.get("/ktv/api/" + path, headers={"Origin": "https://evil.test"})
        self.assertEqual(response.status, 403)
        self.client.session.cookie_jar.clear()
        response = await self.client.get(URL("/ktv/api/%62ar/admin/%6eotifications", encoded=True))
        self.assertEqual(response.status, 401)
        state = await self.get("state")
        ws = await self.client.ws_connect("/ktv/ws")
        pushed = await ws.receive_json()
        await ws.close()
        for data in (state, pushed):
            self.assertNotIn("latestSequence", data)
            self.assertNotIn(order["id"], json.dumps(data))
            self.assertNotIn(admin["user"]["id"], json.dumps(data))

    async def test_notifications_distinguish_creation_and_survive_restart(self):
        alice = await self.login()
        order = (await self.submit(alice))["order"]
        await self.submit(alice)
        admin = await self.login("admin-sub", BAR_ADMIN_EMAIL)
        before = await self.get("bar/admin/notifications")
        self.assertEqual(before["totalCount"], 1)
        await self.post("bar/admin/orders/" + order["id"] + "/status",
                        {"status": "preparing", "expectedVersion": 1}, admin["csrfToken"])
        after = await self.get("bar/admin/notifications")
        self.assertEqual(after["latestSequence"], before["latestSequence"])
        self.assertEqual((after["pendingCount"], after["preparingCount"]), (0, 1))
        await self.client.close()
        await self.start_app()
        await self.login("admin-sub", BAR_ADMIN_EMAIL)
        self.assertEqual(await self.get("bar/admin/notifications"), after)
        bob = await self.login("bob-sub", "bob@example.com")
        await self.submit(bob)
        await self.login("admin-sub", BAR_ADMIN_EMAIL)
        newest = await self.get("bar/admin/notifications")
        self.assertEqual(newest["totalCount"], 2)
        self.assertGreater(newest["latestSequence"], after["latestSequence"])

    async def test_notifications_google_unconfigured_and_storage_errors_fail_closed(self):
        await self.login("admin-sub", BAR_ADMIN_EMAIL)
        with patch("ktv_sync.server.BarOrders", side_effect=sqlite3.OperationalError("private-db-path")):
            failed = await self.get("bar/admin/notifications", 503)
        self.assertNotIn("private-db-path", json.dumps(failed))
        self.assertTrue((await self.get("health"))["ok"])
        self.controller._bar_retry_at = 0
        await self.get("bar/admin/notifications")
        with patch.object(self.controller.bar_orders, "notifications", side_effect=sqlite3.OperationalError("private-sql")):
            failed = await self.get("bar/admin/notifications", 503)
        self.assertNotIn("private-sql", json.dumps(failed))
        self.assertTrue((await self.get("health"))["ok"])
        for enabled in (False, True):
            await self.client.close()
            await self.start_app(google_enabled=enabled, configured=False)
            await self.get("bar/admin/notifications", 401)
            self.assertIsNone(self.controller.bar_orders)

    async def test_shared_assets_hashing_and_public_viewer_boundary(self):
        assets = ("bar-alerts.js", "bar-alerts.css", "fullscreen-cursor.js", "fullscreen-cursor.css")
        static = Path(__file__).resolve().parents[1] / "ktv_sync" / "static"
        response = await self.client.get("/ktv/")
        html = await response.text()
        for asset in assets:
            version = hashlib.sha256((static / asset).read_bytes()).hexdigest()[:16]
            self.assertIn(asset + "?v=" + version, html)
        response = await self.client.get("/ktv/bar/admin/")
        html = await response.text()
        for asset in ("bar-alerts.js", "bar-alerts.css"):
            version = hashlib.sha256((static / asset).read_bytes()).hexdigest()[:16]
            self.assertIn("/ktv/" + asset + "?v=" + version, html)
        # The shared files contain no private configuration and must load under
        # the same viewer boundary as the public KTV application assets.
        self.cloud.requires_viewer = True
        self.cloud.viewer_token = "viewer-" + "v" * 30
        for asset in assets:
            response = await self.client.get("/ktv/" + asset)
            self.assertEqual(response.status, 200)
        await self.get("bar/admin/notifications", 401)

