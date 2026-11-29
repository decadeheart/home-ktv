"""Gift review API boundaries, using isolated test accounts and databases only."""
import asyncio
import json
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
from ktv_sync.google_login import GoogleLogin
from ktv_sync.server import Controller, Store, make_app


CLIENT_ID = "1234567890-gifttest.apps.googleusercontent.com"
ADMIN = "room-admin@example.com"
TOKEN = "eyJhbGciOiJSUzI1NiJ9.eyJ0ZXN0Ijp0cnVlfQ.signature"


class Catalog:
    async def search(self, *args):
        return []


class GiftAPITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.claims = {}
        await self.start_app()

    async def start_app(self, google_enabled=True, admin_email=ADMIN):
        def verifier(token, client_id):
            if token != TOKEN or client_id != CLIENT_ID:
                raise ValueError("invalid test credential")
            return dict(self.claims)

        self.google = GoogleLogin(Path(self.temp.name), CLIENT_ID, base_path="/ktv",
                                  secure=False, verifier=verifier) if google_enabled else None
        self.controller = Controller(None, Catalog(), Store(Path(self.temp.name)),
                                     gift_admin_email=admin_email)
        self.cloud = CloudAuth(None, "publisher-" + "p" * 30, "https://ktv.test", "/ktv")
        app = make_app(self.controller, start_poller=False, base_path="/ktv",
                       cloud_auth=self.cloud, google_login=self.google)
        self.client = TestClient(TestServer(app), headers={"Host": "ktv.test"},
                                 cookie_jar=CookieJar(unsafe=True))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def login(self, sub="guest-sub", email="guest@example.com", name="歌友甲"):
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

    async def post(self, path, body, csrf=None, expected=200, headers=None):
        supplied = dict(headers or {})
        if csrf is not None:
            supplied["X-KTV-CSRF"] = csrf
        response = await self.client.post("/ktv/api/" + path, json=body, headers=supplied)
        self.assertEqual(response.status, expected, await response.text())
        return await response.json()

    async def gifts(self, expected=200, params=None):
        response = await self.client.get("/ktv/api/gifts", params=params)
        self.assertEqual(response.status, expected, await response.text())
        if expected == 200:
            self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        return await response.json()

    async def request_gift(self, account, kind="rocket", request_id="test-gift", **extra):
        return await self.post("gifts/request", dict(kind=kind, requestId=request_id, **extra), account["csrfToken"])

    async def test_guest_and_publisher_cannot_access_private_gift_routes(self):
        self.assertEqual((await self.client.get("/ktv/api/state")).status, 200)
        self.assertEqual((await self.gifts(401))["code"], "login_required")
        bodies = (("gifts/request", {"kind": "rocket", "requestId": "pretend"}),
                  ("gifts/" + "a" * 32 + "/decision", {"decision": "approved"}))
        for headers in ({}, {"Authorization": "Bearer " + self.cloud.publisher_token,
                            "X-KTV-CSRF": "pretend-csrf"}):
            for path, body in bodies:
                result = await self.post(path, dict(body, actor={"id": "pretend", "email": ADMIN},
                                                    isAdmin=True), expected=401, headers=headers)
                self.assertEqual(result["code"], "login_required")
        self.assertEqual(self.controller.interactions.snapshot()["events"], [])

    async def test_only_verified_exact_administrator_is_authorized(self):
        guest = await self.login(name=ADMIN)
        self.assertFalse(guest["isAdmin"])
        request = await self.request_gift(guest, actor={"id": "forged", "email": ADMIN}, isAdmin=True)
        self.assertEqual(request["gift"]["user"]["id"], guest["user"]["id"])
        self.assertNotIn(ADMIN, json.dumps(request, ensure_ascii=False))
        result = await self.post("gifts/" + request["gift"]["id"] + "/decision",
                                 {"decision": "approved", "email": ADMIN, "isAdmin": True},
                                 guest["csrfToken"], 403)
        self.assertEqual(result["code"], "admin_required")
        alias = await self.login("alias-sub", "room-admin+extra@example.com", "管理员")
        self.assertFalse(alias["isAdmin"])
        admin = await self.login("admin-sub", ADMIN.upper(), "管理员")
        self.assertTrue(admin["isAdmin"])
        account = await (await self.client.get("/ktv/api/account")).json()
        self.assertTrue(account["isAdmin"])
        self.assertTrue((await self.gifts())["isAdmin"])

    async def test_csrf_origin_and_encoded_routes_cannot_bypass_gift_protection(self):
        guest = await self.login()
        created = await self.request_gift(guest)
        admin = await self.login("admin-sub", ADMIN)
        paths = (("gifts/request", {"kind": "carnival", "requestId": "csrf"}),
                 ("gifts/" + created["gift"]["id"] + "/decision", {"decision": "approved"}))
        for path, body in paths:
            for csrf in (None, "wrong"):
                result = await self.post(path, body, csrf, 403)
                self.assertEqual(result["code"], "csrf_invalid")
            response = await self.client.post("/ktv/api/" + path, json=body,
                                             headers={"Origin": "https://evil.test", "X-KTV-CSRF": admin["csrfToken"]})
            self.assertEqual(response.status, 403)
        encoded = URL("/ktv/api/%67ifts/" + created["gift"]["id"] + "/%64ecision", encoded=True)
        response = await self.client.post(encoded, json={"decision": "approved"})
        self.assertEqual(response.status, 403)
        self.client.session.cookie_jar.clear()
        response = await self.client.post(encoded, json={"decision": "approved"})
        self.assertEqual(response.status, 401)
        response = await self.client.get(URL("/ktv/api/%67ifts", encoded=True))
        self.assertEqual(response.status, 401)
        self.assertEqual(self.controller.interactions.snapshot()["events"], [])

    async def test_pending_requests_are_private_and_owner_identity_is_server_supplied(self):
        alice = await self.login()
        first = await self.request_gift(alice, cups=999, status="approved", email=ADMIN)
        row = first["gift"]
        self.assertEqual((row["kind"], row["cups"], row["status"]), ("rocket", 1, "pending"))
        self.assertEqual(row["user"]["id"], alice["user"]["id"])
        bob = await self.login("bob-sub", "bob@example.com", "歌友乙")
        second = await self.request_gift(bob, "carnival", "test-gift", cups=0)
        self.assertEqual(second["gift"]["cups"], 3)
        own = await self.gifts(params={"userId": alice["user"]["id"], "isAdmin": "true"})
        self.assertEqual([item["id"] for item in own["items"]], [second["gift"]["id"]])
        self.assertNotIn(row["id"], json.dumps(own))
        self.client.session.cookie_jar.clear()
        state = await (await self.client.get("/ktv/api/state")).json()
        self.assertNotIn(row["id"], json.dumps(state))
        self.assertNotIn(second["gift"]["id"], json.dumps(state))
        self.assertEqual(state["interactions"]["events"], [])
        websocket = await self.client.ws_connect("/ktv/ws")
        initial = await websocket.receive_json()
        await websocket.close()
        self.assertNotIn(row["id"], json.dumps(initial))
        self.assertNotIn("guest@example.com", json.dumps(initial))
        self.assertNotIn(ADMIN, json.dumps(initial))
        await self.login("admin-sub", ADMIN)
        review = await self.gifts()
        self.assertEqual(review["total"], 2)
        self.assertEqual(review["pendingCount"], 2)
        self.assertEqual({item["id"] for item in review["items"]}, {row["id"], second["gift"]["id"]})

    async def test_direct_interaction_route_cannot_send_approval_only_effects(self):
        for identity in (("guest-sub", "guest@example.com"), ("admin-sub", ADMIN)):
            account = await self.login(*identity)
            for kind in ("rocket", "carnival"):
                result = await self.post("interactions", {"kind": kind, "text": "approved", "requestId": kind,
                                                          "approved": True, "isAdmin": True},
                                         account["csrfToken"], 400)
                self.assertEqual(result["code"], "invalid_interaction")
        self.assertEqual(self.controller.interactions.snapshot()["events"], [])

    async def test_approval_emits_once_with_requester_name_and_no_private_identifiers(self):
        guest = await self.login(name="送礼歌友")
        gift = (await self.request_gift(guest))["gift"]
        admin = await self.login("admin-sub", ADMIN, "审核管理员")
        path = "gifts/" + gift["id"] + "/decision"
        first = await self.post(path, {"decision": "approved"}, admin["csrfToken"])
        self.assertTrue(first["changed"])
        self.assertEqual(first["gift"]["status"], "approved")
        event = first["event"]
        self.assertEqual(event["kind"], "rocket")
        self.assertEqual(event["user"], {"name": "送礼歌友"})
        self.assertGreater(event["expiresAtMs"], event["createdAtMs"])
        for private in (gift["id"], guest["user"]["id"], admin["user"]["id"], "guest@example.com", ADMIN):
            self.assertNotIn(private, json.dumps(event, ensure_ascii=False))
        repeated = await self.post(path, {"decision": "approved"}, admin["csrfToken"])
        self.assertFalse(repeated["changed"])
        self.assertIsNone(repeated["event"])
        self.assertEqual(self.controller.interactions.snapshot()["events"], [event])
        self.client.session.cookie_jar.clear()
        state = await (await self.client.get("/ktv/api/state")).json()
        self.assertEqual(state["interactions"]["events"], [event])
        for private in (gift["id"], guest["user"]["id"], "guest@example.com", ADMIN):
            self.assertNotIn(private, json.dumps(state, ensure_ascii=False))

    async def test_rejection_never_emits_and_cannot_be_changed_to_approval(self):
        guest = await self.login()
        gift = (await self.request_gift(guest, "carnival"))["gift"]
        admin = await self.login("admin-sub", ADMIN)
        path = "gifts/" + gift["id"] + "/decision"
        first = await self.post(path, {"decision": "rejected"}, admin["csrfToken"])
        self.assertTrue(first["changed"])
        self.assertIsNone(first["event"])
        repeated = await self.post(path, {"decision": "rejected"}, admin["csrfToken"])
        self.assertFalse(repeated["changed"])
        self.assertIsNone(repeated["event"])
        result = await self.post(path, {"decision": "approved"}, admin["csrfToken"], 409)
        self.assertEqual(result["code"], "gift_decision_conflict")
        self.assertEqual(self.controller.interactions.snapshot()["events"], [])

    async def test_concurrent_approval_has_only_one_transition_and_animation(self):
        guest = await self.login()
        gift = (await self.request_gift(guest, "carnival"))["gift"]
        admin = await self.login("admin-sub", ADMIN)
        path = "gifts/" + gift["id"] + "/decision"
        results = await asyncio.gather(*(self.post(path, {"decision": "approved"}, admin["csrfToken"])
                                         for _ in range(4)))
        self.assertEqual(sum(item["changed"] for item in results), 1)
        self.assertEqual(sum(item["event"] is not None for item in results), 1)
        self.assertEqual(len(self.controller.interactions.snapshot()["events"]), 1)

    async def test_restart_preserves_decision_and_request_dedupe_without_replaying_effect(self):
        guest = await self.login()
        gift = (await self.request_gift(guest))["gift"]
        admin = await self.login("admin-sub", ADMIN)
        path = "gifts/" + gift["id"] + "/decision"
        await self.post(path, {"decision": "approved"}, admin["csrfToken"])
        await self.client.close()
        await self.start_app()
        self.assertEqual(self.controller.interactions.snapshot()["events"], [])
        admin = await self.login("admin-sub", ADMIN)
        repeated = await self.post(path, {"decision": "approved"}, admin["csrfToken"])
        self.assertFalse(repeated["changed"])
        self.assertIsNone(repeated["event"])
        guest = await self.login()
        retry = await self.request_gift(guest)
        self.assertEqual(retry["gift"]["id"], gift["id"])
        self.assertEqual(retry["gift"]["status"], "approved")
        self.assertEqual(self.controller.interactions.snapshot()["events"], [])

    async def test_request_retry_is_idempotent_and_reused_content_conflicts(self):
        account = await self.login()
        first = await self.request_gift(account)
        repeated = await self.request_gift(account)
        self.assertEqual(repeated["gift"], first["gift"])
        result = await self.post("gifts/request", {"kind": "carnival", "requestId": "test-gift"},
                                 account["csrfToken"], 409)
        self.assertEqual(result["code"], "request_conflict")
        self.assertEqual((await self.gifts())["total"], 1)

    async def test_google_disabled_cannot_accept_browser_actor(self):
        await self.client.close()
        await self.start_app(google_enabled=False)
        self.assertEqual((await self.gifts(401))["code"], "login_required")
        for path, body in (("gifts/request", {"kind": "rocket", "requestId": "fake"}),
                           ("gifts/" + "a" * 32 + "/decision", {"decision": "approved"})):
            result = await self.post(path, dict(body, actor={"id": "fake", "email": ADMIN}), expected=401)
            self.assertEqual(result["code"], "login_required")

    async def test_unconfigured_admin_disables_requests_without_affecting_public_page(self):
        await self.client.close()
        await self.start_app(admin_email=None)
        account = await self.login()
        self.assertFalse(account["isAdmin"])
        listing = await self.gifts()
        self.assertFalse(listing["configured"])
        result = await self.post("gifts/request", {"kind": "rocket", "requestId": "disabled"},
                                 account["csrfToken"], 503)
        self.assertEqual(result["code"], "gifts_unavailable")
        self.assertEqual((await self.client.get("/ktv/api/state")).status, 200)

    async def test_storage_initialization_failure_is_isolated_and_not_disclosed(self):
        await self.client.close()
        with patch("ktv_sync.server.GiftRequests", side_effect=sqlite3.OperationalError("private database path")):
            with self.assertLogs("ktv_sync.server", level="WARNING"):
                await self.start_app()
        account = await self.login()
        self.assertFalse(account["isAdmin"])
        listing = await self.gifts(503)
        self.assertNotIn("private database path", json.dumps(listing))
        response = await self.post("gifts/request", {"kind": "rocket", "requestId": "storage-failed"},
                                   account["csrfToken"], 503)
        self.assertNotIn("private database path", json.dumps(response))
        self.assertEqual((await self.client.get("/ktv/api/state")).status, 200)
        self.assertEqual(self.controller.interactions.snapshot()["events"], [])

    async def test_failed_approval_storage_emits_nothing_and_can_be_retried(self):
        guest = await self.login()
        gift = (await self.request_gift(guest))["gift"]
        admin = await self.login("admin-sub", ADMIN)
        path = "gifts/" + gift["id"] + "/decision"
        with patch.object(self.controller.gift_requests, "decide", side_effect=sqlite3.OperationalError("private disk error")):
            with self.assertLogs("ktv_sync.server", level="WARNING"):
                failed = await self.post(path, {"decision": "approved"}, admin["csrfToken"], 503)
        self.assertNotIn("private disk error", json.dumps(failed))
        self.assertEqual(self.controller.interactions.snapshot()["events"], [])
        self.controller._gift_retry_at = 0
        self.assertEqual((await self.gifts())["items"][0]["status"], "pending")
        retry = await self.post(path, {"decision": "approved"}, admin["csrfToken"])
        self.assertTrue(retry["changed"])
        self.assertIsNotNone(retry["event"])

    async def test_response_failure_after_committed_approval_does_not_replay_on_retry(self):
        guest = await self.login()
        gift = (await self.request_gift(guest))["gift"]
        admin = await self.login("admin-sub", ADMIN)
        path = "gifts/" + gift["id"] + "/decision"
        with patch.object(self.controller.gift_requests, "list_for", side_effect=sqlite3.OperationalError("temporary read error")):
            with self.assertLogs("ktv_sync.server", level="WARNING"):
                await self.post(path, {"decision": "approved"}, admin["csrfToken"], 503)
        events = self.controller.interactions.snapshot()["events"]
        self.assertEqual(len(events), 1)
        self.controller._gift_retry_at = 0
        retry = await self.post(path, {"decision": "approved"}, admin["csrfToken"])
        self.assertFalse(retry["changed"])
        self.assertIsNone(retry["event"])
        self.assertEqual(retry["gift"]["status"], "approved")
        self.assertEqual(self.controller.interactions.snapshot()["events"], events)

    async def test_closed_database_connection_recovers_after_backoff_and_preserves_pending(self):
        account = await self.login()
        gift = (await self.request_gift(account))["gift"]
        broken = self.controller.gift_requests
        broken._db.close()
        with self.assertLogs("ktv_sync.server", level="WARNING"):
            failed = await self.gifts(503)
        self.assertEqual(failed["code"], "gifts_unavailable")
        self.assertIsNone(self.controller.gift_requests)
        self.assertEqual((await self.client.get("/ktv/api/state")).status, 200)
        self.controller._gift_retry_at = 0
        recovered = await self.gifts()
        self.assertIsNot(self.controller.gift_requests, broken)
        self.assertEqual(recovered["pendingCount"], 1)
        self.assertEqual(recovered["items"][0]["id"], gift["id"])
        self.assertEqual(recovered["items"][0]["status"], "pending")


if __name__ == "__main__":
    unittest.main()
