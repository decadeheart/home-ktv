import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from ktv_sync.lyrics import LyricsError, LyricsManager, parse_lyrics


class ParseLyricsTests(unittest.TestCase):
    def test_fraction_precision_repeated_stamps_sort_and_offset_once(self):
        value = parse_lyrics("\ufeff[ti:原创]\r\n[00:03.1][00:01.125]重复\n[00:02.12]中间\n[offset:+100]")
        self.assertEqual(value["format"], "lrc")
        self.assertEqual([x["startMs"] for x in value["lines"]], [1025, 2020, 3000])
        self.assertEqual(value["lines"][0]["endMs"], 2020)
        self.assertEqual(value["fileOffsetMs"], 100)

    def test_negative_offset_delays_and_blank_rows_are_preserved(self):
        value = parse_lyrics("[offset:-250]\n[00:01.000]开始\n[00:02.000]\n[00:03.000]回来")
        self.assertEqual(value["lines"][0]["startMs"], 1250)
        self.assertEqual(value["lines"][1]["text"], "")

    def test_simultaneous_lines_are_kept_together(self):
        value = parse_lyrics("[00:01.00]你好\n[00:01.00]Hello\n[00:01.00]你好\n[00:02.00]继续")
        self.assertEqual(len(value["lines"]), 2)
        self.assertEqual(value["lines"][0]["text"], "你好\nHello")
        self.assertEqual(value["lines"][0]["endMs"], 2000)

    def test_timestamp_in_lyric_text_is_not_a_repetition_tag(self):
        value = parse_lyrics("[00:01]歌词里的 [00:09] 留下来")
        self.assertEqual(len(value["lines"]), 1)
        self.assertEqual(value["lines"][0]["text"], "歌词里的 [00:09] 留下来")

    def test_plain_text_has_no_fake_times_and_invalid_seconds_not_synced(self):
        value = parse_lyrics("[ti:标题]\n[00:99]不是有效时间\n普通文字")
        self.assertEqual(value["format"], "plain")
        self.assertIsNone(value["lines"][0]["startMs"])
        self.assertEqual(len(value["lines"]), 2)

    def test_colon_fraction_supported(self):
        value = parse_lyrics("[01:02:58]两个小数位")
        self.assertEqual(value["lines"][0]["startMs"], 62580)

    def test_yrc_uses_absolute_word_times_and_preserves_multichar_words(self):
        value = parse_lyrics('[offset:100]\n{"t":0,"c":[]}\n[1000,2000](1000,500,0)你好 (1500,1500,0)世界！', "test.yrc")
        self.assertEqual(value["format"], "yrc")
        line = value["lines"][0]
        self.assertEqual(line["text"], "你好 世界！")
        self.assertEqual(line["endMs"], 2900)
        self.assertEqual(line["words"][1], {"startMs": 1400, "endMs": 2900, "text": "世界！"})

    def test_yrc_wrong_relative_or_out_of_bounds_times_fall_back_to_line(self):
        value = parse_lyrics("[10000,1000](0,500,0)不要(500,500,0)伪造逐字")
        self.assertNotIn("words", value["lines"][0])
        self.assertEqual(value["lines"][0]["text"], "不要伪造逐字")
        self.assertTrue(value["warnings"])

    def test_empty_is_empty(self):
        self.assertEqual(parse_lyrics(" ")["lines"], [])


class ManagerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.manager = LyricsManager(Path(self.temp.name))

    async def asyncTearDown(self):
        self.temp.cleanup()

    async def test_netease_search_metadata_and_no_automatic_selection(self):
        self.manager._request = AsyncMock(return_value={"code": 200, "result": {"songs": [
            {"id": 123, "name": "同名歌曲", "ar": [{"name": "甲"}], "al": {"name": "专辑一"}, "dt": 100000},
            {"id": 124, "name": "同名歌曲", "ar": [{"name": "乙"}], "al": {"name": "专辑二"}, "dt": 101000}]}})
        rows = await self.manager.search("同名歌曲", "甲")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["provider"], "netease")
        self.assertEqual(rows[0]["durationMs"], 100000)
        self.manager._request.assert_awaited_once()

    async def test_failed_primary_falls_back_and_reports_both_failures(self):
        self.manager._request = AsyncMock(side_effect=[LyricsError("主来源断开"), LyricsError("备用来源断开")])
        with self.assertRaisesRegex(LyricsError, "主来源断开.*备用来源断开"):
            await self.manager.search("歌", "人")

    async def test_empty_primary_falls_back_to_lrclib(self):
        self.manager._request = AsyncMock(side_effect=[{"code": 200, "result": {"songs": []}}, [
            {"id": 10, "trackName": "Original", "artistName": "Author", "duration": 12.3, "syncedLyrics": "[00:00]hello"}]])
        rows = await self.manager.search("Original", "Author")
        self.assertEqual(rows[0]["provider"], "lrclib")
        self.assertEqual(rows[0]["durationMs"], 12300)

    async def test_song_search_never_uses_lyric_fallback_ids(self):
        self.manager._request = AsyncMock(return_value={"code": 200, "result": {"songs": []}})
        self.assertEqual(await self.manager.search_songs("找不到"), [])
        self.manager._request.assert_awaited_once()
        self.assertEqual(self.manager._request.call_args.args[0], "netease")
        self.manager._request = AsyncMock(side_effect=LyricsError("离线"))
        with self.assertRaises(LyricsError):
            await self.manager.search_songs("歌")
        self.manager._request.assert_awaited_once()

    async def test_song_search_ignores_malformed_identifiers_and_metadata(self):
        self.manager._request = AsyncMock(return_value={"code": 200, "result": {"songs": [
            {"id": "1;reboot", "name": "危险"}, {"id": 0, "name": "无效"},
            {"id": True, "name": "布尔"}, {"id": 12, "name": "坏资料", "ar": None},
            {"id": 123, "name": "有效", "ar": [{"name": "歌手"}], "al": {"name": "专辑"}}]}})
        rows = await self.manager.search_songs("歌")
        self.assertEqual([r["id"] for r in rows], ["123"])

    async def test_fetch_persists_cache_and_second_manager_reads_offline(self):
        candidate = {"provider": "netease", "id": "123", "title": "原创", "artist": "作者", "durationMs": 6000}
        self.manager._request = AsyncMock(return_value={"code": 200, "lrc": {"lyric": "[offset:100]\n[00:01.000]你好"}})
        value = await self.manager.fetch(candidate)
        self.assertEqual(value["lines"][0]["startMs"], 900)
        self.assertEqual(value["lines"][0]["endMs"], 6000)
        offline = LyricsManager(Path(self.temp.name))
        offline._request = AsyncMock(side_effect=AssertionError("must use disk cache"))
        self.assertEqual(await offline.fetch(candidate), value)
        offline._request.assert_not_awaited()

    async def test_missing_lyrics_is_error_not_instrumental(self):
        self.manager._request = AsyncMock(return_value={"code": 200, "uncollected": True})
        with self.assertRaises(LyricsError):
            await self.manager.fetch({"provider": "netease", "id": "1"})

    async def test_candidate_cannot_inject_a_path_or_url(self):
        with self.assertRaises(ValueError):
            await self.manager.fetch({"provider": "netease", "id": "../../secret"})

    async def test_network_reads_all_chunks_before_decoding(self):
        class Response:
            status = 200
            headers = {}

            def __init__(self):
                self.content = self

            async def iter_chunked(self, size):
                for part in [b'{"code":', b'200,"result":', b'{"songs":[]}}']:
                    yield part

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            def get(self, *args, **kwargs):
                return Response()

        with patch("ktv_sync.lyrics.aiohttp.ClientSession", return_value=Session()):
            response = await self.manager._request("netease", "/api/cloudsearch/pc")
        self.assertEqual(response, {"code": 200, "result": {"songs": []}})


if __name__ == "__main__":
    unittest.main()
