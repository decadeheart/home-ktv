"""Integration: Google login gates all controls without hiding public lyrics."""
import json
import sqlite3
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer
from yarl import URL

from ktv_sync.auth import CloudAuth
from ktv_sync.google_login import GoogleLogin
from ktv_sync.server import Controller, Store, make_app, now_ms


CLIENT_ID = "1234567890-ktvtest.apps.googleusercontent.com"
SONG = {"provider": "netease", "id": "108138", "title": "原创测试", "artist": "测试歌手", "durationMs": 100000}


class Catalog:
    async def search_songs(self, query):
        return [SONG]

    async def search(self, *args):
        return []


class GoogleAPITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.claims = {}
        def verifier(token, client_id):
            if token != "eyJhbGciOiJSUzI1NiJ9.eyJ0ZXN0Ijp0cnVlfQ.signature" or client_id != CLIENT_ID:
                raise ValueError("invalid token")
            return dict(self.claims)
        self.google = GoogleLogin(Path(self.temp.name), CLIENT_ID, base_path="/ktv", secure=False, verifier=verifier)
        self.controller = Controller(None, Catalog(), Store(Path(self.temp.name)))
        self.cloud = CloudAuth(None, "publisher-" + "p" * 30, "https://ktv.test", "/ktv")
        self.client = TestClient(TestServer(make_app(self.controller, start_poller=False, base_path="/ktv",
                                                   cloud_auth=self.cloud, google_login=self.google)),
                                 headers={"Host": "ktv.test"}, cookie_jar=CookieJar(unsafe=True))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def login(self, sub="alice-google-sub", email="alice@example.com", name="同名用户"):
        response = await self.client.post("/ktv/api/auth/google/challenge", json={})
        self.assertEqual(response.status, 200, await response.text())
        challenge = await response.json()
        self.claims = {"sub": sub, "email": email, "name": name, "email_verified": True,
                       "aud": CLIENT_ID, "iss": "https://accounts.google.com", "nonce": challenge["nonce"],
                       "iat": int(time.time()), "exp": int(time.time()) + 3600}
        response = await self.client.post("/ktv/api/auth/google", json={"credential": "eyJhbGciOiJSUzI1NiJ9.eyJ0ZXN0Ijp0cnVlfQ.signature", "csrfToken": challenge["csrfToken"]})
        self.assertEqual(response.status, 200, await response.text())
        result = await response.json()
        self.assertEqual(result["user"]["email"], email)
        return result

    async def post(self, endpoint, values, csrf, status=200):
        response = await self.client.post("/ktv/api/" + endpoint, json=values, headers={"X-KTV-CSRF": csrf})
        self.assertEqual(response.status, status, await response.text())
        return await response.json()

    async def test_guest_can_watch_but_all_alternate_control_routes_require_login(self):
        for path in ("/", "/api/state", "/api/clock", "/api/info", "/api/account", "/api/playback-history", "/api/playback-history/random"):
            self.assertEqual((await self.client.get("/ktv" + path)).status, 200)
        websocket = await self.client.ws_connect("/ktv/ws")
        self.assertEqual((await websocket.receive_json())["type"], "state")
        await websocket.close()
        paths = ("songs/search", "queue/add", "queue/remove", "queue/move", "interactions", "control/play", "control/next", "control/pause", "control/resume", "control/auto-next",
                 "lyrics/search", "lyrics/select", "lyrics/import", "settings", "reconnect")
        for path in paths:
            response = await self.client.post("/ktv/api/" + path, json={"email": "pretend@gmail.com"})
            self.assertEqual(response.status, 401, path)
            self.assertEqual((await response.json())["code"], "login_required")
        self.assertEqual((await self.client.get("/ktv/api/account/history")).status, 401)

    async def test_public_playback_history_registers_replay_without_bypassing_login(self):
        self.controller.playback_history.import_records([
            dict(SONG, songId=SONG["id"], confirmed=True, playedAtMs=1793630000000,
                 email="never-public@example.com", actor={"email": "never-public@example.com"}),
            {"confirmed": True, "title": "较早歌曲", "artist": "测试歌手"},
        ])
        response = await self.client.get("/ktv/api/playback-history")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        archive = await response.json()
        self.assertEqual(archive["total"], 2)
        self.assertEqual(archive["items"][0]["songId"], SONG["id"])
        self.assertIsNone(archive["items"][1]["lastPlayedAtMs"])
        self.assertNotIn("email", json.dumps(archive))
        for path in ("queue/add", "control/play"):
            result = await self.client.post("/ktv/api/" + path, json={"songId": SONG["id"], "requestId": "from-history"})
            self.assertEqual(result.status, 401)
        account = await self.login()
        result = await self.post("queue/add", {"songId": SONG["id"], "requestId": "from-history"}, account["csrfToken"])
        self.assertEqual(result["songControl"]["queue"][0]["title"], SONG["title"])
        # Merely requesting a song must never create another playback entry.
        self.assertEqual((await (await self.client.get("/ktv/api/playback-history")).json())["total"], 2)

    async def test_public_playback_pagination_search_and_bad_cursors(self):
        self.controller.playback_history.import_records([
            {"confirmed": True, "title": "歌名%02d" % i, "artist": "歌手", "playedAtMs": 1793630000000 + i}
            for i in range(43)
        ])
        first = await (await self.client.get("/ktv/api/playback-history")).json()
        self.assertEqual(len(first["items"]), 40)
        second = await (await self.client.get("/ktv/api/playback-history", params={"before": first["nextCursor"]})).json()
        self.assertEqual(len(second["items"]), 3)
        self.assertIsNone(second["nextCursor"])
        self.assertEqual(len({i["id"] for i in first["items"] + second["items"]}), 43)
        found = await (await self.client.get("/ktv/api/playback-history", params={"query": "歌名42"})).json()
        self.assertEqual(found["total"], 1)
        for params in ({"limit": "0"}, {"limit": "101"}, {"limit": "1.2"}, {"limit": "-1"},
                       {"before": "invalid"}, {"query": "x" * 201}, {"before": first["nextCursor"], "query": "other"}):
            response = await self.client.get("/ktv/api/playback-history", params=params)
            self.assertEqual(response.status, 400, await response.text())

    async def test_random_history_suggests_without_mutation_and_registers_explicit_add(self):
        history = self.controller.playback_history
        history.import_records([
            dict(SONG, songId=SONG["id"], confirmed=True, playedAtMs=1793630000000,
                 email="never-public@example.com"),
            {"confirmed": True, "title": "较早歌曲", "artist": "测试歌手"},
        ])
        writes = history._db.total_changes
        before = self.controller.song_control.snapshot()
        with patch("ktv_sync.playback_history.secrets.randbelow", return_value=0):
            response = await self.client.get("/ktv/api/playback-history/random")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        picked = await response.json()
        self.assertEqual(set(picked), {"item", "total", "revision"})
        self.assertEqual(picked["total"], 2)
        self.assertEqual(picked["item"]["songId"], SONG["id"])
        self.assertNotIn("email", json.dumps(picked))
        self.assertEqual(history._db.total_changes, writes)
        self.assertEqual(self.controller.song_control.snapshot(), before)
        self.assertIn(SONG["id"], self.controller.song_control.catalog)
        with patch("ktv_sync.playback_history.secrets.randbelow", return_value=0) as draw:
            reroll = await self.client.get("/ktv/api/playback-history/random", params={"exclude": picked["item"]["id"]})
        draw.assert_called_once_with(1)
        self.assertIsNone((await reroll.json())["item"]["songId"])
        self.assertEqual(history._db.total_changes, writes)
        self.assertEqual(self.controller.song_control.snapshot(), before)
        for path in ("queue/add", "control/play"):
            response = await self.client.post("/ktv/api/" + path, json={"songId": SONG["id"], "requestId": "random-choice"})
            self.assertEqual(response.status, 401)
        account = await self.login()
        response = await self.client.post("/ktv/api/queue/add", json={"songId": SONG["id"], "requestId": "random-choice"})
        self.assertEqual(response.status, 403)
        result = await self.post("queue/add", {"songId": SONG["id"], "requestId": "random-choice"}, account["csrfToken"])
        self.assertEqual(result["songControl"]["queue"][0]["title"], SONG["title"])
        self.assertEqual(history.summary()["total"], 2)

    async def test_random_history_empty_bad_exclusions_and_unavailable_archive(self):
        response = await self.client.get("/ktv/api/playback-history/random")
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), {"item": None, "total": 0, "revision": 0})
        for exclude in ("", "short", "A" * 64, "' OR 1=1 --"):
            response = await self.client.get("/ktv/api/playback-history/random", params={"exclude": exclude})
            self.assertEqual(response.status, 400)
        response = await self.client.get("/ktv/api/playback-history/random", params=[("exclude", "a" * 64), ("exclude", "b" * 64)])
        self.assertEqual(response.status, 400)
        with patch.object(self.controller.playback_history, "random_song", side_effect=sqlite3.OperationalError("private disk error")):
            with self.assertLogs("ktv_sync.server", level="WARNING"):
                response = await self.client.get("/ktv/api/playback-history/random")
            self.assertEqual(response.status, 503)
            self.assertNotIn("private disk error", await response.text())
        with patch.object(self.controller, "playback_history", None), patch.object(self.controller, "_open_playback_history"):
            response = await self.client.get("/ktv/api/playback-history/random")
            self.assertEqual(response.status, 503)
        self.assertEqual((await self.client.get("/ktv/api/state")).status, 200)

    async def test_phone_playback_creates_public_archive_but_paused_or_queued_does_not(self):
        moment = now_ms()
        sample = {"trackKey": "actual", "title": "实际播放歌曲", "artist": "测试歌手", "state": "PAUSED",
                  "active": True, "speed": 1, "estimatedPositionMs": 1000, "serverTimeMs": moment,
                  "syncStatus": "estimated"}
        await self.controller.apply_sample(sample)
        self.assertEqual(self.controller.snapshot()["playbackHistory"]["total"], 0)
        await self.controller.apply_sample(dict(sample, state="PLAYING", serverTimeMs=moment + 1))
        archive = await (await self.client.get("/ktv/api/playback-history")).json()
        self.assertEqual(archive["total"], 1)
        self.assertEqual(archive["items"][0]["title"], sample["title"])
        self.assertAlmostEqual(archive["items"][0]["lastPlayedAtMs"], time.time() * 1000, delta=3000)
        self.assertEqual(self.controller.snapshot()["playbackHistory"]["total"], 1)
        self.assertNotIn("items", self.controller.snapshot()["playbackHistory"])

    async def test_archive_disk_errors_do_not_interrupt_live_lyrics(self):
        sample = {"trackKey": "actual", "title": "实际播放歌曲", "artist": "测试歌手", "state": "PLAYING",
                  "active": True, "speed": 1, "estimatedPositionMs": 1000, "serverTimeMs": now_ms()}
        with patch.object(self.controller.playback_history, "observe", side_effect=sqlite3.OperationalError("disk full")):
            with self.assertLogs("ktv_sync.server", level="WARNING"):
                await self.controller.apply_sample(sample)
        self.assertEqual(self.controller.snapshot()["track"]["title"], sample["title"])
        self.assertEqual(self.controller.snapshot()["connection"]["status"], "connected")
        self.assertFalse(self.controller.snapshot()["playbackHistory"]["available"])
        self.controller._history_retry_at = 0
        await self.controller.apply_sample(dict(sample, serverTimeMs=sample["serverTimeMs"] + 1))
        self.assertTrue(self.controller.snapshot()["playbackHistory"]["available"])
        self.assertEqual(self.controller.snapshot()["playbackHistory"]["total"], 1)
        with patch.object(self.controller.playback_history, "page", side_effect=sqlite3.OperationalError("unavailable")):
            with self.assertLogs("ktv_sync.server", level="WARNING"):
                response = await self.client.get("/ktv/api/playback-history")
            self.assertEqual(response.status, 503)
            self.assertNotIn("disk", await response.text())

    async def test_archive_initialization_failure_is_isolated_and_retried(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch("ktv_sync.server.PlaybackHistory", side_effect=sqlite3.OperationalError("unavailable")):
                with self.assertLogs("ktv_sync.server", level="WARNING"):
                    controller = Controller(None, Catalog(), Store(Path(directory)))
            try:
                self.assertFalse(controller.snapshot()["playbackHistory"]["available"])
                self.assertIsNone(controller.error)
                controller._history_retry_at = 0
                controller._open_playback_history()
                self.assertTrue(controller.snapshot()["playbackHistory"]["available"])
            finally:
                await controller.close()

    async def test_archive_summary_recovers_after_committed_observation(self):
        sample = {"trackKey": "actual", "title": "实际播放歌曲", "artist": "测试歌手", "state": "PLAYING",
                  "active": True, "speed": 1, "estimatedPositionMs": 1000, "serverTimeMs": now_ms()}
        with patch.object(self.controller.playback_history, "summary", side_effect=sqlite3.OperationalError("temporary read error")):
            with self.assertLogs("ktv_sync.server", level="WARNING"):
                await self.controller.apply_sample(sample)
        self.assertEqual(self.controller.snapshot()["playbackHistory"]["total"], 0)
        self.assertEqual(self.controller.playback_history.summary()["total"], 1)
        self.controller._history_retry_at = 0
        await self.controller.apply_sample(dict(sample, serverTimeMs=sample["serverTimeMs"] + 1))
        self.assertEqual(self.controller.snapshot()["playbackHistory"]["total"], 1)
        self.assertTrue(self.controller.snapshot()["playbackHistory"]["available"])

    async def test_logged_in_actor_is_attached_without_email_leaking_to_public_state(self):
        account = await self.login()
        csrf = account["csrfToken"]
        await self.post("songs/search", {"query": "测试"}, csrf)
        response = await self.post("queue/add", {"songId": SONG["id"], "requestId": "shared-request",
                                                 "actor": {"id": "fake", "email": "forged@gmail.com"}}, csrf)
        entry = response["songControl"]["queue"][0]
        self.assertEqual(entry["requestedBy"]["id"], account["user"]["id"])
        self.assertNotIn("alice@example.com", json.dumps(response))
        self.assertNotIn("forged@gmail.com", json.dumps(response))
        history = await (await self.client.get("/ktv/api/account/history")).json()
        self.assertEqual(len(history["items"]), 1)
        self.assertEqual(history["items"][0]["song"]["id"], SONG["id"])
        own = await (await self.client.get("/ktv/api/account")).json()
        self.assertEqual(own["user"]["email"], "alice@example.com")
        await self.post("auth/google/logout", {}, csrf)
        public = await (await self.client.get("/ktv/api/state")).json()
        self.assertNotIn("alice@example.com", json.dumps(public))
        self.assertEqual(public["songControl"]["queue"][0]["requestedBy"]["id"], account["user"]["id"])
        await self.post("songs/search", {"query": "测试"}, csrf, 401)

    async def test_csrf_and_origin_are_enforced_even_with_valid_login(self):
        account = await self.login()
        for csrf in ("", "wrong"):
            for endpoint in ("songs/search", "control/pause", "control/resume"):
                result = await self.post(endpoint, {"query": "测试", "requestId": "csrf-protected"}, csrf, 403)
                self.assertEqual(result["code"], "csrf_invalid")
        for endpoint in ("control/pause", "control/resume"):
            result = await self.post(endpoint, {"requestId": "offline-control"}, account["csrfToken"], 409)
            self.assertEqual(result["code"], "control_unavailable")
        response = await self.client.post("/ktv/api/queue/add", json={},
                                          headers={"Origin": "https://evil.test", "X-KTV-CSRF": account["csrfToken"]})
        self.assertEqual(response.status, 403)
        self.assertEqual((await self.client.post("/ktv/api/ingest", json={})).status, 401)
        response = await self.client.post("/ktv/api/songs/search", json={"query": "test"},
                                          headers={"Authorization": "Bearer " + self.cloud.publisher_token})
        self.assertEqual(response.status, 403)  # Publishing key alone doesn't supply a user/CSRF.

    async def test_publisher_credentials_without_session_cannot_impersonate_google_account(self):
        self.assertIsNone((await (await self.client.get("/ktv/api/account")).json())["user"])
        headers = {"Authorization": "Bearer " + self.cloud.publisher_token,
                   "X-KTV-CSRF": "pretend-session-csrf"}
        for path in ("songs/search", "queue/add", "queue/remove", "queue/move", "interactions", "control/play", "control/next", "control/pause", "control/resume", "control/auto-next"):
            response = await self.client.post("/ktv/api/" + path,
                                              json={"query": "测试", "songId": SONG["id"],
                                                    "actor": {"id": "fake", "email": "pretend@example.com"}},
                                              headers=headers)
            self.assertEqual(response.status, 401, path)
            self.assertEqual((await response.json())["code"], "login_required")
        response = await self.client.get("/ktv/api/account/history", headers=headers)
        self.assertEqual(response.status, 401)
        self.assertEqual((await response.json())["code"], "login_required")
        self.assertEqual(self.controller.song_control.snapshot()["queue"], [])

    async def test_encoded_routes_preserve_account_csrf_and_publisher_boundaries(self):
        paths = ("/ktv/api/queue/%61dd", "/ktv/api/control/%70lay", "/ktv/api/lyrics/%73elect",
                 "/ktv/api/queue/%6dove", "/ktv/api/%69nteractions",
                 "/ktv/api/control/%70ause", "/ktv/api/control/%72esume")
        for path in paths:
            response = await self.client.post(URL(path, encoded=True), json={})
            self.assertEqual(response.status, 401, path)
            self.assertEqual((await response.json())["code"], "login_required")
        response = await self.client.get(URL("/ktv/api/account/%68istory", encoded=True))
        self.assertEqual(response.status, 401)
        self.assertEqual((await response.json())["code"], "login_required")
        account = await self.login()
        for path in paths:
            response = await self.client.post(URL(path, encoded=True), json={})
            self.assertEqual(response.status, 403, path)
            self.assertEqual((await response.json())["code"], "csrf_invalid")
        # A valid Google account and its CSRF cannot replace the bridge key.
        response = await self.client.post(URL("/ktv/api/%69ngest", encoded=True), json={},
                                          headers={"X-KTV-CSRF": account["csrfToken"]})
        self.assertEqual(response.status, 401)
        self.assertEqual((await response.json())["code"], "unauthorized")

    async def test_auto_next_setting_requires_account_and_csrf_and_is_shared(self):
        account = await self.login()
        await self.post("control/auto-next", {"enabled": True}, "", 403)
        enabled = await self.post("control/auto-next", {"enabled": True}, account["csrfToken"])
        self.assertTrue(enabled["songControl"]["autoNext"]["enabled"])
        await self.post("auth/google/logout", {}, account["csrfToken"])
        state = await (await self.client.get("/ktv/api/state")).json()
        self.assertTrue(state["songControl"]["autoNext"]["enabled"])
        await self.post("control/auto-next", {"enabled": False}, account["csrfToken"], 401)
        self.assertTrue(self.controller.song_control.snapshot()["autoNext"]["enabled"])

    async def test_different_accounts_cannot_claim_each_others_request_or_read_history(self):
        alice = await self.login()
        await self.post("songs/search", {"query": "测试"}, alice["csrfToken"])
        await self.post("queue/add", {"songId": SONG["id"], "requestId": "same-request"}, alice["csrfToken"])
        await self.post("auth/google/logout", {}, alice["csrfToken"])
        bob = await self.login(sub="bob-google-sub", email="bob@example.com")
        self.assertNotEqual(bob["user"]["id"], alice["user"]["id"])
        history = await (await self.client.get("/ktv/api/account/history?userId=" + alice["user"]["id"])).json()
        self.assertEqual(history["items"], [])
        added = await self.post("queue/add", {"songId": SONG["id"], "requestId": "same-request"}, bob["csrfToken"])
        self.assertEqual(len(added["songControl"]["queue"]), 2)
        self.assertEqual(added["songControl"]["queue"][0]["requestedBy"]["id"], alice["user"]["id"])
        self.assertEqual(added["songControl"]["queue"][1]["requestedBy"]["id"], bob["user"]["id"])
        self.assertEqual(len((await (await self.client.get("/ktv/api/account/history")).json())["items"]), 1)

    async def test_account_response_is_private_not_cached_and_popup_headers_allow_google(self):
        account = await self.login()
        response = await self.client.get("/ktv/api/account")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.headers["Referrer-Policy"], "strict-origin-when-cross-origin")
        self.assertEqual(response.headers["Cross-Origin-Opener-Policy"], "same-origin-allow-popups")
        body = await response.json()
        self.assertTrue(body["required"])
        self.assertTrue(body["configured"])
        self.assertEqual(body["user"], account["user"])
        self.assertNotIn("eyJhbGciOiJSUzI1NiJ9.eyJ0ZXN0Ijp0cnVlfQ.signature", json.dumps(body))

    async def receive_matching(self, websocket, predicate):
        for _ in range(30):
            state = await websocket.receive_json(timeout=3)
            if predicate(state):
                return state
        self.fail("matching shared state was not broadcast")

    async def test_reordering_is_shared_persistent_and_preserves_original_requesters(self):
        alice = await self.login()
        self.controller.song_control.register_songs([SONG, dict(SONG, id="22", title="第二首")])
        first = await self.post("queue/add", {"songId": SONG["id"], "requestId": "first"}, alice["csrfToken"])
        second = await self.post("queue/add", {"songId": "22", "requestId": "second"}, alice["csrfToken"])
        original = second["songControl"]["queue"]
        await self.post("auth/google/logout", {}, alice["csrfToken"])
        bob = await self.login(sub="bob-sub", email="bob@example.com", name="另一位歌友")
        move = {"entryId": original[1]["entryId"], "direction": "top", "requestId": "move-1"}
        await self.post("queue/move", move, "", 403)
        websocket = await self.client.ws_connect("/ktv/ws")
        await websocket.receive_json()
        result = await self.post("queue/move", move, bob["csrfToken"])
        expected = [original[1], original[0]]
        self.assertEqual(result["songControl"]["queue"], expected)
        shared = await self.receive_matching(websocket, lambda s: s["songControl"]["queue"] == expected)
        self.assertIsNone(shared["songControl"]["command"])
        self.assertFalse(shared["songControl"]["available"])  # Offline organisation is allowed.
        self.assertEqual(Store(Path(self.temp.name)).values["songQueue"], expected)
        duplicate = await self.post("queue/move", move, bob["csrfToken"])
        self.assertEqual(duplicate["songControl"]["queue"], expected)
        self.assertEqual((await (await self.client.get("/ktv/api/account/history")).json())["items"], [])
        await websocket.close()

    async def test_interactions_broadcast_to_two_viewers_and_use_verified_identity(self):
        account = await self.login(name="花花")
        viewer1 = await self.client.ws_connect("/ktv/ws")
        viewer2 = await self.client.ws_connect("/ktv/ws")
        await viewer1.receive_json()
        await viewer2.receive_json()
        body = {"kind": "flower", "requestId": "flower-1", "text": "fake text",
                "actor": {"id": "fake", "name": "冒充用户", "email": "fake@example.com"}}
        await self.post("interactions", body, "", 403)
        sent = await self.post("interactions", body, account["csrfToken"])
        event = sent["event"]
        self.assertEqual(event["user"], {"name": "花花"})
        self.assertEqual(event["kind"], "flower")
        self.assertEqual(sent["interactions"]["sessionId"], self.controller.session_id)
        self.assertNotIn("fake", json.dumps(sent))
        self.assertNotIn("alice@example.com", json.dumps(sent))
        for ws in (viewer1, viewer2):
            state = await self.receive_matching(ws, lambda s: s["interactions"]["latestSeq"] == event["seq"])
            self.assertEqual(state["interactions"]["events"], [event])
            self.assertIsNone(state["songControl"]["command"])
            self.assertEqual(state["songControl"]["queue"], [])
            await ws.close()
        duplicate = await self.post("interactions", body, account["csrfToken"])
        self.assertEqual(duplicate["event"], event)
        self.assertEqual(len(duplicate["interactions"]["events"]), 1)
        await self.post("auth/google/logout", {}, account["csrfToken"])
        public = await (await self.client.get("/ktv/api/state")).json()
        self.assertEqual(public["interactions"]["events"], [event])
        await self.post("interactions", dict(body, requestId="flower-2"), account["csrfToken"], 401)

    async def test_blessing_validation_limits_expiry_and_retry_do_not_replay(self):
        account = await self.login(name="祝福歌友")
        current = [10000.0]
        self.controller.interactions.clock = lambda: current[0]
        csrf = account["csrfToken"]
        for invalid in ([], {"kind": "invalid", "requestId": "bad"},
                        {"kind": "blessing", "text": "x" * 61, "requestId": "bad"}):
            await self.post("interactions", invalid, csrf, 400)
        body = {"kind": "blessing", "text": "生日快乐！<img onerror=alert(1)>", "requestId": "wish-1"}
        sent = await self.post("interactions", body, csrf)
        self.assertEqual(sent["event"]["text"], body["text"])
        await self.post("interactions", dict(body, requestId="wish-2"), csrf, 429)
        await self.post("interactions", dict(body, text="换一句"), csrf, 409)
        current[0] += 16000
        state = await (await self.client.get("/ktv/api/state")).json()
        self.assertEqual(state["interactions"]["events"], [])
        retry = await self.post("interactions", body, csrf)
        self.assertEqual(retry["event"], sent["event"])
        self.assertEqual(retry["interactions"]["events"], [])
        self.assertEqual(retry["interactions"]["latestSeq"], sent["event"]["seq"])
        second = await self.post("interactions", dict(body, requestId="wish-3"), csrf)
        self.assertEqual(second["event"]["seq"], sent["event"]["seq"] + 1)
        self.assertNotIn("interactions", Store(Path(self.temp.name)).values)
