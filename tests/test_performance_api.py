"""Performance metadata stays separate from identity and confirmed playback."""
import asyncio
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch, AsyncMock

from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer

from ktv_sync.auth import CloudAuth
from ktv_sync.google_login import GoogleLogin
from ktv_sync.server import Controller, Store, make_app, now_ms


CLIENT_ID = "1234567890-performancetest.apps.googleusercontent.com"
TOKEN = "eyJhbGciOiJSUzI1NiJ9.eyJ0ZXN0Ijp0cnVlfQ.signature"
SONG = {"provider": "netease", "id": "108138", "title": "测试歌曲", "artist": "测试歌手", "durationMs": 180000}
PERFORMANCE = {"singers": ["合唱甲", "合唱乙"], "dedication": "愿你今天也有好心情"}


class Catalog:
    async def search_songs(self, query):
        return [dict(SONG)]

    async def search(self, *args):
        return []


class PerformanceAPITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.claims = {}
        await self.start_app()

    async def start_app(self):
        def verifier(token, client_id):
            if token != TOKEN or client_id != CLIENT_ID:
                raise ValueError("invalid test credential")
            return dict(self.claims)

        self.google = GoogleLogin(Path(self.temp.name), CLIENT_ID, base_path="/ktv", secure=False, verifier=verifier)
        self.controller = Controller(None, Catalog(), Store(Path(self.temp.name)))
        self.videos = AsyncMock()
        self.videos.with_scenery.side_effect = lambda track, result, lyrics=None: result
        self.videos.resolve.return_value = {"status": "background", "choices": []}
        self.controller.song_control.register_songs([SONG])
        self.cloud = CloudAuth(None, "publisher-" + "p" * 30, "https://ktv.test", "/ktv")
        self.client = TestClient(TestServer(make_app(self.controller, start_poller=False, base_path="/ktv",
                                                   cloud_auth=self.cloud, google_login=self.google, mv_manager=self.videos)),
                                 headers={"Host": "ktv.test"}, cookie_jar=CookieJar(unsafe=True))
        await self.client.start_server()
        self.sequence = 0

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def login(self, sub="alice-sub", email="alice@example.com", name="真实点歌人"):
        self.client.session.cookie_jar.clear()
        response = await self.client.post("/ktv/api/auth/google/challenge", json={})
        self.assertEqual(response.status, 200, await response.text())
        challenge = await response.json()
        self.claims = {"sub": sub, "email": email, "name": name, "email_verified": True,
                       "aud": CLIENT_ID, "iss": "https://accounts.google.com", "nonce": challenge["nonce"],
                       "iat": int(time.time()), "exp": int(time.time()) + 3600}
        response = await self.client.post("/ktv/api/auth/google", json={"credential": TOKEN, "csrfToken": challenge["csrfToken"]})
        self.assertEqual(response.status, 200, await response.text())
        return await response.json()

    async def post(self, path, body, account=None, expected=200):
        headers = {"X-KTV-CSRF": account["csrfToken"]} if account else {}
        response = await self.client.post("/ktv/api/" + path, json=body, headers=headers)
        self.assertEqual(response.status, expected, await response.text())
        return await response.json()

    async def ingest(self, receipt=None, title="上一首", state="PLAYING", updated=1,
                     position=300, expected=200, extras=None):
        self.sequence += 1
        payload = {"schemaVersion": 1, "bridgeId": "bridge-test", "sequence": self.sequence,
                   "serverSessionId": self.controller.session_id, "capturedServerTimeMs": now_ms(),
                   "sampleAgeMs": 0, "clockAgeMs": 10, "clockRttMs": 10,
                   "controlCapabilities": ["play-song-v1"], "controlReceipt": receipt,
                   "sample": {"trackKey": title, "title": title, "artist": SONG["artist"], "album": None,
                              "durationMs": None, "state": state, "active": True, "speed": 1,
                              "estimatedPositionMs": position, "rawPositionMs": 0, "rawUpdatedMs": updated,
                              "sampleRttMs": 10, "syncStatus": "estimated"}}
        payload.update(extras or {})
        response = await self.client.post("/ktv/api/ingest", json=payload,
                                          headers={"Authorization": "Bearer " + self.cloud.publisher_token})
        self.assertEqual(response.status, expected, await response.text())
        return await response.json()

    def events(self):
        return self.controller.interactions.snapshot()["events"]

    async def start_queued(self, account, performance=PERFORMANCE):
        result = await self.post("queue/add", {"songId": SONG["id"], "requestId": "queue-one",
                                               "performance": performance}, account)
        entry = result["songControl"]["queue"][0]
        await self.ingest()
        await self.post("control/next", {"requestId": "play-one"}, account)
        delivery = await self.ingest()
        return entry, delivery["command"]

    async def receive_then_confirm(self, command):
        receipt = {"id": command["id"], "status": "dispatched", "message": "已发送"}
        await self.ingest(receipt, title=SONG["title"], updated=2)
        self.assertEqual(self.events(), [])
        await asyncio.sleep(.002)
        await self.ingest(title=SONG["title"], updated=2, position=400)

    async def test_names_are_display_metadata_and_never_replace_verified_owner(self):
        account = await self.login()
        result = await self.post("queue/add", {
            "songId": SONG["id"], "requestId": "on-behalf",
            "performance": {"singers": [" 合唱甲\n", "合唱\x00乙"], "dedication": "  祝你\n开心  "},
            "actor": {"id": "forged", "name": "假身份", "email": "forged@example.com"},
            "requestedBy": {"id": "forged"}}, account)
        entry = result["songControl"]["queue"][0]
        self.assertEqual(entry["performance"], {"singers": ["合唱甲", "合唱乙"], "dedication": "祝你 开心"})
        self.assertEqual(entry["requestedBy"]["id"], account["user"]["id"])
        self.assertEqual(entry["requestedBy"]["name"], "真实点歌人")
        self.assertNotIn("alice@example.com", json.dumps(result))
        self.assertNotIn("forged@example.com", json.dumps(result))
        history = await (await self.client.get("/ktv/api/account/history")).json()
        self.assertEqual(history["items"][0]["performance"], entry["performance"])
        self.assertEqual(self.events(), [])

    async def test_invalid_performance_is_rejected_before_any_queue_or_command_mutation(self):
        account = await self.login()
        bad_values = (["name"], {"singers": "name"}, {"singers": ["a", "b", "c"]},
                      {"singers": [" "]}, {"singers": ["字" * 33]}, {"dedication": "字" * 61},
                      {"dedication": 1}, {"singers": ["a"], "isAdmin": True})
        for index, value in enumerate(bad_values):
            for endpoint in ("queue/add", "control/play"):
                with self.subTest(value=value, endpoint=endpoint):
                    result = await self.post(endpoint, {"songId": SONG["id"], "requestId": "bad-%d" % index,
                                                        "performance": value}, account, 400)
                    self.assertEqual(result["code"], "invalid_performance")
        self.assertEqual(self.controller.song_control.queue, [])
        self.assertIsNone(self.controller.song_control.command)
        self.assertEqual(self.events(), [])

    async def test_request_id_includes_performance_and_is_scoped_to_real_account(self):
        alice = await self.login()
        body = {"songId": SONG["id"], "requestId": "same-id", "performance": PERFORMANCE}
        first = await self.post("queue/add", body, alice)
        repeated = await self.post("queue/add", body, alice)
        self.assertEqual(repeated["songControl"]["queue"], first["songControl"]["queue"])
        result = await self.post("queue/add", dict(body, performance={"singers": ["别人"]}), alice, 409)
        self.assertEqual(result["code"], "idempotency_conflict")
        bob = await self.login("bob-sub", "bob@example.com", "真实操作者")
        second = await self.post("queue/add", body, bob)
        queue = second["songControl"]["queue"]
        self.assertEqual(len(queue), 2)
        self.assertEqual(queue[0]["requestedBy"]["id"], alice["user"]["id"])
        self.assertEqual(queue[1]["requestedBy"]["id"], bob["user"]["id"])

    async def test_playing_queue_entry_keeps_original_performance_and_owner(self):
        alice = await self.login()
        queued = await self.post("queue/add", {"songId": SONG["id"], "requestId": "owner-order",
                                                "performance": PERFORMANCE}, alice)
        entry = queued["songControl"]["queue"][0]
        bob = await self.login("bob-sub", "bob@example.com", "真实操作者")
        await self.ingest()
        played = await self.post("control/play", {"songId": SONG["id"], "entryId": entry["entryId"],
                                                   "requestId": "operator-play",
                                                   "performance": {"singers": ["恶意改名"], "dedication": "恶意替换"}}, bob)
        command = played["songControl"]["command"]
        self.assertEqual(command["performance"], PERFORMANCE)
        self.assertEqual(command["requestedBy"]["id"], alice["user"]["id"])
        self.assertEqual(command["operatedBy"]["id"], bob["user"]["id"])
        delivery = (await self.ingest())["command"]
        self.assertNotIn("performance", delivery)
        self.assertNotIn("真实操作者", json.dumps(delivery, ensure_ascii=False))
        await self.receive_then_confirm(delivery)
        event = self.events()[0]
        self.assertEqual(event["user"], {"name": "真实点歌人"})
        self.assertEqual(event["singers"], PERFORMANCE["singers"])
        self.assertEqual(event["text"], PERFORMANCE["dedication"])

    async def test_dedication_waits_for_receipt_and_later_matching_playing_sample(self):
        account = await self.login()
        entry, command = await self.start_queued(account)
        self.assertEqual(self.events(), [])
        # A target song in the payload alone cannot confirm execution.
        await self.ingest(title=SONG["title"], updated=2)
        self.assertEqual(self.controller.song_control.command["status"], "sent")
        self.assertEqual(self.events(), [])
        receipt = {"id": command["id"], "status": "dispatched"}
        await self.ingest(receipt, title=SONG["title"], state="PAUSED", updated=2)
        await asyncio.sleep(.002)
        await self.ingest(title=SONG["title"], state="PAUSED", updated=2)
        self.assertEqual(self.events(), [])
        self.assertEqual(len(self.controller.song_control.queue), 1)
        await self.ingest(title=SONG["title"], updated=2)
        self.assertEqual(self.controller.song_control.command["status"], "succeeded")
        self.assertEqual(self.controller.song_control.queue, [])
        event = self.events()[0]
        self.assertEqual(event["kind"], "dedication")
        self.assertEqual(event["text"], PERFORMANCE["dedication"])
        self.assertEqual(event["song"], {"title": SONG["title"], "artist": SONG["artist"]})
        self.assertEqual(set(event["user"]), {"name"})
        # Subtracting float timestamps may round just above the exact 15 s TTL.
        # Allow only 1 ns of arithmetic error (one millionth of a millisecond).
        self.assertLessEqual(event["expiresAtMs"] - event["createdAtMs"], 15000 + 1e-6)
        for private in (account["user"]["id"], "alice@example.com", command["id"], entry["entryId"]):
            self.assertNotIn(private, json.dumps(event))
        websocket = await self.client.ws_connect("/ktv/ws")
        self.assertEqual((await websocket.receive_json())["interactions"]["events"], [event])
        await websocket.close()

    async def test_same_song_anchor_refresh_far_into_old_song_does_not_emit(self):
        account = await self.login()
        await self.ingest(title=SONG["title"], position=120000)
        await self.post("control/play", {"songId": SONG["id"], "requestId": "repeat-song",
                                         "performance": PERFORMANCE}, account)
        command = (await self.ingest(title=SONG["title"], position=120000))["command"]
        await self.ingest({"id": command["id"], "status": "dispatched"}, title=SONG["title"], updated=2, position=120000)
        await asyncio.sleep(.002)
        await self.ingest(title=SONG["title"], updated=2, position=120300)
        self.assertEqual(self.events(), [])
        self.assertEqual(self.controller.song_control.command["status"], "sent")
        await self.ingest(title=SONG["title"], updated=3, position=400)
        self.assertEqual(len(self.events()), 1)

    async def test_failed_phone_receipt_preserves_queue_and_never_emits(self):
        account = await self.login()
        entry, command = await self.start_queued(account)
        await self.ingest({"id": command["id"], "status": "failed", "message": "未能打开"})
        await self.ingest(title=SONG["title"], updated=2)
        self.assertEqual(self.controller.song_control.command["status"], "failed")
        self.assertEqual(self.controller.song_control.queue[0]["entryId"], entry["entryId"])
        self.assertEqual(self.events(), [])

    async def test_confirmation_storage_failure_emits_nothing_until_persistent_success(self):
        account = await self.login()
        entry, command = await self.start_queued(account)
        await self.ingest({"id": command["id"], "status": "dispatched"}, title=SONG["title"], updated=2)
        await asyncio.sleep(.002)
        with patch.object(self.controller.store, "save", side_effect=OSError("test storage unavailable")):
            result = await self.ingest(title=SONG["title"], updated=2, expected=503)
        self.assertEqual(result["code"], "storage_error")
        self.assertEqual(self.controller.song_control.command["status"], "sent")
        self.assertEqual(self.controller.song_control.queue[0]["entryId"], entry["entryId"])
        self.assertEqual(self.events(), [])
        await self.ingest(title=SONG["title"], updated=2)
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.controller.song_control.command["status"], "succeeded")
        await self.ingest(title=SONG["title"], updated=2)
        self.assertEqual(len(self.events()), 1)

    async def test_duplicate_observation_request_retry_and_restart_do_not_repeat_dedication(self):
        account = await self.login()
        _, command = await self.start_queued(account)
        await self.receive_then_confirm(command)
        original = self.events()
        self.assertEqual(len(original), 1)
        await self.ingest({"id": command["id"], "status": "dispatched"}, title=SONG["title"], updated=2)
        await self.post("control/next", {"requestId": "play-one"}, account)
        self.assertEqual(self.events(), original)
        await self.client.close()
        await self.start_app()
        self.assertEqual(self.events(), [])
        await self.ingest(title=SONG["title"], updated=2)
        account = await self.login()
        await self.post("control/next", {"requestId": "play-one"}, account)
        self.assertEqual(self.events(), [])

    async def test_omitted_singers_and_empty_dedication_remain_compatible(self):
        account = await self.login()
        entry, command = await self.start_queued(account, {})
        self.assertEqual(entry["performance"], {"singers": [], "dedication": ""})
        await self.receive_then_confirm(command)
        self.assertEqual(self.controller.song_control.command["status"], "succeeded")
        self.assertEqual(self.events(), [])

    async def test_dedication_without_singers_uses_owner_name_and_empty_singer_list(self):
        account = await self.login(name="独唱点歌人")
        _, command = await self.start_queued(account, {"dedication": "献给今晚的朋友"})
        await self.receive_then_confirm(command)
        event = self.events()[0]
        self.assertEqual(event["singers"], [])
        self.assertEqual(event["user"], {"name": "独唱点歌人"})
        self.assertEqual(event["text"], "献给今晚的朋友")

    async def test_legacy_order_without_owner_uses_generic_public_name(self):
        self.controller.song_control.add(SONG["id"], "legacy-order", performance={"dedication": "老朋友的祝福"})
        operator = await self.login(name="操作下一首的人")
        await self.ingest()
        await self.post("control/next", {"requestId": "legacy-next"}, operator)
        command = (await self.ingest())["command"]
        await self.receive_then_confirm(command)
        event = self.events()[0]
        self.assertEqual(event["user"], {"name": "歌友"})
        self.assertEqual(event["singers"], [])
        self.assertNotIn("操作下一首的人", json.dumps(event, ensure_ascii=False))

    async def test_browser_or_publisher_payload_cannot_forge_dedication_event(self):
        body = {"kind": "dedication", "text": "假祝福", "requestId": "forged",
                "actor": {"id": "fake", "email": "fake@example.com"}, "approved": True}
        result = await self.post("interactions", body, expected=401)
        self.assertEqual(result["code"], "login_required")
        account = await self.login()
        result = await self.post("interactions", body, account, 400)
        self.assertEqual(result["code"], "invalid_interaction")
        # Trusted ingestion only supplies observations; it cannot append a room event.
        await self.ingest(extras={"event": body, "interactions": {"events": [body]},
                                  "performance": PERFORMANCE, "dedication": "假祝福"})
        self.assertEqual(self.events(), [])
        self.assertIsNone(self.controller.song_control.command)


if __name__ == "__main__":
    unittest.main()
