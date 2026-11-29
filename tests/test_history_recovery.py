"""Recovery uses playback evidence, never cache presence or fabricated clocks."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ktv_sync.history_recovery import collect_recovery
from ktv_sync.playback_history import PlaybackHistory


NOW = 1793635200000
SONG = {"provider": "netease", "id": "108138", "title": "那些你很冒险的梦",
        "artist": "林俊杰", "album": "学不会", "durationMs": 245000}


class HistoryRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)

    def sample(self, at=1000, position=1000, **changes):
        result = {"title": SONG["title"], "artist": SONG["artist"], "album": None,
                  "durationMs": None, "trackKey": "phone-track", "state": "PLAYING", "active": True,
                  "syncStatus": "estimated", "serverTimeMs": at, "estimatedPositionMs": position}
        result.update(changes)
        return result

    def write(self, rows, filename="playback.jsonl"):
        with (self.directory / filename).open("w", encoding="utf-8") as stream:
            for row in rows:
                stream.write((row if isinstance(row, str) else json.dumps(row, ensure_ascii=False)) + "\n")

    def command(self, **changes):
        result = {"status": "succeeded", "song": dict(SONG), "updatedAtMs": NOW,
                  "createdAtMs": NOW - 3600000, "requestedBy": {"email": "private@example.org"}}
        result.update(changes)
        return result

    def test_successful_command_uses_confirmation_time_and_excludes_all_other_statuses(self):
        commands = [self.command(), self.command(updatedAtMs=NOW + 1000)]
        commands += [self.command(status=value, song=dict(SONG, title="unplayed"))
                     for value in ("queued", "sent", "failed", "removed", None, "SUCCEEDED")]
        rows = collect_recovery(self.directory, {"songControlHistory": commands})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["songId"], "108138")
        self.assertEqual(rows[0]["firstPlayedAtMs"], NOW)
        self.assertEqual(rows[0]["lastPlayedAtMs"], NOW + 1000)
        self.assertEqual(set(rows[0]), {"confirmed", "title", "artist", "album", "durationMs", "songId",
                                       "firstPlayedAtMs", "lastPlayedAtMs"})
        self.assertNotIn("private@example.org", json.dumps(rows))

    def test_successful_command_without_valid_wall_time_is_unknown_not_creation_time(self):
        for timestamp in (None, 10000, True, float("nan"), 10 ** 400):
            with self.subTest(timestamp=timestamp):
                rows = collect_recovery(self.directory, {"songControlHistory": [self.command(updatedAtMs=timestamp)]})
                self.assertEqual(len(rows), 1)
                self.assertIsNone(rows[0]["firstPlayedAtMs"])
                self.assertIsNone(rows[0]["lastPlayedAtMs"])

    def test_pair_of_continuous_playing_samples_proves_song_with_unknown_time(self):
        self.write([self.sample(), self.sample(1500, 1500)])
        with patch.object(Path, "stat", side_effect=AssertionError("mtime must never be consulted")):
            rows = collect_recovery(self.directory, {})
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["confirmed"])
        self.assertIsNone(rows[0]["firstPlayedAtMs"])
        self.assertIsNone(rows[0]["lastPlayedAtMs"])

    def test_single_frame_and_cache_only_songs_do_not_prove_playback(self):
        self.write([self.sample()])
        config = {"tracks": {"phone-track": {"lyrics": {"candidate": SONG}}},
                  "songControlHistory": [self.command(status="queued")],
                  "songControlCommand": self.command()}
        self.assertEqual(collect_recovery(self.directory, config), [])

    def test_pair_limits_reject_reverse_duplicate_seek_and_long_gap(self):
        for at, position in ((1000, 1500), (999, 1500), (4001, 1500), (1500, 1000),
                             (1500, 999), (1500, 6001), (float("nan"), 1500), (1500, True)):
            with self.subTest(at=at, position=position):
                self.write([self.sample(), self.sample(at, position)])
                self.assertEqual(collect_recovery(self.directory, {}), [])
        self.write([self.sample(), self.sample(4000, 6000)])
        self.assertEqual(len(collect_recovery(self.directory, {})), 1)

    def test_pause_error_inactive_invalid_or_other_song_breaks_continuity(self):
        interruptions = [self.sample(1200, 1200, state="PAUSED"),
                         self.sample(1200, 1200, active=False), self.sample(1200, 1200, active=1),
                         self.sample(1200, 1200, syncStatus="error"), self.sample(1200, 1200, artist=""),
                         self.sample(1200, 1200, title="another song"), "not json", "[]", ""]
        for interruption in interruptions:
            with self.subTest(interruption=interruption):
                self.write([self.sample(), interruption, self.sample(1500, 1500)])
                self.assertEqual(collect_recovery(self.directory, {}), [])

    def test_clock_reset_can_start_new_continuity_but_not_bridge_the_reset(self):
        self.write([self.sample(9000, 1000), self.sample(100, 2000), self.sample(600, 2500)])
        self.assertEqual(len(collect_recovery(self.directory, {})), 1)

    def test_adjacent_rotation_files_can_supply_a_continuous_pair(self):
        self.write([self.sample()], "playback.jsonl.2")
        self.write([self.sample(1500, 1500)], "playback.jsonl.1")
        self.write([self.sample(2000, 2000)])
        self.assertEqual(len(collect_recovery(self.directory, {})), 1)

    def test_missing_rotation_breaks_pair_but_current_file_is_processed(self):
        self.write([self.sample()], "playback.jsonl.2")
        self.write([self.sample(1500, 1500)])
        self.assertEqual(collect_recovery(self.directory, {}), [])
        self.write([self.sample(1500, 1500), self.sample(2000, 2000)])
        self.assertEqual(len(collect_recovery(self.directory, {})), 1)

    def test_io_error_warns_without_private_detail_and_other_sources_survive(self):
        self.write([self.sample(), self.sample(1500, 1500)])
        original = Path.open

        def failing(path, *args, **kwargs):
            if path.name == "playback.jsonl.1":
                raise OSError("private@example.org should not be logged")
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", failing), self.assertLogs("ktv_sync.history_recovery", level="WARNING") as logs:
            rows = collect_recovery(self.directory, {"songControlHistory": [self.command(song=dict(SONG, title="confirmed"))]})
        self.assertEqual(len(rows), 2)
        self.assertNotIn("private@example.org", "".join(logs.output))
        self.assertIn("playback.jsonl.1", "".join(logs.output))

    def test_matching_saved_candidate_enriches_only_observed_song(self):
        self.write([self.sample(), self.sample(1500, 1500)])
        config = {"tracks": {"phone-track": {"lyrics": {"candidate": SONG}},
                              "unplayed": {"lyrics": {"candidate": dict(SONG, id="123", title="unplayed")}}}}
        row = collect_recovery(self.directory, config)[0]
        self.assertEqual(row["songId"], "108138")
        self.assertEqual(row["album"], "学不会")
        self.assertEqual(row["durationMs"], 245000)
        for candidate in (dict(SONG, artist="other"), dict(SONG, title=SONG["title"] + " (Live)"),
                          dict(SONG, provider="lrclib"), dict(SONG, id="bad")):
            config["tracks"]["phone-track"]["lyrics"]["candidate"] = candidate
            row = collect_recovery(self.directory, config)[0]
            self.assertIsNone(row["songId"])
            self.assertIsNone(row["album"])
            self.assertIsNone(row["durationMs"])

    def test_large_or_malformed_line_does_not_join_nonadjacent_samples(self):
        self.write([self.sample(), "x" * 140000, self.sample(1500, 1500)])
        self.assertEqual(collect_recovery(self.directory, {}), [])
        self.write(["[" * 2000 + "]" * 2000, self.sample(), self.sample(1500, 1500)])
        self.assertEqual(len(collect_recovery(self.directory, {})), 1)

    def test_recovery_is_idempotent_when_imported_into_real_history(self):
        self.write([self.sample(), self.sample(1500, 1500), self.sample(2000, 2000),
                    self.sample(2500, 1000, title="日志独有"), self.sample(3000, 1500, title="日志独有")])
        config = {"songControlHistory": [self.command()], "tracks": {"phone-track": {"lyrics": {"candidate": SONG}}}}
        rows = collect_recovery(self.directory, config)
        self.assertEqual(len(rows), 2)
        history = PlaybackHistory(self.directory, clock=lambda: NOW)
        self.addCleanup(history.close)
        self.assertTrue(history.import_records(rows))
        self.assertEqual(history.summary(), {"revision": 1, "total": 2})
        self.assertFalse(history.import_records(collect_recovery(self.directory, config)))
        page = history.page()
        self.assertEqual(page["items"][0]["lastPlayedAtMs"], NOW)
        self.assertIsNone(page["items"][1]["lastPlayedAtMs"])

    def test_malformed_config_and_commands_are_ignored(self):
        for config in (None, [], {"songControlHistory": {}}, {"songControlHistory": [None, {}, self.command(song=[])]},
                       {"tracks": []}):
            self.assertEqual(collect_recovery(self.directory, config), [])


if __name__ == "__main__":
    unittest.main()
