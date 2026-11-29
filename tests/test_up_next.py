"""Read-only preparation timing uses checked current-song duration sources."""
import copy
from pathlib import Path
import tempfile
import unittest

from ktv_sync.server import Controller, Store, now_ms


SONG = {"provider": "netease", "id": "108138", "title": "那些你很冒险的梦",
        "artist": "林俊杰", "album": "学不会", "durationMs": 245000}


class EmptyLyrics:
    async def search(self, *args):
        return []


class UpNextDurationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.controller = Controller(None, EmptyLyrics(), Store(Path(self.temp.name)))
        await self.feed()

    async def asyncTearDown(self):
        await self.controller.close()
        self.temp.cleanup()

    async def feed(self, **overrides):
        sample = {"trackKey": "current", "title": SONG["title"], "artist": SONG["artist"],
                  "album": None, "durationMs": None, "state": "PLAYING", "speed": 1,
                  "serverTimeMs": now_ms(), "estimatedPositionMs": 220000,
                  "rawPositionMs": 0, "rawUpdatedMs": 1234567, "syncStatus": "estimated"}
        sample.update(overrides)
        await self.controller.apply_sample(sample)
        if self.controller.lyric_task:
            await self.controller.lyric_task

    def save_candidate(self, candidate, **extra):
        self.controller.store.update_track("current", lyrics={"candidate": candidate, "selectionMode": "auto"}, **extra)

    def command(self, song=SONG, status="succeeded"):
        self.controller.song_control.command = {"id": "already-confirmed", "status": status,
                                               "song": dict(song), "message": "测试结果"}

    async def test_display_lyrics_duration_and_offsets_do_not_become_trusted_timing(self):
        self.controller.set_lyrics({"status": "ready", "durationMs": 999000,
                                    "lines": [{"startMs": 4000, "endMs": 999000, "text": "显示歌词"}]})
        self.controller.store.update_track("current", offsetMs=90000,
                                           lyrics={"localFile": "local.lrc", "selectionMode": "local"})
        self.controller.store.values["globalOffsetMs"] = 30000
        result = self.controller.snapshot()
        self.assertEqual(result["track"]["durationMs"], 999000)
        self.assertIsNone(result["playback"]["durationMs"])
        self.assertAlmostEqual(result["playback"]["positionMs"], 220000, delta=1000)

    async def test_phone_duration_has_priority_over_command_and_lyrics_catalog(self):
        self.save_candidate(dict(SONG, durationMs=241000))
        self.command(dict(SONG, durationMs=243000))
        await self.feed(durationMs=247000)
        self.assertEqual(self.controller.snapshot()["playback"]["durationMs"], 247000)

    async def test_matching_netease_catalog_supplies_duration_without_phone_duration(self):
        self.save_candidate(SONG, offsetMs=-30000)
        result = self.controller.snapshot()
        self.assertIsNone(self.controller.sample["durationMs"])
        self.assertEqual(result["playback"]["durationMs"], SONG["durationMs"])
        self.assertAlmostEqual(result["playback"]["positionMs"], 220000, delta=1000)

    async def test_unmatched_versions_artists_and_other_providers_are_not_trusted(self):
        for candidate in (dict(SONG, title="完全不同的歌"), dict(SONG, artist="另一位歌手"),
                          dict(SONG, title=SONG["title"] + " (Live)"), dict(SONG, provider="lrclib")):
            with self.subTest(candidate=candidate):
                self.save_candidate(candidate)
                self.controller.set_lyrics({"status": "ready", "durationMs": candidate["durationMs"], "lines": []})
                self.assertIsNone(self.controller.snapshot()["playback"]["durationMs"])

    async def test_confirmed_matching_command_duration_precedes_catalog(self):
        self.save_candidate(dict(SONG, durationMs=241000))
        self.command(dict(SONG, durationMs=244000))
        previous = copy.deepcopy(self.controller.song_control.command)
        self.assertEqual(self.controller.snapshot()["playback"]["durationMs"], 244000)
        self.assertEqual(self.controller.song_control.command, previous)

    async def test_unmatched_or_unsuccessful_command_does_not_supply_duration(self):
        self.command(dict(SONG, title="上一首歌", durationMs=180000))
        self.assertIsNone(self.controller.snapshot()["playback"]["durationMs"])
        self.save_candidate(SONG)
        self.assertEqual(self.controller.snapshot()["playback"]["durationMs"], SONG["durationMs"])
        self.controller.store.update_track("current", lyrics={})
        self.command(status="failed")
        self.assertIsNone(self.controller.snapshot()["playback"]["durationMs"])

    async def test_unknown_progress_stays_unknown_and_reading_snapshot_never_advances_queue(self):
        self.save_candidate(SONG)
        control = self.controller.song_control
        control.register_songs([SONG])
        control.add(SONG["id"], "queue-for-reminder", actor={
            "id": "owner-one", "name": "下一位歌友", "email": "owner@example.com"})
        await self.feed(estimatedPositionMs=None, syncStatus="unavailable")
        previous_queue = copy.deepcopy(control.queue)
        previous_store = self.controller.store.path.read_bytes()
        for _ in range(3):
            result = self.controller.snapshot()
            self.assertIsNone(result["playback"]["positionMs"])
            self.assertEqual(result["playback"]["durationMs"], SONG["durationMs"])
            self.assertEqual(result["songControl"]["queue"], previous_queue)
            self.assertIsNone(result["songControl"]["command"])
        self.assertEqual(control.queue, previous_queue)
        self.assertEqual(self.controller.store.path.read_bytes(), previous_store)


if __name__ == "__main__":
    unittest.main()
