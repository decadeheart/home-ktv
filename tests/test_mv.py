import asyncio
import copy
import unittest
from unittest.mock import patch

from ktv_sync.mv import MVManager, video_url


TRACK = {"title": "乌梅子酱", "artist": "李荣浩", "album": "纵横四海", "durationMs": 257251}
CANDIDATE = dict(TRACK, provider="netease", id="1997438791")
URL = "http://vodkgeyttp8.vod.126.net/cloudmusic/core/video.mp4?wsSecret=public-signature&wsTime=1794060800"


def song(name="乌梅子酱", artist="李荣浩", mv=14580827, identifier=1997438791, duration=257251):
    return {"id": identifier, "name": name, "artists": [{"name": artist}],
            "duration": duration, "album": {"name": "纵横四海"}, "mvid": mv}


def video(name="乌梅子酱", artist="李荣浩", identifier=14580827, duration=258000):
    return {"id": identifier, "name": name, "artistName": artist,
            "artists": [{"name": artist}], "duration": duration}


class FakeAPI:
    def __init__(self):
        self.calls = []
        self.song_detail = {"code": 200, "songs": [song()]}
        self.song_search = {"code": 200, "result": {"songs": [song()]}}
        self.mv_search = {"code": 200, "result": {"mvs": []}}
        self.mv_detail = {"code": 200, "data": video()}
        self.mv_url = {"code": 200, "data": {"id": 14580827, "code": 200, "url": URL,
                                             "r": 720, "size": 12345, "expi": 3600, "st": 0}}
        self.gate = None

    async def __call__(self, path, params):
        self.calls.append((path, copy.deepcopy(params)))
        if self.gate is not None:
            await self.gate.wait()
        if path == "/api/song/detail":
            result = self.song_detail
        elif path == "/api/mv/detail":
            result = self.mv_detail
        elif path == "/api/song/enhance/play/mv/url":
            result = self.mv_url
        elif path == "/api/cloudsearch/pc":
            result = self.song_search if params["type"] == 1 else self.mv_search
        else:
            raise AssertionError(path)
        return copy.deepcopy(result)


class URLTests(unittest.TestCase):
    def test_upgrade_preserves_public_media_signature(self):
        self.assertEqual(video_url(URL), URL.replace("http://", "https://", 1))
        self.assertEqual(video_url(URL.replace("http://", "https://", 1)), video_url(URL))
        self.assertEqual(video_url(URL.replace(".net/", ".net:80/")), video_url(URL))

    def test_disallow_other_hosts_credentials_ports_and_non_video(self):
        invalid = [None, 123, "", "javascript:alert(1)", "//vodkgeyttp8.vod.126.net/a.mp4",
                   "https://vodkgeyttp8.vod.126.net.evil.test/a.mp4",
                   "https://evil-vod.126.net/a.mp4", "https://music.163.com/a.mp4",
                   "https://127.0.0.1/a.mp4", "https://[::1]/a.mp4",
                   "https://user:secret@vodkgeyttp8.vod.126.net/a.mp4",
                   "https://vodkgeyttp8.vod.126.net:8080/a.mp4",
                   "https://vodkgeyttp8.vod.126.net:bad/a.mp4",
                   "https://vodkgeyttp8.vod.126.net/a.html",
                   "https://vodkgeyttp8.vod.126.net/a.mp4#fragment",
                   "https://vodkgeyttp8.vod.126.net/a.mp4\r\nX-Test: yes",
                   "https://vodkgeyttp8.vod.126.net\\@evil.test/a.mp4",
                   "https://vodkgeyttp8.vod.126.net/a.mp4?x=" + "a" * 4096]
        for value in invalid:
            with self.subTest(value=str(value)[:80]):
                self.assertIsNone(video_url(value))


