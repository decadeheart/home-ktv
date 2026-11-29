"""MV viewing never becomes a song-control or arbitrary proxy endpoint."""
import asyncio
import copy
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from ktv_sync.auth import CloudAuth
from ktv_sync.google_login import GoogleLogin
from ktv_sync.server import Controller, Store, make_app, now_ms


class Lyrics:
    async def search(self, *args):
        return []


class Videos:
    def __init__(self):
        self.calls = []
        self.started = asyncio.Event()
        self.release = None
        self.failure = None
        self.closed = False

    async def resolve(self, track, candidate=None):
        self.calls.append((dict(track), candidate))
        self.started.set()
        if self.release is not None:
            await self.release.wait()
        if self.failure:
            raise self.failure
        return {"status": "ready", "provider": "netease", "id": "123",
                "url": "https://example.vod.126.net/test.mp4", "title": track["title"],
                "choices": [{"provider": "youtube", "id": "abcdefghijk", "title": "MV"},
                            {"provider": "bilibili", "id": "BV1Fo4y1T7he", "title": "现场"}]}

    async def close(self):
        self.closed = True


class MVAPITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.controller = Controller(None, Lyrics(), Store(Path(self.temp.name)))
        self.videos = Videos()
        self.google = GoogleLogin(Path(self.temp.name), None, base_path="/ktv", secure=False)
        self.auth = CloudAuth(None, "publisher-" + "p" * 30, "https://ktv.test", "/ktv")
        app = make_app(self.controller, start_poller=False, base_path="/ktv",
                       cloud_auth=self.auth, google_login=self.google, mv_manager=self.videos)
        self.client = TestClient(TestServer(app), headers={"Host": "ktv.test"})
        await self.client.start_server()
        await self.set_track()

    async def asyncTearDown(self):
        await self.client.close()
        self.assertTrue(self.videos.closed)
        self.temp.cleanup()

    async def set_track(self, key="one", title="测试歌曲", duration=180000):
        await self.controller.apply_sample({"trackKey": key, "title": title,
            "artist": "测试歌手", "album": None, "durationMs": duration,
            "state": "PLAYING", "speed": 1, "serverTimeMs": now_ms(),
            "estimatedPositionMs": 1000, "rawPositionMs": 1000,
            "rawUpdatedMs": 1000, "syncStatus": "estimated"})
        if self.controller.lyric_task:
            await self.controller.lyric_task

    def params(self, **changes):
        result = {"trackKey": (self.controller.track or {}).get("key", ""),
                  "trackGeneration": str(self.controller.generation),
                  "serverSessionId": self.controller.session_id}
        result.update(changes)
        return result

    async def test_guest_get_is_bound_to_current_song_and_does_not_change_playback(self):
        before = copy.deepcopy(self.controller.snapshot())
        response = await self.client.get("/ktv/api/mv", params=self.params())
        self.assertEqual(response.status, 200)
        data = await response.json()
        self.assertEqual(data["trackKey"], "one")
        self.assertEqual(data["trackGeneration"], self.controller.generation)
        self.assertEqual(data["serverSessionId"], self.controller.session_id)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        after = self.controller.snapshot()
        for key in ("track", "songControl", "lyrics", "settings", "seq"):
            self.assertEqual(after[key], before[key])
        self.assertEqual((await self.client.post("/ktv/api/control/next", json={})).status, 401)

    async def choose_background(self, selection, binding=None, **kwargs):
        return await self.client.post("/ktv/api/background", json={
            "binding": binding or self.controller.shared_background()["binding"], "selection": selection}, **kwargs)

    async def test_background_selection_broadcasts_to_two_viewers_and_late_joiner(self):
        await self.client.get("/ktv/api/mv", params=self.params())
        sockets = [await self.client.ws_connect("/ktv/ws") for _ in range(2)]
        for socket in sockets:
            await socket.receive_json()
        before = copy.deepcopy(self.controller.song_control.snapshot())
        for selection in ("youtube:abcdefghijk", "bilibili:BV1Fo4y1T7he", "ambient", "auto"):
            response = await self.choose_background(selection)
            self.assertEqual(response.status, 200)
            expected = (await response.json())["backgroundSelection"]
            for socket in sockets:
                received = await asyncio.wait_for(socket.receive_json(), 2)
                self.assertEqual(received["backgroundSelection"], expected)
            newcomer = await self.client.ws_connect("/ktv/ws")
            self.assertEqual((await newcomer.receive_json())["backgroundSelection"], expected)
            await newcomer.close()
        self.assertEqual(self.controller.song_control.snapshot(), before)
        for socket in sockets:
            await socket.close()

    async def test_background_old_song_request_rejected_and_new_song_resets(self):
        binding = self.controller.shared_background()["binding"]
        await self.choose_background("ambient")
        await self.set_track(key="two", title="下一首")
        self.assertEqual(self.controller.shared_background()["selection"], "auto")
        self.assertEqual((await self.choose_background("ambient", binding)).status, 409)
        self.assertEqual(self.controller.shared_background()["choices"], [])

    async def test_background_metadata_correction_and_restart_invalidate_binding(self):
        for change in ("metadata", "session"):
            binding = self.controller.shared_background()["binding"]
            await self.choose_background("ambient")
            if change == "metadata":
                await self.set_track(title="修正歌名")
            else:
                self.controller.session_id = "restarted"
            self.assertEqual((await self.choose_background("ambient", binding)).status, 409)
            self.assertEqual(self.controller.shared_background()["selection"], "auto")

    async def test_background_only_accepts_server_candidates_and_same_origin_json(self):
        for selection in ("youtube:abcdefghijk", "https://example.com/video", {"id": "x"}):
            self.assertEqual((await self.choose_background(selection)).status, 400)
        self.assertEqual((await self.choose_background("ambient", headers={"Origin": "https://other.test"})).status, 403)
        self.assertEqual((await self.client.post("/ktv/api/background", data="selection=ambient")).status, 415)
        self.auth.viewer_token = "v" * 32
        self.auth.requires_viewer = True
        self.assertEqual((await self.choose_background("ambient")).status, 401)

    async def test_background_late_metadata_cannot_register_old_candidates(self):
        task = await self.delayed_request()
        await self.set_track(key="two", title="下一首")
        self.videos.release.set()
        self.assertEqual((await task).status, 409)
        self.assertEqual(self.controller.shared_background()["choices"], [])

    async def test_background_last_accepted_choice_wins_and_pause_keeps_choice(self):
        first = await self.choose_background("ambient")
        revision = (await first.json())["backgroundSelection"]["revision"]
        second = await self.choose_background("auto")
        self.assertGreater((await second.json())["backgroundSelection"]["revision"], revision)
        await self.choose_background("ambient")
        self.controller.sample["state"] = "PAUSED"
        self.assertEqual(self.controller.snapshot()["backgroundSelection"]["selection"], "ambient")

    async def test_scenery_labels_survive_shared_selection(self):
        async def scenery(track, result, lyrics):
            return {'status': 'background', 'choices': [{'provider': 'youtube', 'id': 'abcdefghijk',
                    'title': 'Ocean scenery', 'match': 'scenery', 'sceneLabel': '海边'}]}
        self.videos.with_scenery = scenery
        response = await self.client.get('/ktv/api/mv', params=self.params())
        self.assertEqual(response.status, 200)
        response = await self.choose_background('youtube:abcdefghijk')
        choice = (await response.json())['backgroundSelection']['choices'][0]
        self.assertEqual(choice['match'], 'scenery')
        self.assertEqual(choice['sceneLabel'], '海边')

    async def test_scenery_search_cannot_attach_after_song_changes(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def scenery(track, result, lyrics):
            started.set()
            await release.wait()
            return result
        self.videos.with_scenery = scenery
        task = asyncio.create_task(self.client.get('/ktv/api/mv', params=self.params()))
        await started.wait()
        await self.set_track(key='two', title='下一首')
        release.set()
        self.assertEqual((await task).status, 409)
        self.assertEqual(self.controller.shared_background()['choices'], [])

    async def test_missing_duplicate_or_arbitrary_query_parameters_rejected(self):
        for params in ({}, self.params(url="https://127.0.0.1/private"),
                       self.params(query="other song"), self.params(id="456"),
                       list(self.params().items()) + [("trackKey", "two")]):
            self.assertEqual((await self.client.get("/ktv/api/mv", params=params)).status, 400)
        self.assertEqual(self.videos.calls, [])

    async def test_old_binding_rejected_before_provider_is_called(self):
        for values in ({"trackKey": "old"}, {"trackGeneration": "999"}, {"serverSessionId": "old"}):
            response = await self.client.get("/ktv/api/mv", params=self.params(**values))
            self.assertEqual(response.status, 409)
            self.assertNotIn("url", await response.json())
        self.assertEqual(self.videos.calls, [])

    async def delayed_request(self):
        self.videos.release = asyncio.Event()
        task = asyncio.create_task(self.client.get("/ktv/api/mv", params=self.params()))
        await self.videos.started.wait()
        return task

    async def test_song_change_discards_late_mv_response(self):
        task = await self.delayed_request()
        await self.set_track(key="two", title="下一首")
        self.videos.release.set()
        response = await task
        self.assertEqual(response.status, 409)
        self.assertNotIn("url", await response.json())

    async def test_same_key_metadata_update_discards_late_mv_response(self):
        task = await self.delayed_request()
        generation = self.controller.generation
        await self.set_track(title="更新后的歌名")
        self.assertEqual(self.controller.generation, generation)
        self.videos.release.set()
        response = await task
        self.assertEqual(response.status, 409)
        self.assertNotIn("url", await response.json())

    async def test_new_server_session_discards_late_mv_response(self):
        task = await self.delayed_request()
        self.controller.session_id = "new-session"
        self.videos.release.set()
        response = await task
        self.assertEqual(response.status, 409)
        self.assertNotIn("url", await response.json())

    async def test_provider_failure_keeps_lyrics_and_state_available(self):
        self.videos.failure = RuntimeError("provider failed")
        response = await self.client.get("/ktv/api/mv", params=self.params())
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["status"], "unavailable")
        self.assertEqual((await self.client.get("/ktv/api/state")).status, 200)
        self.assertIsNone(self.controller.error)

    async def test_empty_track_does_not_start_lookup(self):
        self.controller.track = None
        response = await self.client.get("/ktv/api/mv", params=self.params())
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["status"], "empty")
        self.assertEqual(self.videos.calls, [])

    async def test_origin_host_and_private_viewer_protection_remain(self):
        for headers in ({"Origin": "https://untrusted.test"}, {"Host": "untrusted.test"}):
            response = await self.client.get("/ktv/api/mv", params=self.params(), headers=headers)
            self.assertEqual(response.status, 403)
        self.auth.viewer_token = "viewer-" + "v" * 30
        self.auth.requires_viewer = True
        response = await self.client.get("/ktv/api/mv", params=self.params())
        self.assertEqual(response.status, 401)
        self.assertEqual(self.videos.calls, [])
