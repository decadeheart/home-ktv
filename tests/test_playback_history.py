"""Real SQLite persistence and playback evidence, without phone/network access."""

import base64
import json
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from ktv_sync.playback_history import PlaybackHistory


NOW = 1793635200000
SONG = {"title": "那些你很冒险的梦", "artist": "林俊杰", "album": "学不会",
        "durationMs": 245000, "provider": "netease", "id": "108138"}


class PlaybackHistoryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.wall = NOW
        self.mono = 100000.0
        self.history = PlaybackHistory(self.directory.name, clock=lambda: self.wall)
        self.addCleanup(lambda: self.history.close())

    def sample(self, title=SONG["title"], **changes):
        value = {"title": title, "artist": SONG["artist"], "album": None,
                 "trackKey": "phone-track:" + str(title), "durationMs": None,
                 "state": "PLAYING", "active": True, "serverTimeMs": self.mono,
                 "rawUpdatedMs": 1000, "rawPositionMs": 0, "estimatedPositionMs": 10000}
        value.update(changes)
        return value

    def advance(self, amount=500):
        self.wall += amount
        self.mono += amount

    def item(self):
        return self.history.page()["items"][0]

    def restart(self):
        self.history.close()
        self.history = PlaybackHistory(self.directory.name, clock=lambda: self.wall)

    def test_confirmed_play_uses_wall_clock_and_persists_without_private_fields(self):
        self.assertTrue(self.history.observe(self.sample(email="private@example.org",
                                                       actor={"name": "private name"}, serial="private-ip"), SONG))
        item = self.item()
        self.assertEqual(item["songId"], "108138")
        self.assertEqual(item["firstPlayedAtMs"], NOW)
        self.assertEqual(item["lastPlayedAtMs"], NOW)
        self.assertEqual(item["durationMs"], 245000)
        self.assertEqual(item["album"], "学不会")
        self.assertEqual(set(item), {"id", "title", "artist", "album", "durationMs", "songId",
                                     "firstPlayedAtMs", "lastPlayedAtMs"})
        self.assertEqual(os.stat(self.history.database_path).st_mode & 0o777, 0o600)
        self.restart()
        self.assertEqual(self.item(), item)
        self.assertEqual(self.history.summary(), {"revision": 1, "total": 1})
        raw = self.history.database_path.read_bytes()
        for secret in (b"private@example.org", b"private name", b"private-ip"):
            self.assertNotIn(secret, raw)

    def test_repeated_playing_samples_do_not_rewrite_or_update_time(self):
        self.history.observe(self.sample())
        writes = self.history._db.total_changes
        for _ in range(20):
            self.advance()
            self.assertFalse(self.history.observe(self.sample(rawUpdatedMs=self.mono)))
        self.assertEqual(self.history._db.total_changes, writes)
        self.assertEqual(self.item()["lastPlayedAtMs"], NOW)
        self.assertEqual(self.history.summary()["revision"], 1)

    def test_pause_continue_and_service_restart_do_not_create_new_round(self):
        self.history.observe(self.sample())
        self.advance()
        self.assertFalse(self.history.observe(self.sample(state="PAUSED")))
        self.advance()
        self.assertFalse(self.history.observe(self.sample(rawUpdatedMs=9999)))
        self.restart()
        self.mono = 10  # A process/server monotonic epoch need not survive restart.
        self.advance()
        self.assertFalse(self.history.observe(self.sample(rawUpdatedMs=12000)))
        self.assertEqual(self.item()["lastPlayedAtMs"], NOW)
        self.assertEqual(self.history.summary(), {"revision": 1, "total": 1})

    def test_return_to_a_previously_played_song_updates_only_last_time(self):
        self.history.observe(self.sample())
        original_id = self.item()["id"]
        self.advance()
        self.history.observe(self.sample("第二首"))
        self.advance()
        self.assertTrue(self.history.observe(self.sample()))
        item = self.item()
        self.assertEqual(item["id"], original_id)
        self.assertEqual(item["firstPlayedAtMs"], NOW)
        self.assertEqual(item["lastPlayedAtMs"], NOW + 1000)
        self.assertEqual(self.history.summary(), {"revision": 3, "total": 2})

    def test_only_strict_active_playing_with_song_and_artist_is_evidence(self):
        bad = [{"state": state} for state in ("PAUSED", "STOPPED", "BUFFERING", "PLAYING(3)", 3, None)]
        bad += [{"active": value} for value in (False, 1, "true", None)]
        bad += [{"title": ""}, {"artist": ""}, {"title": {}}, {"artist": "\x00"}]
        bad += [{"serverTimeMs": value} for value in (None, True, -1, float("nan"), float("inf"), 10 ** 400)]
        for changes in bad:
            self.advance()
            self.assertFalse(self.history.observe(self.sample(**changes)), changes)
        self.assertFalse(self.history.observe(None))
        self.assertEqual(self.history.summary(), {"revision": 0, "total": 0})

    def test_duplicate_and_out_of_order_samples_cannot_change_song(self):
        self.history.observe(self.sample())
        self.assertFalse(self.history.observe(self.sample("第二首")))
        self.assertFalse(self.history.observe(self.sample("第二首", serverTimeMs=self.mono - 1)))
        self.assertEqual(self.history.summary()["total"], 1)

    def test_metadata_and_matching_netease_id_can_be_enriched_later(self):
        self.history.observe(self.sample())
        original_id = self.item()["id"]
        self.assertIsNone(self.item()["songId"])
        self.advance()
        self.assertTrue(self.history.observe(self.sample(), SONG))
        item = self.item()
        self.assertEqual(item["id"], original_id)
        self.assertEqual(item["songId"], "108138")
        self.assertEqual(item["lastPlayedAtMs"], NOW)
        self.advance()
        self.assertFalse(self.history.observe(self.sample(), SONG))
        self.assertEqual(self.history.summary(), {"revision": 2, "total": 1})

    def test_candidate_id_rejected_for_unrelated_artist_title_version_provider_or_id(self):
        self.history.observe(self.sample())
        bad = [dict(SONG, artist="别的歌手"), dict(SONG, title="别的歌"),
               dict(SONG, title=SONG["title"] + " (Live)"), dict(SONG, provider="lrclib"),
               dict(SONG, id="1;bad"), dict(SONG, id=True), dict(SONG, id="0")]
        for candidate in bad:
            self.advance()
            self.assertFalse(self.history.observe(self.sample(), candidate))
            self.assertIsNone(self.item()["songId"])

    def test_title_translations_artist_order_and_spacing_do_not_duplicate(self):
        self.history.observe(self.sample(artist="甲 / 乙"))
        first = self.item()["id"]
        self.advance()
        self.history.observe(self.sample(SONG["title"] + " (Those Were The Days)", artist="乙/甲"))
        self.assertEqual(self.history.summary()["total"], 1)
        self.assertEqual(self.item()["id"], first)
        self.assertEqual(self.item()["lastPlayedAtMs"], NOW)
        self.advance()
        self.history.observe(self.sample(SONG["title"] + " (Live)", artist="甲/乙"))
        self.assertEqual(self.history.summary()["total"], 2)

    def test_witnessed_same_song_loop_updates_once_without_creating_duplicate(self):
        self.history.observe(self.sample(estimatedPositionMs=244500), SONG)
        self.advance()
        self.assertTrue(self.history.observe(self.sample(estimatedPositionMs=100, rawUpdatedMs=2000), SONG))
        self.advance()
        self.assertFalse(self.history.observe(self.sample(estimatedPositionMs=600, rawUpdatedMs=2000), SONG))
        self.assertEqual(self.history.summary(), {"revision": 2, "total": 1})
        self.assertEqual(self.item()["lastPlayedAtMs"], NOW + 500)

    def test_seek_unknown_duration_pause_or_gap_do_not_claim_a_loop(self):
        cases = [(100000, None, 500, None), (244500, None, 500, None),
                 (244500, SONG, 4000, None), (244500, SONG, 500, "PAUSED")]
        for position, candidate, gap, intermediate in cases:
            with self.subTest(position=position, candidate=candidate, gap=gap, state=intermediate):
                self.advance()
                self.history.observe(self.sample(estimatedPositionMs=position), candidate)
                before = self.item()["lastPlayedAtMs"]
                if intermediate:
                    self.advance()
                    self.history.observe(self.sample(state=intermediate), candidate)
                self.advance(gap)
                self.history.observe(self.sample(estimatedPositionMs=100, rawUpdatedMs=self.mono), candidate)
                self.assertEqual(self.item()["lastPlayedAtMs"], before)

    def test_import_is_idempotent_merges_times_and_does_not_change_live_round(self):
        self.history.observe(self.sample())
        row = dict(SONG, confirmed=True, songId="108138", playedAtMs=NOW - 60000)
        self.assertTrue(self.history.import_records([row, row]))
        first = self.item()
        self.assertEqual(first["firstPlayedAtMs"], NOW - 60000)
        self.assertEqual(first["lastPlayedAtMs"], NOW)
        writes = self.history._db.total_changes
        self.assertFalse(self.history.import_records([row]))
        self.assertEqual(self.history._db.total_changes, writes)
        self.advance()
        self.assertFalse(self.history.observe(self.sample(), SONG))
        self.assertEqual(self.item()["lastPlayedAtMs"], NOW)

    def test_unknown_import_times_remain_null_until_live_evidence(self):
        self.assertTrue(self.history.import_records([dict(SONG, confirmed=True, songId="108138")]))
        self.assertIsNone(self.item()["firstPlayedAtMs"])
        self.assertIsNone(self.item()["lastPlayedAtMs"])
        self.assertTrue(self.history.observe(self.sample(), SONG))
        self.assertEqual(self.item()["firstPlayedAtMs"], NOW)
        self.assertEqual(self.item()["lastPlayedAtMs"], NOW)

    def test_import_alias_metadata_does_not_oscillate_on_repeated_batches(self):
        rows = [dict(SONG, confirmed=True, songId="108138", playedAtMs=NOW),
                dict(SONG, confirmed=True, title=SONG["title"] + " (Those Were The Days)",
                     songId="999", durationMs=240000, playedAtMs=NOW + 1000)]
        self.assertTrue(self.history.import_records(rows))
        first = self.history.page()
        writes = self.history._db.total_changes
        self.assertFalse(self.history.import_records(rows))
        self.assertEqual(self.history.page(), first)
        self.assertEqual(self.history._db.total_changes, writes)

    def test_import_requires_confirmed_play_and_never_interprets_monotonic_as_epoch(self):
        rows = [dict(SONG), dict(SONG, confirmed=1), dict(SONG, confirmed=True, status="failed"),
                dict(SONG, confirmed=True, status="queued"), dict(SONG, confirmed=True, status="sent"),
                dict(SONG, confirmed=True, playedAtMs=100000),
                dict(SONG, confirmed=True, lastPlayedAtMs=float("inf"))]
        self.assertFalse(self.history.import_records(rows))
        self.assertEqual(self.history.summary()["total"], 0)
        self.assertTrue(self.history.import_records([dict(SONG, confirmed=True, serverTimeMs=100000,
                                                        email="private@example.org")]))
        self.assertIsNone(self.item()["lastPlayedAtMs"])

    def test_page_is_latest_first_with_stable_ties_unknown_last_and_query(self):
        rows = [dict(SONG, title="歌曲 %03d" % index, confirmed=True, playedAtMs=NOW + index // 2)
                for index in range(110)]
        rows.append(dict(SONG, title="未知时间", confirmed=True))
        self.history.import_records(rows)
        actual, before = [], None
        while True:
            page = self.history.page(limit=40, before=before)
            self.assertEqual(page["total"], 111)
            actual.extend(page["items"])
            before = page["nextCursor"]
            if before is None:
                break
        self.assertEqual(len(actual), 111)
        self.assertEqual(len({item["id"] for item in actual}), 111)
        self.assertEqual(actual[-1]["title"], "未知时间")
        self.assertEqual(actual[:-1], sorted(actual[:-1], key=lambda r: (r["lastPlayedAtMs"], r["id"]), reverse=True))
        self.assertEqual(len(self.history.page(limit=100)["items"]), 100)
        self.assertEqual(self.history.page(query="歌曲 00")["total"], 10)
        self.assertEqual(self.history.page(query="林俊杰")["total"], 111)
        self.assertEqual(self.history.page(query="%_")["total"], 0)
        self.assertEqual(self.history.page(query="' OR 1=1 --")["total"], 0)

    def test_random_song_spans_full_distinct_archive_without_writing(self):
        rows = [dict(SONG, title="歌曲 %03d" % index, confirmed=True, playedAtMs=NOW + index)
                for index in range(55)]
        self.history.import_records(rows + rows)
        ordered = self.history.page(limit=100)["items"]
        writes = self.history._db.total_changes
        summary = self.history.summary()
        actual = []
        for index, expected in enumerate(ordered):
            with patch("ktv_sync.playback_history.secrets.randbelow", return_value=index) as draw:
                result = self.history.random_song()
            draw.assert_called_once_with(55)
            self.assertEqual(result, {"item": expected, **summary})
            actual.append(result["item"]["id"])
        self.assertEqual(len(set(actual)), 55)
        self.assertEqual(actual[-1], ordered[-1]["id"])  # Beyond the initial 40-song page.
        self.assertEqual(self.history._db.total_changes, writes)
        self.assertEqual(self.history.summary(), summary)

    def test_random_song_empty_and_single_without_known_song_id(self):
        with patch("ktv_sync.playback_history.secrets.randbelow") as draw:
            self.assertEqual(self.history.random_song(), {"item": None, "total": 0, "revision": 0})
            draw.assert_not_called()
        self.history.import_records([dict(SONG, confirmed=True)])
        item = self.item()
        self.assertIsNone(item["songId"])
        with patch("ktv_sync.playback_history.secrets.randbelow", return_value=0) as draw:
            result = self.history.random_song(exclude=item["id"])
        draw.assert_called_once_with(1)
        self.assertEqual(result, {"item": item, "total": 1, "revision": 1})

    def test_random_song_excludes_previous_only_when_alternatives_exist(self):
        self.history.import_records([dict(SONG, title="歌曲 %d" % i, confirmed=True, playedAtMs=NOW + i)
                                     for i in range(3)])
        ordered = self.history.page()["items"]
        for index, expected in enumerate([ordered[0], ordered[2]]):
            with patch("ktv_sync.playback_history.secrets.randbelow", return_value=index) as draw:
                result = self.history.random_song(exclude=ordered[1]["id"])
            draw.assert_called_once_with(2)
            self.assertEqual(result["item"], expected)
            self.assertEqual(result["total"], 3)
        with patch("ktv_sync.playback_history.secrets.randbelow", return_value=2) as draw:
            self.assertEqual(self.history.random_song(exclude="0" * 64)["item"], ordered[2])
        draw.assert_called_once_with(3)
        for exclude in ("", "' OR 1=1 --", "a" * 63, "A" * 64, 3, {}, True):
            with self.assertRaises(ValueError, msg=repr(exclude)):
                self.history.random_song(exclude=exclude)

    def test_cursor_bound_to_query_and_safe_against_malformed_inputs(self):
        self.history.import_records([dict(SONG, title="Song %d" % i, confirmed=True, playedAtMs=NOW)
                                     for i in range(3)])
        cursor = self.history.page(limit=1)["nextCursor"]
        invalid = ["", "../", "!@#", "a" * 513, 1, {},
                   base64.urlsafe_b64encode(b'{"v":NaN}').decode(),
                   base64.urlsafe_b64encode(b"[]").decode()]
        for before in invalid:
            with self.assertRaises(ValueError, msg=repr(before)):
                self.history.page(before=before)
        with self.assertRaises(ValueError):
            self.history.page(before=cursor, query="other")
        self.assertEqual(self.history.page(query="sOnG")["total"], 3)
        for limit in (0, -1, 101, True, 1.5, "40"):
            with self.assertRaises(ValueError):
                self.history.page(limit=limit)
        for query in (None, {}, "a" * 201):
            with self.assertRaises(ValueError):
                self.history.page(query=query)

    def test_keyset_page_does_not_repeat_rows_when_new_song_is_added(self):
        self.history.import_records([dict(SONG, title="Song %d" % i, confirmed=True, playedAtMs=NOW + i)
                                     for i in range(6)])
        first = self.history.page(limit=3)
        self.history.import_records([dict(SONG, title="new", confirmed=True, playedAtMs=NOW + 10)])
        second = self.history.page(limit=3, before=first["nextCursor"])
        self.assertFalse({r["id"] for r in first["items"]} & {r["id"] for r in second["items"]})
        self.assertEqual(len(second["items"]), 3)

    def test_database_write_failure_rolls_back_and_same_sample_can_retry(self):
        self.history._db.execute("""CREATE TRIGGER fail_insert BEFORE INSERT ON songs
            BEGIN SELECT RAISE(ABORT, 'simulated disk failure'); END""")
        with self.assertRaises(sqlite3.Error):
            self.history.observe(self.sample())
        self.assertIsNone(self.history._active)
        self.assertIsNone(self.history._last_sample_ms)
        self.assertEqual(self.history.summary(), {"revision": 0, "total": 0})
        self.history._db.execute("DROP TRIGGER fail_insert")
        self.assertTrue(self.history.observe(self.sample()))

    def test_import_failure_rolls_back_entire_batch(self):
        self.history._db.execute("""CREATE TRIGGER fail_second BEFORE INSERT ON songs
            WHEN NEW.title='second' BEGIN SELECT RAISE(ABORT, 'disk failure'); END""")
        with self.assertRaises(sqlite3.Error):
            self.history.import_records([dict(SONG, confirmed=True), dict(SONG, title="second", confirmed=True)])
        self.assertEqual(self.history.summary(), {"revision": 0, "total": 0})


if __name__ == "__main__":
    unittest.main()