class FakeHTTPResponse:
    def __init__(self, status=200, chunks=None, gate=None):
        self.status = status
        self.chunks = chunks or [b'{"code":200}']
        self.content = self
        self.gate = gate
        self.chunks_read = 0

    async def __aenter__(self):
        if self.gate:
            await self.gate.wait()
        return self

    async def __aexit__(self, *args):
        return False

    async def iter_chunked(self, size):
        for chunk in self.chunks:
            self.chunks_read += 1
            yield chunk


class FakeHTTPSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)

    async def close(self):
        pass


class HTTPBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_rate_limit_cools_all_mv_queries_without_more_http(self):
        now = [0]
        manager = MVManager(clock=lambda: now[0])
        session = FakeHTTPSession([FakeHTTPResponse(status=429), FakeHTTPResponse()])
        manager._session = session
        try:
            with self.assertRaises(RuntimeError):
                await manager._request("/api/song/detail", {"id": "1"})
            now[0] = 30
            with self.assertRaises(RuntimeError):
                await manager._request("/api/cloudsearch/pc", {"s": "other song"})
            self.assertEqual(len(session.calls), 1)
            now[0] = 61
            self.assertEqual(await manager._request("/api/song/detail", {"id": "1"}), {"code": 200})
            self.assertEqual(len(session.calls), 2)
        finally:
            await manager.close()

    async def test_does_not_follow_redirect_or_read_oversized_metadata(self):
        for response in [FakeHTTPResponse(status=302), FakeHTTPResponse(chunks=[b"x" * 65536] * 40)]:
            manager = MVManager()
            session = FakeHTTPSession([response])
            manager._session = session
            try:
                with self.assertRaises((RuntimeError, ValueError)):
                    await manager._request("/api/song/detail", {"id": "1"})
                url, options = session.calls[0]
                self.assertEqual(url, "https://music.163.com/api/song/detail")
                self.assertIs(options["allow_redirects"], False)
                self.assertLessEqual(response.chunks_read, 16)
            finally:
                await manager.close()

    async def test_http_calls_serialize_while_response_is_pending(self):
        gate = asyncio.Event()
        manager = MVManager()
        session = FakeHTTPSession([FakeHTTPResponse(gate=gate), FakeHTTPResponse()])
        manager._session = session
        try:
            first = asyncio.create_task(manager._request("/api/song/detail", {"id": "1"}))
            second = asyncio.create_task(manager._request("/api/song/detail", {"id": "2"}))
            await asyncio.sleep(.01)
            self.assertEqual(len(session.calls), 1)
            gate.set()
            await asyncio.gather(first, second)
            self.assertEqual(len(session.calls), 2)
        finally:
            await manager.close()


class MVTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.api = FakeAPI()
        self.now = 0
        self.manager = MVManager(requester=self.api, clock=lambda: self.now)

    async def asyncTearDown(self):
        await self.manager.close()

    async def test_linked_song_is_revalidated_and_returns_only_metadata(self):
        result = await self.manager.resolve(TRACK, CANDIDATE)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["id"], "14580827")
        self.assertEqual(result["match"], "linked")
        self.assertEqual(result["durationMs"], 258000)
        self.assertEqual(result["url"], video_url(URL))
        self.assertEqual(result["source"], "https://music.163.com/#/mv?id=14580827")
        self.assertEqual(len(self.api.calls), 3)
        self.assertNotIn("_ttl", result)
        self.assertNotIn("cookie", str(self.api.calls).lower())

    async def test_untrusted_candidate_skipped_and_song_search_used(self):
        result = await self.manager.resolve(TRACK, dict(CANDIDATE, artist="另一位歌手"))
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["match"], "search")
        self.assertNotIn("/api/song/detail", [path for path, _ in self.api.calls])

    async def test_song_detail_with_wrong_artist_cannot_claim_linked_mv(self):
        self.api.song_detail["songs"] = [song(artist="其他人")]
        self.api.song_search["result"]["songs"] = []
        result = await self.manager.resolve(TRACK, CANDIDATE)
        self.assertEqual(result["status"], "not_found")
        self.assertNotIn("/api/mv/detail", [path for path, _ in self.api.calls])

    async def test_detail_id_must_equal_candidate_not_some_other_song(self):
        self.api.song_detail["songs"][0]["id"] = 999
        self.api.song_search["result"]["songs"] = []
        result = await self.manager.resolve(TRACK, CANDIDATE)
        self.assertEqual(result["status"], "not_found")

    async def test_no_mv_and_unrelated_mv_search_remains_not_found(self):
        self.api.song_detail["songs"][0]["mvid"] = 0
        self.api.song_search["result"]["songs"][0]["mvid"] = 0
        self.api.mv_search["result"]["mvs"] = [video(name="另一首歌"), video(artist="其他人")]
        result = await self.manager.resolve(TRACK, CANDIDATE)
        self.assertEqual(result["status"], "not_found")
        self.assertIsNone(result["url"])
        self.assertEqual([params["type"] for path, params in self.api.calls if path == "/api/cloudsearch/pc"], [1, 1004])

    async def test_mv_search_recovers_only_exact_artist_title_version(self):
        self.api.song_search["result"]["songs"] = []
        self.api.mv_search["result"]["mvs"] = [video(name="乌梅子酱 (Live)"), video(artist="翻唱歌手"), video()]
        result = await self.manager.resolve(TRACK)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["match"], "search")
        self.assertEqual(len([1 for path, _ in self.api.calls if path == "/api/mv/detail"]), 1)

    async def test_song_search_does_not_replace_live_with_studio(self):
        result = await self.manager.resolve(dict(TRACK, title="乌梅子酱 (Live)"))
        self.assertEqual(result["status"], "not_found")
        self.assertNotIn("/api/mv/detail", [path for path, _ in self.api.calls])

    async def test_linked_mv_can_have_a_long_intro(self):
        self.api.mv_detail["data"]["duration"] = 330000
        result = await self.manager.resolve(TRACK, CANDIDATE)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["durationMs"], 330000)

    async def test_unlinked_mv_with_large_duration_difference_not_selected(self):
        self.api.song_search["result"]["songs"] = []
        self.api.mv_search["result"]["mvs"] = [video(duration=330000)]
        result = await self.manager.resolve(TRACK)
        self.assertEqual(result["status"], "not_found")

    async def test_mv_detail_wrong_title_rejected_even_if_song_linked(self):
        self.api.mv_detail["data"]["name"] = "不相关歌曲"
        result = await self.manager.resolve(TRACK, CANDIDATE)
        self.assertEqual(result["status"], "not_found")
        self.assertNotIn("/api/song/enhance/play/mv/url", [path for path, _ in self.api.calls])

    async def test_restriction_stops_without_searching_around_it(self):
        self.api.mv_detail["data"]["brs"] = {"720": URL}
        self.api.mv_url["data"].update(code=-125, url=None, st=-100, msg="copyright restriction")
        result = await self.manager.resolve(TRACK, CANDIDATE)
        self.assertEqual(result["status"], "unavailable")
        self.assertIsNone(result["url"])
        self.assertEqual(len(self.api.calls), 3)

    async def test_missing_invalid_or_paid_url_does_not_escape(self):
        for patch_data in [{"url": "https://evil.test/a.mp4"}, {"id": 1}, {"expi": 0},
                           {"expi": True}, {"fee": 1}, {"mvFee": 1}, {"url": None}]:
            with self.subTest(patch_data=patch_data):
                api = FakeAPI()
                api.mv_url["data"].update(patch_data)
                manager = MVManager(requester=api)
                try:
                    result = await manager.resolve(TRACK, CANDIDATE)
                    self.assertEqual(result["status"], "unavailable")
                    self.assertIsNone(result["url"])
                finally:
                    await manager.close()

    async def test_cache_copies_and_signature_ttl_refresh(self):
        first = await self.manager.resolve(TRACK, CANDIDATE)
        first["url"] = "mutated"
        second = await self.manager.resolve(TRACK, CANDIDATE)
        self.assertEqual(second["url"], video_url(URL))
        self.assertEqual(len(self.api.calls), 3)
        self.now = 601
        self.api.mv_url["data"]["url"] = URL.replace("public-signature", "fresh-signature")
        third = await self.manager.resolve(TRACK, CANDIDATE)
        self.assertIn("fresh-signature", third["url"])
        self.assertEqual(len(self.api.calls), 6)

    async def test_short_expiration_requeries_before_url_expires(self):
        self.api.mv_url["data"]["expi"] = 10
        await self.manager.resolve(TRACK, CANDIDATE)
        self.now = 9
        await self.manager.resolve(TRACK, CANDIDATE)
        self.assertEqual(len(self.api.calls), 6)

    async def test_negative_cache_and_metadata_change(self):
        self.api.song_search["result"]["songs"] = []
        wrong = dict(TRACK, artist="没有 MV 的歌手")
        await self.manager.resolve(wrong)
        await self.manager.resolve(wrong)
        self.assertEqual(len(self.api.calls), 2)
        result = await self.manager.resolve(TRACK, CANDIDATE)
        self.assertEqual(result["status"], "ready")
        self.now = 91
        await self.manager.resolve(wrong)
        self.assertEqual(len(self.api.calls), 7)

    async def test_concurrent_resolution_coalesces_and_caller_cancel_does_not_abort(self):
        self.api.gate = asyncio.Event()
        one = asyncio.create_task(self.manager.resolve(TRACK, CANDIDATE))
        two = asyncio.create_task(self.manager.resolve(TRACK, CANDIDATE))
        three = asyncio.create_task(self.manager.resolve(TRACK, CANDIDATE))
        await asyncio.sleep(.01)
        one.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await one
        self.api.gate.set()
        results = await asyncio.gather(two, three)
        self.assertTrue(all(result["status"] == "ready" for result in results))
        self.assertEqual(len(self.api.calls), 3)
        self.assertEqual(self.manager._inflight, {})

    async def test_close_cancels_outstanding_work_and_disables_calls(self):
        self.api.gate = asyncio.Event()
        task = asyncio.create_task(self.manager.resolve(TRACK, CANDIDATE))
        await asyncio.sleep(.01)
        await self.manager.close()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.manager._inflight, {})
        self.assertEqual((await self.manager.resolve(TRACK))["status"], "unavailable")

    async def test_bounded_timeout_returns_unavailable_and_negative_caches(self):
        self.api.gate = asyncio.Event()
        with patch("ktv_sync.mv.TOTAL_TIMEOUT", .01):
            result = await self.manager.resolve(TRACK, CANDIDATE)
        self.assertEqual(result["status"], "unavailable")
        await self.manager.resolve(TRACK, CANDIDATE)
        self.assertEqual(len(self.api.calls), 1)

    async def test_cache_is_bounded(self):
        self.api.song_search["result"]["songs"] = []
        with patch("ktv_sync.mv._MAX_CACHE", 2):
            for number in range(3):
                await self.manager.resolve(dict(TRACK, title="不存在" + str(number)))
        self.assertEqual(len(self.manager._cache), 2)

    async def test_bad_metadata_and_invalid_response_formats_are_safe(self):
        for track in [None, [], {}, {"title": "歌", "artist": None}, {"title": "x" * 301, "artist": "a"}]:
            self.assertEqual((await self.manager.resolve(track))["status"], "not_found")
        self.assertEqual(self.api.calls, [])
        for response in [None, [], {"code": 500}, {"code": 200, "songs": None}]:
            api = FakeAPI()
            api.song_detail = response
            manager = MVManager(requester=api)
            try:
                result = await manager.resolve(TRACK, CANDIDATE)
                self.assertEqual(result["status"], "unavailable")
            finally:
                await manager.close()

    async def test_nonfinite_duration_does_not_crash_or_pollute_key(self):
        for duration in [float("nan"), float("inf"), 10 ** 999, True, -1]:
            result = await self.manager.resolve(dict(TRACK, durationMs=duration), CANDIDATE)
            self.assertEqual(result["status"], "ready")


if __name__ == "__main__":
    unittest.main()
