"""Public viewer commands remain distinct from authenticated phone receipts."""
import asyncio
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from ktv_sync.auth import CloudAuth
from ktv_sync.server import Controller, Store, make_app, now_ms


SONG = {"provider": "netease", "id": "108138", "title": "测试歌曲", "artist": "测试歌手", "album": "测试专辑", "durationMs": 180000}


class Catalog:
    async def search_songs(self, query):
        return [dict(SONG)]

    async def search(self, *args):
        return []


class SongAPITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.auth = CloudAuth(None, "publisher-" + "p" * 30, "https://ktv.test", "/ktv")
        self.controller = Controller(None, Catalog(), Store(Path(self.temp.name)))
        self.videos = AsyncMock()
        self.videos.with_scenery.side_effect = lambda track, result, lyrics=None: result
        self.videos.resolve.return_value = {"status": "background", "choices": []}
        app = make_app(self.controller, start_poller=False, base_path="/ktv", cloud_auth=self.auth, mv_manager=self.videos)
        self.client = TestClient(TestServer(app), headers={"Host": "ktv.test"})
        await self.client.start_server()
        self.seq = 0

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def post(self, path, body, expected=200):
        result = await self.client.post("/ktv/api/" + path, json=body)
        self.assertEqual(result.status, expected, await result.text())
        return await result.json()

    async def ingest(self, receipt=None, title="旧歌", updated=1, capabilities=True, state="PLAYING"):
        self.seq += 1
        payload = {"schemaVersion": 1, "bridgeId": "bridge-001", "sequence": self.seq,
                   "serverSessionId": self.controller.session_id, "capturedServerTimeMs": now_ms(),
                   "sampleAgeMs": 0, "clockAgeMs": 10, "clockRttMs": 10,
                   "controlCapabilities": capabilities if isinstance(capabilities, list) else (["play-song-v1"] if capabilities else []),
                   "controlReceipt": receipt,
                   "sample": {"trackKey": title, "title": title, "artist": "测试歌手", "album": None,
                              "durationMs": None, "state": state, "active": True, "speed": 1,
                              "sessionId": "com.netease.cloudmusic/MediaSession/15",
                              "estimatedPositionMs": 300, "rawPositionMs": 0, "rawUpdatedMs": updated,
                              "sampleRttMs": 10, "syncStatus": "estimated"}}
        result = await self.client.post("/ktv/api/ingest", json=payload,
                                        headers={"Authorization": "Bearer " + self.auth.publisher_token})
        self.assertEqual(result.status, 200, await result.text())
        return await result.json()

    async def test_transport_bypasses_video_search_and_confirms_actual_phone_state(self):
        capabilities = ["play-song-v1", "playback-control-v1"]
        await self.ingest(capabilities=capabilities)
        self.videos.resolve.side_effect = AssertionError("transport must not prepare a video")
        for action, expected in (("pause", "PAUSED"), ("resume", "PLAYING")):
            body = {"requestId": "transport-" + action}
            result = await self.post("control/" + action, body)
            self.assertEqual(result["songControl"]["command"]["action"], action)
            command = (await self.ingest(capabilities=capabilities,
                                         state="PLAYING" if action == "pause" else "PAUSED"))["command"]
            self.assertEqual(command["action"], action)
            self.assertIn("sessionId", command["track"])
            self.assertNotIn("song", command)
            result = await self.ingest({"id": command["id"], "status": "dispatched"},
                                       capabilities=capabilities, state=expected)
            self.assertEqual(result["receiptAck"], command["id"])
            self.assertEqual(self.controller.song_control.command["status"], "sent")
            await asyncio.sleep(.002)
            await self.ingest(capabilities=capabilities, state=expected)
            snapshot = self.controller.song_control.snapshot()
            self.assertEqual(snapshot["command"]["status"], "succeeded")
            self.assertEqual(snapshot["playbackControl"]["state"], expected)
            self.assertEqual((await self.post("control/" + action, body))["songControl"]["command"]["id"], command["id"])
        self.videos.resolve.assert_not_awaited()
        self.assertEqual(self.controller.song_control.queue, [])
        self.assertEqual(self.controller.song_control._history, [])

    async def test_old_bridge_transport_and_cross_origin_are_rejected(self):
        await self.ingest()
        for action in ("pause", "resume"):
            result = await self.post("control/" + action, {"requestId": "old-bridge"}, 409)
            self.assertEqual(result["code"], "control_unavailable")
            response = await self.client.post("/ktv/api/control/" + action, json={"requestId": "cross-site"},
                                              headers={"Origin": "https://evil.test"})
            self.assertEqual(response.status, 403)
        self.assertIsNone(self.controller.song_control.command)

    async def test_video_search_never_holds_queue_dispatch_or_phone_confirmation(self):
        release = asyncio.Event()
        async def search(*args):
            await release.wait()
            return {'status': 'background', 'choices': [{'provider': 'youtube', 'id': 'abcdefghijk'}]}
        self.videos.resolve.side_effect = search
        await self.post('songs/search', {'query': 'test'})
        await self.post('queue/add', {'songId': SONG['id'], 'requestId': 'prepare-add-001'})
        await self.ingest()
        await self.post('control/next', {'requestId': 'prepare-next-001'})
        initial_deadline = self.controller.song_control.command['expiresAtMs']
        command = (await self.ingest(updated=3))['command']
        self.assertIsNotNone(command)
        self.assertEqual(command['action'], 'play')
        self.assertEqual(command['song']['id'], SONG['id'])
        self.assertEqual(command['expiresAtMs'], initial_deadline)
        self.assertEqual(self.controller.sample['rawUpdatedMs'], 3)
        self.assertEqual(self.controller.song_control.command['status'], 'sent')
        self.assertEqual(len(self.controller.song_control.queue), 1)
        self.assertIsNone(self.controller.video_preparation.cached(command['song']))
        self.assertEqual((await self.ingest(updated=4))['command']['id'], command['id'])
        self.assertEqual(self.controller.sample['rawUpdatedMs'], 4)
        self.assertEqual(len(self.controller.song_control.queue), 1)
        receipt = {'id': command['id'], 'status': 'dispatched'}
        received = await self.ingest(receipt, title=SONG['title'], updated=5)
        self.assertEqual(received['receiptAck'], command['id'])
        self.assertEqual(self.controller.song_control.command['status'], 'sent')
        self.assertEqual(len(self.controller.song_control.queue), 1)
        release.set()
        await asyncio.gather(*list(self.controller.video_preparation.jobs.values()))
        await asyncio.sleep(.002)
        confirmed = await self.ingest(title=SONG['title'], updated=5)
        self.assertIsNone(confirmed['command'])
        self.assertEqual(self.controller.song_control.command['status'], 'succeeded')
        self.assertEqual(self.controller.song_control.queue, [])
        self.assertEqual(self.videos.resolve.await_count, 1)
        binding = {'trackKey': self.controller.track['key'], 'trackGeneration': self.controller.generation,
                   'serverSessionId': self.controller.session_id}
        response = await self.client.get('/ktv/api/mv', params=binding)
        self.assertEqual((await response.json())['choices'][0]['provider'], 'youtube')
        self.assertEqual(self.videos.resolve.await_count, 1)

    async def test_queue_head_search_starts_before_play_request(self):
        await self.post('songs/search', {'query': 'test'})
        await self.post('queue/add', {'songId': SONG['id'], 'requestId': 'prefetch-add-001'})
        await asyncio.gather(*list(self.controller.video_preparation.jobs.values()))
        self.assertEqual(self.videos.resolve.await_count, 1)
        self.assertIsNone(self.controller.song_control.command)

    async def test_public_queue_is_shared_and_receipt_confirms_phone(self):
        rows = await self.post("songs/search", {"query": "测试"})
        self.assertEqual(rows["results"][0]["id"], SONG["id"])
        body = {"songId": SONG["id"], "requestId": "request-add-001"}
        added = await self.post("queue/add", body)
        self.assertEqual(len(added["songControl"]["queue"]), 1)
        self.assertEqual(len((await self.post("queue/add", body))["songControl"]["queue"]), 1)
        second = await self.client.get("/ktv/api/state")
        self.assertEqual((await second.json())["songControl"]["queue"], added["songControl"]["queue"])
        await self.ingest()
        played = await self.post("control/next", {"requestId": "request-next-001"})
        self.assertEqual(played["songControl"]["command"]["status"], "pending")
        delivery = await self.ingest()
        command = delivery["command"]
        self.assertEqual(command["song"]["id"], SONG["id"])
        receipt = {"id": command["id"], "status": "dispatched", "message": "已发送"}
        received = await self.ingest(receipt, title=SONG["title"], updated=2)
        self.assertEqual(received["receiptAck"], command["id"])
        self.assertNotEqual(self.controller.song_control.snapshot()["command"]["status"], "succeeded")
        await asyncio.sleep(.002)
        await self.ingest(title=SONG["title"], updated=2)
        final = self.controller.song_control.snapshot()
        self.assertEqual(final["command"]["status"], "succeeded")
        self.assertEqual(final["queue"], [])
        self.assertEqual((await self.post("control/next", {"requestId": "request-next-001"}))["songControl"]["command"]["id"], command["id"])

    async def test_auto_next_setting_is_validated_persistent_and_available_offline(self):
        self.assertFalse(self.controller.song_control.snapshot()["autoNext"]["enabled"])
        for value in (None, 1, "true", [], {}):
            await self.post("control/auto-next", {"enabled": value}, 400)
        result = await self.post("control/auto-next", {"enabled": True})
        self.assertTrue(result["songControl"]["autoNext"]["enabled"])
        self.assertTrue(Store(Path(self.temp.name)).values["autoNextEnabled"])
        result = await self.post("control/auto-next", {"enabled": False})
        self.assertFalse(result["songControl"]["autoNext"]["enabled"])
        self.assertFalse(Store(Path(self.temp.name)).values["autoNextEnabled"])

    async def test_interactions_require_verified_account_even_without_google_configuration(self):
        result = await self.post("interactions", {"kind": "flower", "requestId": "no-account",
                                                 "actor": {"id": "fake", "name": "假用户"}}, 401)
        self.assertEqual(result["code"], "login_required")
        self.assertEqual(self.controller.interactions.snapshot()["events"], [])

    async def test_ingest_natural_end_bypasses_slow_viewer_and_confirms_phone(self):
        await self.post("songs/search", {"query": "测试"})
        await self.post("queue/add", {"songId": SONG["id"], "requestId": "auto-queue"})
        await self.post("control/auto-next", {"enabled": True})
        self.controller.store.update_track("旧歌", lyrics={"candidate": dict(
            SONG, id="999", title="旧歌", durationMs=30000), "selectionMode": "auto"})
        current = [100000.0]
        self.controller.song_control.clock = lambda: current[0]

        async def send(title, position, updated=1000, state="PLAYING", receipt=None):
            self.seq += 1
            payload = {"schemaVersion": 1, "bridgeId": "bridge-001", "sequence": self.seq,
                       "serverSessionId": self.controller.session_id, "capturedServerTimeMs": current[0],
                       "sampleAgeMs": 0, "clockAgeMs": 10, "clockRttMs": 10,
                       "controlCapabilities": ["play-song-v1"], "controlReceipt": receipt,
                       "sample": {"trackKey": title, "title": title, "artist": "测试歌手", "album": None,
                                  "durationMs": None, "state": state, "active": True, "speed": 1,
                                  "estimatedPositionMs": position, "rawPositionMs": 0, "rawUpdatedMs": updated,
                                  "sampleRttMs": 10, "syncStatus": "estimated"}}
            response = await self.client.post("/ktv/api/ingest", json=payload,
                                              headers={"Authorization": "Bearer " + self.auth.publisher_token})
            self.assertEqual(response.status, 200, await response.text())
            return await response.json()

        with patch("ktv_sync.server.now_ms", side_effect=lambda: current[0]):
            for position in range(18000, 30000, 500):
                self.assertIsNone((await send("旧歌", position))["command"])
                current[0] += 500
            await send("网易云原歌单", 0, updated=2000, state="BUFFERING")
            current[0] += 500
            viewer_started, viewer_release = asyncio.Event(), asyncio.Event()

            async def slow_send(snapshot):
                viewer_started.set()
                await viewer_release.wait()

            slow_viewer = Mock(send_json=AsyncMock(side_effect=slow_send), close=AsyncMock())
            self.controller.clients.add(slow_viewer)
            try:
                # The viewer remains blocked while the very same ingest reply
                # returns the natural-end command to the phone collector.
                delivery = await asyncio.wait_for(send("网易云原歌单", 500, updated=2000), .3)
                await asyncio.wait_for(viewer_started.wait(), .3)
                self.assertFalse(viewer_release.is_set())
                self.assertIn(slow_viewer, self.controller.clients)
                self.assertFalse(self.controller._broadcast_task.done())
            finally:
                viewer_release.set()
                if self.controller._broadcast_task:
                    await asyncio.wait_for(self.controller._broadcast_task, .5)
            command = delivery["command"]
            self.assertIsNotNone(command)
            self.assertEqual(command["song"]["id"], SONG["id"])
            self.assertEqual(len(self.controller.song_control.queue), 1)
            self.assertEqual(self.controller.song_control.snapshot()["command"]["trigger"], "auto")
            current[0] += 500
            await send(SONG["title"], 100, updated=3000,
                       receipt={"id": command["id"], "status": "dispatched"})
            self.assertEqual(len(self.controller.song_control.queue), 1)
            current[0] += 500
            await send(SONG["title"], 600, updated=3000)
            self.assertEqual(self.controller.song_control.queue, [])
            self.assertEqual(self.controller.song_control.snapshot()["command"]["status"], "succeeded")

    async def test_read_only_bridge_and_unavailable_phone_do_not_dispatch(self):
        await self.post("songs/search", {"query": "测试"})
        await self.ingest(capabilities=False)
        result = await self.client.post("/ktv/api/control/play", json={"songId": SONG["id"], "requestId": "request-play-001"})
        self.assertEqual(result.status, 409)
        self.assertIsNone((await self.ingest(capabilities=False))["command"])

    async def test_bad_sources_and_cross_site_control_are_rejected(self):
        await self.post("songs/search", {"query": "测试"})
        for identifier in ("1;reboot", "orpheus://song/1", "999999999", True, None):
            result = await self.client.post("/ktv/api/queue/add", json={"songId": identifier, "requestId": "request-bad-001"})
            self.assertIn(result.status, (400, 404))
        result = await self.client.post("/ktv/api/queue/add", json={"songId": SONG["id"], "requestId": "cross-site-001"},
                                        headers={"Origin": "https://evil.test"})
        self.assertEqual(result.status, 403)
        result = await self.client.post("/ktv/api/ingest", json={"controlReceipt": {"status": "dispatched"}})
        self.assertEqual(result.status, 401)
        for invalid in ([], {"query": []}, {"query": ""}, {"query": "x" * 201}):
            await self.post("songs/search", invalid, 400)
        result = await self.client.post("/ktv/api/control/play", data=b"x" * 4097)
        self.assertEqual(result.status, 413)

    async def test_remove_is_idempotent_and_offline_queue_persists(self):
        await self.post("songs/search", {"query": "测试"})
        added = await self.post("queue/add", {"songId": SONG["id"], "requestId": "request-add-001"})
        entry = added["songControl"]["queue"][0]["entryId"]
        persisted = Store(Path(self.temp.name))
        self.assertEqual(len(persisted.values["songQueue"]), 1)
        for _ in range(2):
            result = await self.post("queue/remove", {"entryId": entry})
            self.assertEqual(result["songControl"]["queue"], [])

    async def test_local_control_disk_failure_does_not_drop_playback_sample(self):
        sample = {"serverTimeMs": now_ms(), "trackKey": "track", "title": "旧歌", "artist": "测试歌手",
                  "state": "PLAYING", "active": True, "speed": 1, "rawPositionMs": 0,
                  "rawUpdatedMs": 10, "estimatedPositionMs": 2000, "syncStatus": "estimated"}
        self.controller.reader = Mock(read=AsyncMock(side_effect=[sample, asyncio.CancelledError()]))
        self.controller.poll_interval = .001
        self.controller.phone_executor = Mock(receipt={"id": "previous-command", "status": "dispatched"},
                                              acknowledge=Mock(side_effect=OSError("disk unavailable")), close=AsyncMock())
        with self.assertRaises(asyncio.CancelledError):
            await self.controller.poll()
        self.assertEqual(self.controller.sample, sample)
        self.assertIsNone(self.controller.error)
