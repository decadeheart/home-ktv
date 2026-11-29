"""Queue order edits keep ownership/history and cannot race playback commands."""
import copy
import unittest

from ktv_sync.song_control import ControlError, SongControl
from tests.test_song_control import ALICE, BOB, Clock, MemoryStore


SONGS = [
    {"provider": "netease", "id": "101", "title": "第一首", "artist": "歌手", "durationMs": 30000},
    {"provider": "netease", "id": "102", "title": "第二首", "artist": "歌手", "durationMs": 30000},
    {"provider": "netease", "id": "103", "title": "第三首", "artist": "歌手", "durationMs": 30000},
]


class QueueOrderTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.store = MemoryStore()
        self.control = SongControl(self.store, "server-1", self.clock, auto_next_default=True)
        self.control.register_songs(SONGS)
        for index, song in enumerate(SONGS):
            self.control.add(song["id"], "add-%d" % index, actor=ALICE if index % 2 == 0 else BOB)
        self.entries = [row["entryId"] for row in self.control.queue]

    def ids(self):
        return [row["entryId"] for row in self.control.queue]

    def error(self, code, *args, **kwargs):
        with self.assertRaises(ControlError) as raised:
            self.control.move(*args, **kwargs)
        self.assertEqual(raised.exception.code, code)
        return raised.exception

    def observe(self, position, song=SONGS[0], **changes):
        self.clock.advance(500)
        sample = {"serverTimeMs": self.clock(), "trackKey": song["id"], "title": song["title"],
                  "artist": song["artist"], "durationMs": 30000, "state": "PLAYING", "active": True,
                  "speed": 1, "rawPositionMs": 0, "rawUpdatedMs": 1000, "estimatedPositionMs": position,
                  "syncStatus": "estimated", "sampleRttMs": 20}
        sample.update(changes)
        self.control.observe(sample, "bridge-1", ["play-song-v1"])

    def restart(self):
        self.store = MemoryStore(self.store.saved)
        self.control = SongControl(self.store, "server-2", self.clock)

    def test_up_down_top_follow_current_server_order_while_offline(self):
        first, second, third = self.entries
        self.assertFalse(self.control.available)
        self.control.move(third, "up", "move-1", actor=ALICE)
        self.assertEqual(self.ids(), [first, third, second])
        self.control.move(first, "down", "move-2", actor=BOB)
        self.assertEqual(self.ids(), [third, first, second])
        snapshot = self.control.move(second, "top", "move-3", actor=ALICE)
        self.assertEqual(self.ids(), [second, third, first])
        self.assertEqual([row["entryId"] for row in snapshot["queue"]], self.ids())
        self.assertIsNone(snapshot["command"])
        self.assertIsNone(self.control.delivery("bridge-1"))

    def test_moves_preserve_exact_entries_owners_and_history(self):
        rows = {row["entryId"]: copy.deepcopy(row) for row in self.control.queue}
        history = copy.deepcopy(self.control._history)
        self.control.move(self.entries[-1], "top", "move", actor=BOB)
        self.assertEqual({row["entryId"]: row for row in self.control.queue}, rows)
        self.assertEqual(self.control._history, history)
        self.assertEqual(self.store.saved["songControlHistory"], history)

    def test_same_song_multiple_entries_move_only_selected_entry(self):
        self.control.add(SONGS[0]["id"], "same-song-again", actor=BOB)
        duplicate = self.control.queue[-1]["entryId"]
        self.control.move(duplicate, "top", "move-duplicate", actor=ALICE)
        self.assertEqual(self.ids(), [duplicate] + self.entries)
        self.assertEqual(self.control.queue[0]["requestedBy"]["id"], BOB["id"])
        self.assertEqual(self.control.queue[1]["requestedBy"]["id"], ALICE["id"])

    def test_same_song_name_different_ids_are_not_used_as_entry_identity(self):
        self.control.register_songs([dict(SONGS[0], id="104")])
        self.control.add("104", "same-name", actor=ALICE)
        last = self.control.queue[-1]["entryId"]
        self.control.move(last, "top", "move-name", actor=BOB)
        self.assertEqual(self.control.queue[0]["id"], "104")
        self.assertEqual(self.control.queue[1]["id"], "101")

    def test_request_retries_do_not_move_twice_after_intervening_edit_or_restart(self):
        first, second, third = self.entries
        self.control.move(third, "up", "once", actor=ALICE)
        self.control.move(first, "down", "other", actor=BOB)
        expected = self.ids()
        writes = self.store.writes
        self.control.move(third, "up", "once", actor=dict(ALICE, name="新名字"))
        self.assertEqual(self.ids(), expected)
        self.assertEqual(self.store.writes, writes)
        self.restart()
        self.assertEqual(self.ids(), expected)
        self.control.move(third, "up", "once", actor=ALICE)
        self.assertEqual(self.ids(), expected)

    def test_same_request_id_is_scoped_by_actor(self):
        first, second, third = self.entries
        self.control.move(third, "up", "shared", actor=ALICE)
        self.control.move(third, "up", "shared", actor=BOB)
        self.assertEqual(self.ids(), [third, first, second])
        self.control.move(third, "up", "shared", actor=ALICE)
        self.assertEqual(self.ids(), [third, first, second])

    def test_request_conflicts_reject_changed_entry_direction_or_action(self):
        self.control.move(self.entries[-1], "up", "used", actor=ALICE)
        original = self.ids()
        self.error("idempotency_conflict", self.entries[-1], "top", "used", actor=ALICE)
        self.error("idempotency_conflict", self.entries[0], "up", "used", actor=ALICE)
        self.error("idempotency_conflict", self.entries[0], "up", "add-0", actor=ALICE)
        self.assertEqual(self.ids(), original)

    def test_boundary_noop_records_request_so_future_retry_stays_noop(self):
        first, second, third = self.entries
        for direction, entry in (("up", first), ("top", first), ("down", third)):
            self.control.move(entry, direction, "boundary-" + direction, actor=ALICE)
        self.assertEqual(self.ids(), self.entries)
        self.control.move(first, "down", "other-edit", actor=BOB)
        self.assertEqual(self.ids(), [second, first, third])
        writes = self.store.writes
        self.control.move(first, "top", "boundary-top", actor=ALICE)
        self.assertEqual(self.ids(), [second, first, third])
        self.assertEqual(self.store.writes, writes)

    def test_unknown_removed_and_invalid_inputs_do_not_consume_requests(self):
        self.error("entry_not_found", "missing-entry", "top", "unknown")
        self.control.remove(self.entries[-1])
        self.error("entry_not_found", self.entries[-1], "up", "removed")
        for entry in (None, True, 123, [], {}, "", "entry\n"):
            self.error("invalid_entry", entry, "up", "bad-entry")
        for direction in (None, True, 0, [], {}, "", "UP", " up", "bottom", "left"):
            self.error("invalid_direction", self.entries[0], direction, "bad-direction")
        for request in (None, [], "", "bad request"):
            self.error("invalid_request_id", self.entries[0], "up", request)
        self.error("invalid_actor", self.entries[0], "up", "bad-actor", actor={})
        for request in ("unknown", "removed", "bad-entry", "bad-direction", "bad-actor"):
            self.assertNotIn(request, self.control.requests)

    def test_retry_after_entry_removed_is_successful_without_resurrecting_it(self):
        entry = self.entries[-1]
        self.control.move(entry, "up", "original", actor=ALICE)
        self.control.remove(entry, actor=BOB)
        before = self.ids()
        self.control.move(entry, "up", "original", actor=ALICE)
        self.assertEqual(self.ids(), before)

    def test_pending_and_sent_playback_block_all_reordering_without_consuming_request(self):
        for deliver in (False, True):
            with self.subTest(deliver=deliver):
                self.setUp()
                self.observe(1000)
                self.control.next("play", actor=ALICE)
                if deliver:
                    self.control.delivery("bridge-1")
                before = copy.deepcopy(self.store.values)
                self.error("command_in_progress", self.entries[-1], "top", "blocked-move")
                self.assertEqual(self.store.values, before)
                self.assertEqual(self.ids(), self.entries)
                self.assertNotIn("blocked-move", self.control.requests)

    def test_duplicate_success_can_be_acknowledged_during_active_playback(self):
        self.control.move(self.entries[-1], "top", "before-play", actor=ALICE)
        expected = self.ids()
        self.observe(1000)
        self.control.next("play", actor=ALICE)
        command_id = self.control.command["id"]
        writes = self.store.writes
        self.control.move(self.entries[-1], "top", "before-play", actor=ALICE)
        self.assertEqual(self.ids(), expected)
        self.assertEqual(self.control.command["id"], command_id)
        self.assertEqual(self.store.writes, writes)

    def test_failed_storage_rolls_back_queue_request_history_and_allows_exact_retry(self):
        before = copy.deepcopy(self.store.values)
        history = copy.deepcopy(self.control._history)
        requests = dict(self.control.requests)
        revision = self.control.revision
        self.store.fail = True
        self.error("storage_error", self.entries[-1], "top", "save-retry", actor=BOB)
        self.assertEqual(self.ids(), self.entries)
        self.assertEqual(self.control.requests, requests)
        self.assertEqual(self.control._history, history)
        self.assertEqual(self.store.values, before)
        self.assertEqual(self.control.revision, revision)
        self.store.fail = False
        self.control.move(self.entries[-1], "top", "save-retry", actor=BOB)
        self.assertEqual(self.ids(), [self.entries[-1]] + self.entries[:-1])

    def test_manual_next_uses_reordered_head(self):
        self.control.move(self.entries[-1], "top", "first", actor=BOB)
        self.observe(1000)
        self.control.next("next", actor=ALICE)
        command = self.control.delivery("bridge-1")
        self.assertEqual(command["song"]["id"], SONGS[-1]["id"])
        self.assertEqual(self.control.command["entryId"], self.entries[-1])

    def test_reordering_preserves_auto_trajectory_and_natural_end_uses_new_head(self):
        for position in range(15000, 30000, 500):
            self.observe(position)
        trajectory = copy.deepcopy(self.control._auto_trajectory)
        history = copy.deepcopy(self.control._history)
        self.control.move(self.entries[-1], "top", "before-end", actor=BOB)
        self.assertTrue(self.control.auto_next_enabled)
        self.assertEqual(self.control._auto_trajectory, trajectory)
        self.assertEqual(self.control._history, history)
        self.assertIsNone(self.control.command)
        self.observe(0, SONGS[1], rawUpdatedMs=2000)
        command = self.control.delivery("bridge-1")
        self.assertEqual(command["song"]["id"], SONGS[-1]["id"])
        self.assertEqual(self.control.command["trigger"], "auto")
        self.assertEqual(len(self.control.queue), 3)

    def test_reordering_does_not_enable_auto_or_clear_failure_block(self):
        self.control.set_auto_next(False)
        self.control.move(self.entries[-1], "top", "off-move")
        self.assertFalse(self.control.auto_next_enabled)
        self.control.set_auto_next(True)
        self.control._commit(auto_blocked=True)
        self.control.move(self.entries[1], "top", "blocked-auto-move")
        self.assertTrue(self.control._auto_blocked)
        self.assertTrue(self.store.saved["autoNextBlocked"])


if __name__ == "__main__":
    unittest.main()
