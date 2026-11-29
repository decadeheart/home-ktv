"""No phone/network actions: durable queue and command confirmation state machine."""

import copy
import json
import unittest

from ktv_sync.song_control import ControlError, SongControl


SONG = {"provider": "netease", "id": "108138", "title": "那些你很冒险的梦",
        "artist": "林俊杰", "album": "学不会", "durationMs": 245000}
OTHER = {"provider": "netease", "id": "123", "title": "旧歌", "artist": "旧歌手"}
ALICE = {"id": "user-alice", "name": "同名用户", "email": "alice@example.com"}
BOB = {"id": "user-bob", "name": "同名用户", "email": "bob@example.net"}


class Clock:
    def __init__(self):
        self.value = 100000.0

    def __call__(self):
        return self.value

    def advance(self, milliseconds=500):
        self.value += milliseconds


class MemoryStore:
    def __init__(self, saved=None):
        self.values = copy.deepcopy(saved or {})
        self.saved = copy.deepcopy(self.values)
        self.fail = False
        self.writes = 0

    def save(self):
        if self.fail:
            raise OSError("test disk unavailable")
        self.saved = copy.deepcopy(self.values)
        self.writes += 1


class SongControlTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.store = MemoryStore()
        self.control = SongControl(self.store, "server-1", self.clock)
        self.control.register_songs([SONG, OTHER])

    def sample(self, song=OTHER, **changes):
        result = {"serverTimeMs": self.clock(), "title": song["title"], "artist": song["artist"],
                  "album": None, "durationMs": None, "trackKey": song["id"],
                  "state": "PLAYING", "active": True, "rawPositionMs": 0,
                  "rawUpdatedMs": 1000, "estimatedPositionMs": 10000}
        result.update(changes)
        return result

    def observe(self, song=OTHER, bridge="bridge-1", capabilities=None, receipt=None, **changes):
        return self.control.observe(self.sample(song, **changes), bridge,
                                    ["play-song-v1"] if capabilities is None else capabilities, receipt)

    def assertError(self, code, method, *args, **kwargs):
        with self.assertRaises(ControlError) as raised:
            method(*args, **kwargs)
        self.assertEqual(raised.exception.code, code)
        return raised.exception

    def start(self, queued=False, baseline=OTHER):
        self.observe(baseline)
        if queued:
            self.control.add(SONG["id"], "add-1")
            self.control.next("next-1")
        else:
            self.control.play(SONG["id"], "play-1")
        return self.control.delivery("bridge-1")

    def dispatched(self, command, **changes):
        self.clock.advance()
        receipt = {"id": command["id"], "status": "dispatched"}
        return self.observe(SONG, receipt=receipt, rawUpdatedMs=2000, **changes)

    def confirm(self):
        self.clock.advance()
        self.observe(SONG, rawUpdatedMs=2000)

    def restart(self):
        self.store = MemoryStore(self.store.saved)
        self.control = SongControl(self.store, "server-2", self.clock)

    def test_catalog_rejects_non_netease_and_non_numeric_ids(self):
        for identifier in ("1;reboot", "orpheus://song/108138", True, None, 0, -1,
                           "１２３", 1.1, "9" * 17, 9007199254740992):
            self.assertEqual(self.control.register_songs([dict(SONG, id=identifier)]), [])
            self.assertError("invalid_song", self.control.add, identifier, "bad")
        self.assertEqual(self.control.register_songs([dict(SONG, provider="lrclib")]), [])
        self.assertError("song_not_found", self.control.add, "999", "bad")

    def test_catalog_sanitizes_and_deduplicates_metadata(self):
        rows = self.control.register_songs([dict(SONG, id="0001", title=" A\nB\x00 ",
                                                 artist="歌手\t A", durationMs=float("nan"),
                                                 album="  ", secret="not-public"), dict(SONG, id=1)])
        self.assertEqual(rows, [{"id": "1", "title": "A B", "artist": "歌手 A",
                                 "album": None, "durationMs": None}])
        self.assertEqual(self.control.register_songs([dict(SONG, title=""), dict(SONG, artist=None)]), [])

    def test_offline_queue_and_idempotency_persist_after_removal_restart(self):
        first = self.control.add(SONG["id"], "add-1")
        entry = first["queue"][0]["entryId"]
        self.assertFalse(first["available"])
        self.control.add(SONG["id"], "add-1")
        self.assertEqual(len(self.control.snapshot()["queue"]), 1)
        self.control.remove(entry)
        self.restart()
        self.control.add(SONG["id"], "add-1")
        self.assertEqual(self.control.snapshot()["queue"], [])
        self.control.remove(entry)

    def test_queue_survives_restart_and_can_play_without_search(self):
        before = self.control.add(SONG["id"], "add-1")["queue"]
        self.restart()
        self.assertEqual(self.control.snapshot()["queue"], before)
        self.observe()
        self.control.next("next-1")
        self.assertEqual(self.control.delivery("bridge-1")["song"]["id"], SONG["id"])

    def test_bounded_queue_requests_and_catalog(self):
        for index in range(self.control.MAX_QUEUE):
            self.control.add(SONG["id"], "add-%d" % index)
        self.assertError("queue_full", self.control.add, SONG["id"], "overflow")
        self.assertNotIn("overflow", self.control.requests)
        for index in range(self.control.MAX_REQUESTS + 2):
            entry = self.control.queue[0]["entryId"]
            self.control.remove(entry)
            self.control.add(SONG["id"], "cycle-%d" % index)
        self.assertEqual(len(self.control.requests), self.control.MAX_REQUESTS)
        self.assertEqual(len(self.store.saved["songControlRequests"]), self.control.MAX_REQUESTS)
        rows = [dict(OTHER, id=str(index + 100000)) for index in range(self.control.MAX_CATALOG)]
        self.control.register_songs(rows)
        self.assertLessEqual(len(self.control.catalog), self.control.MAX_CATALOG)
        self.assertIn(SONG["id"], self.control.catalog)

    def test_request_reuse_different_action_or_song_rejected(self):
        self.control.add(SONG["id"], "used")
        self.assertError("idempotency_conflict", self.control.add, OTHER["id"], "used")
        self.assertError("idempotency_conflict", self.control.play, SONG["id"], "used")
        for invalid in (None, "", [], "x" * 129, "newline\n"):
            self.assertError("invalid_request_id", self.control.add, SONG["id"], invalid)

    def test_requires_fresh_control_capable_bridge(self):
        self.assertError("control_unavailable", self.control.play, SONG["id"], "play-1")
        for capabilities in ([], ["other"], "play-song-v1", {"play-song-v1": True}):
            self.observe(capabilities=capabilities)
            self.assertError("control_unavailable", self.control.play, SONG["id"], "play-1")
        self.observe(serverTimeMs=self.clock() - 3001)
        self.assertFalse(self.control.snapshot()["available"])
        self.observe(serverTimeMs=self.clock() + 251)
        self.assertFalse(self.control.snapshot()["available"])
        self.observe()
        self.assertTrue(self.control.snapshot()["available"])

    def test_one_active_command_and_same_request_is_idempotent(self):
        command = self.start()
        result = self.control.play(SONG["id"], "play-1")
        self.assertEqual(result["command"]["id"], command["id"])
        self.assertError("command_in_progress", self.control.play, OTHER["id"], "play-2")
        self.assertNotIn("play-2", self.control.requests)

    def test_delivery_is_bound_to_bridge_and_session_and_retries_same_id(self):
        command = self.start()
        self.assertEqual(command["action"], "play")
        self.assertEqual(command["serverSessionId"], "server-1")
        self.assertEqual(command["bridgeId"], "bridge-1")
        self.assertEqual(command["expiresAtMs"] - command["issuedAtMs"], 20000)
        self.assertIsNone(self.control.delivery("another-bridge"))
        self.assertEqual(self.control.delivery("bridge-1"), command)
        self.dispatched(command)
        self.assertIsNone(self.control.delivery("bridge-1"))

    def test_queue_removed_only_after_later_playing_confirmation(self):
        command = self.start(queued=True)
        self.control.add(SONG["id"], "add-duplicate")
        other_entry = self.control.queue[1]["entryId"]
        self.assertEqual(self.dispatched(command), command["id"])
        self.assertEqual(self.control.snapshot()["command"]["status"], "sent")
        self.assertEqual(len(self.control.queue), 2)
        self.confirm()
        final = self.control.snapshot()
        self.assertEqual(final["command"]["status"], "succeeded")
        self.assertEqual([row["entryId"] for row in final["queue"]], [other_entry])
        self.assertIsNone(self.control.delivery("bridge-1"))

    def test_matching_song_before_receipt_never_confirms(self):
        command = self.start()
        self.clock.advance()
        self.observe(SONG, rawUpdatedMs=2000)
        self.assertEqual(self.control.snapshot()["command"]["status"], "sent")
        self.dispatched(command)
        self.assertEqual(self.control.snapshot()["command"]["status"], "sent")
        self.confirm()
        self.assertEqual(self.control.snapshot()["command"]["status"], "succeeded")

    def test_receipt_sample_cannot_confirm_even_with_future_clock_mapping(self):
        command = self.start()
        self.dispatched(command, serverTimeMs=self.clock() + 600)
        self.assertEqual(self.control.snapshot()["command"]["status"], "sent")
        # The first receipt sample was 100 ms ahead after advance(500).
        self.clock.advance(50)
        self.observe(SONG, rawUpdatedMs=2000)
        self.assertEqual(self.control.snapshot()["command"]["status"], "sent")
        self.clock.advance(100)
        self.observe(SONG, rawUpdatedMs=2000)
        self.assertEqual(self.control.snapshot()["command"]["status"], "succeeded")

    def test_duplicate_receipt_does_not_move_confirmation_barrier(self):
        command = self.start()
        self.dispatched(command)
        self.clock.advance()
        ack = self.observe(SONG, rawUpdatedMs=2000,
                           receipt={"id": command["id"], "status": "dispatched"})
        self.assertEqual(ack, command["id"])
        self.assertEqual(self.control.snapshot()["command"]["status"], "succeeded")

    def test_matching_ignores_missing_duration_but_requires_artist_and_version(self):
        command = self.start()
        self.dispatched(command)
        for changes in ({"artist": "其他歌手"}, {"title": SONG["title"] + " (Live)"},
                        {"state": "PAUSED"}, {"active": False}):
            self.clock.advance()
            self.observe(SONG, rawUpdatedMs=2000, **changes)
            self.assertEqual(self.control.snapshot()["command"]["status"], "sent")
        self.confirm()
        self.assertEqual(self.control.snapshot()["command"]["status"], "succeeded")

    def test_complete_artist_set_and_normalized_titles_confirm(self):
        collaborative = dict(SONG, title="歌曲 (普通说明)", artist="A/B")
        self.control.register_songs([collaborative])
        command = self.start()
        self.dispatched(command)
        self.clock.advance()
        self.observe(collaborative, title="歌曲", artist="B / A", rawUpdatedMs=2000)
        self.assertEqual(self.control.snapshot()["command"]["status"], "succeeded")

    def test_same_song_old_playing_sample_does_not_confirm(self):
        command = self.start(baseline=SONG)
        self.clock.advance()
        self.observe(SONG, receipt={"id": command["id"], "status": "dispatched"})
        self.clock.advance()
        self.observe(SONG)
        self.assertEqual(self.control.snapshot()["command"]["status"], "sent")
        self.clock.advance()
        self.observe(SONG, rawUpdatedMs=2000, rawPositionMs=60000)
        self.assertEqual(self.control.snapshot()["command"]["status"], "sent")
        self.clock.advance()
        self.observe(SONG, rawUpdatedMs=2000, estimatedPositionMs=500)
        self.assertEqual(self.control.snapshot()["command"]["status"], "succeeded")

    def test_same_song_constant_raw_zero_does_not_hide_old_recording_progress(self):
        self.observe(SONG, estimatedPositionMs=120000)
        self.control.play(SONG["id"], "play-1")
        command = self.control.delivery("bridge-1")
        self.dispatched(command)
        for position in (120000, None, float("nan")):
            self.clock.advance()
            self.observe(SONG, rawPositionMs=0, rawUpdatedMs=2000, estimatedPositionMs=position)
            self.assertEqual(self.control.snapshot()["command"]["status"], "sent")
        self.clock.advance()
        self.observe(SONG, rawPositionMs=0, rawUpdatedMs=2000, estimatedPositionMs=1000)
        self.assertEqual(self.control.snapshot()["command"]["status"], "succeeded")

    def test_changed_title_without_changed_anchor_or_track_does_not_confirm(self):
        command = self.start()
        self.clock.advance()
        self.observe(SONG, trackKey=OTHER["id"], receipt={"id": command["id"], "status": "dispatched"})
        self.clock.advance()
        self.observe(SONG, trackKey=OTHER["id"])
        self.assertEqual(self.control.snapshot()["command"]["status"], "sent")
        self.clock.advance()
        self.observe(SONG, trackKey=OTHER["id"], rawUpdatedMs=2000)
        self.assertEqual(self.control.snapshot()["command"]["status"], "succeeded")

    def test_failure_keeps_queue_and_allows_explicit_new_request(self):
        command = self.start(queued=True)
        ack = self.observe(receipt={"id": command["id"], "status": "failed", "message": "手机已断开"})
        self.assertEqual(ack, command["id"])
        self.assertEqual(self.control.snapshot()["command"]["status"], "failed")
        self.assertEqual(len(self.control.queue), 1)
        self.assertIsNone(self.control.delivery("bridge-1"))
        self.control.next("retry-next")
        self.assertNotEqual(self.control.delivery("bridge-1")["id"], command["id"])

    def test_unknown_stale_and_duplicate_terminal_receipts_ack_without_effect(self):
        command = self.start()
        for status in ("failed", "dispatched"):
            ack = self.observe(receipt={"id": "old-command", "status": status})
            self.assertEqual(ack, "old-command")
            self.assertEqual(self.control.snapshot()["command"]["status"], "sent")
        for receipt in ({"id": "old-command", "status": "succeeded"},
                        {"id": "bad\n", "status": "failed"}, [], None):
            self.assertIsNone(self.observe(receipt=receipt))
        self.dispatched(command)
        self.confirm()
        self.assertEqual(self.observe(receipt={"id": command["id"], "status": "failed"}), command["id"])
        self.assertEqual(self.control.snapshot()["command"]["status"], "succeeded")

    def test_active_queue_item_cannot_be_removed(self):
        self.start(queued=True)
        entry = self.control.queue[0]["entryId"]
        self.assertError("command_in_progress", self.control.remove, entry)
        self.assertEqual(len(self.control.queue), 1)
        self.control.remove("already-missing")
        self.assertError("invalid_entry", self.control.remove, None)

    def test_immediate_play_only_removes_explicit_matching_entry(self):
        self.control.add(SONG["id"], "add-1")
        entry = self.control.queue[0]["entryId"]
        self.observe()
        self.assertError("entry_not_found", self.control.play, OTHER["id"], "invalid", entry)
        self.control.play(SONG["id"], "play-1", entry)
        command = self.control.delivery("bridge-1")
        self.dispatched(command)
        self.confirm()
        self.assertEqual(self.control.queue, [])

    def test_immediate_play_without_entry_preserves_same_song_queue(self):
        self.control.add(SONG["id"], "add-1")
        command = self.start()
        self.dispatched(command)
        self.confirm()
        self.assertEqual(len(self.control.queue), 1)

    def test_disconnect_cancels_pending_and_reconnect_never_replays(self):
        self.observe()
        self.control.play(SONG["id"], "play-1")
        self.clock.advance(3001)
        self.observe()  # No timer tick was needed during the gap.
        self.assertEqual(self.control.snapshot()["command"]["status"], "failed")
        self.assertIsNone(self.control.delivery("bridge-1"))
        self.control.play(SONG["id"], "play-1")
        self.assertIsNone(self.control.delivery("bridge-1"))

    def test_bridge_change_or_capability_loss_cancels_sent_command(self):
        self.start()
        self.observe(bridge="bridge-2")
        self.assertEqual(self.control.snapshot()["command"]["status"], "failed")
        self.assertIsNone(self.control.delivery("bridge-2"))
        self.assertIsNone(self.control.delivery("bridge-1"))
        self.control.play(SONG["id"], "play-2")
        self.control.delivery("bridge-2")
        self.observe(bridge="bridge-2", capabilities=[])
        self.assertEqual(self.control.snapshot()["command"]["status"], "failed")

    def test_twenty_second_timeout_preserves_queue_without_auto_advance(self):
        self.start(queued=True)
        for _ in range(10):
            self.clock.advance(2000)
            self.observe(state="STOPPED")
        final = self.control.snapshot()
        self.assertEqual(final["command"]["status"], "failed")
        self.assertIn("20 秒", final["command"]["message"])
        self.assertEqual(len(final["queue"]), 1)
        self.assertIsNone(self.control.delivery("bridge-1"))

    def test_song_end_never_automatically_starts_next_queue_entry(self):
        command = self.start(queued=True)
        self.control.add(OTHER["id"], "add-2")
        self.dispatched(command)
        self.confirm()
        self.clock.advance()
        self.observe(SONG, state="STOPPED")
        self.assertIsNone(self.control.delivery("bridge-1"))
        self.assertEqual(self.control.snapshot()["command"]["status"], "succeeded")
        self.assertEqual(len(self.control.queue), 1)

    def test_restart_cancels_pending_and_sent_and_dedupes_play(self):
        for deliver in (False, True):
            with self.subTest(deliver=deliver):
                self.setUp()
                self.observe()
                original = self.control.play(SONG["id"], "play-1")["command"]["id"]
                if deliver:
                    self.control.delivery("bridge-1")
                self.restart()
                self.assertEqual(self.control.snapshot()["command"]["status"], "failed")
                self.assertEqual(self.store.saved["songControlCommand"]["status"], "failed")
                self.observe()
                # Catalog was deliberately not re-registered on this server.
                duplicate = self.control.play(SONG["id"], "play-1")
                self.assertEqual(duplicate["command"]["id"], original)
                self.assertIsNone(self.control.delivery("bridge-1"))

    def test_restart_dedupes_next_and_preserves_unconfirmed_entry(self):
        command = self.start(queued=True)
        self.restart()
        self.observe()
        result = self.control.next("next-1")
        self.assertEqual(result["command"]["id"], command["id"])
        self.assertEqual(len(result["queue"]), 1)
        self.assertIsNone(self.control.delivery("bridge-1"))

    def test_disk_failure_does_not_accept_or_dispatch_mutation(self):
        self.observe()
        previous = copy.deepcopy(self.store.values)
        self.store.fail = True
        self.assertError("storage_error", self.control.add, SONG["id"], "add-1")
        self.assertEqual(self.control.queue, [])
        self.assertEqual(self.store.values, previous)
        self.assertError("storage_error", self.control.play, SONG["id"], "play-1")
        self.assertIsNone(self.control.command)
        self.assertNotIn("play-1", self.control.requests)
        self.assertIsNone(self.control.delivery("bridge-1"))
        self.store.fail = False
        self.control.play(SONG["id"], "play-1")
        self.store.fail = True
        self.assertError("storage_error", self.control.delivery, "bridge-1")
        self.assertEqual(self.control.command["status"], "pending")

    def test_snapshot_copies_state_and_unchanged_observation_does_not_write(self):
        self.control.add(SONG["id"], "add-1")
        snapshot = self.control.snapshot()
        snapshot["queue"][0]["title"] = "mutated"
        self.assertEqual(self.control.queue[0]["title"], SONG["title"])
        self.observe()
        before, writes = self.control.revision, self.store.writes
        self.observe()
        self.assertEqual(self.control.revision, before)
        self.assertEqual(self.store.writes, writes)

    def test_malformed_saved_data_is_not_executable(self):
        self.store = MemoryStore({"songQueue": [None, {"id": "1"}], "songControlRequests": [],
                                  "songControlCommand": {"id": "incomplete", "status": "pending"},
                                  "songControlRevision": -1})
        self.control = SongControl(self.store, "new", self.clock)
        self.assertEqual(self.control.queue, [])
        self.assertIsNone(self.control.command)
        self.observe()
        self.assertIsNone(self.control.delivery("bridge-1"))

    def test_queue_requester_is_masked_stable_and_persistent(self):
        result = self.control.add(SONG["id"], "request", actor=ALICE)
        owner = {"id": ALICE["id"], "name": ALICE["name"], "maskedEmail": "al***@example.com"}
        self.assertEqual(result["queue"][0]["requestedBy"], owner)
        self.assertNotIn(ALICE["email"], json.dumps(result))
        self.assertNotIn(ALICE["email"], json.dumps(self.store.saved))
        self.restart()
        self.assertEqual(self.control.snapshot()["queue"][0]["requestedBy"], owner)
        self.assertEqual(self.control.history(ALICE["id"])[0]["requestedBy"], owner)

    def test_same_request_id_is_scoped_to_each_actor_and_legacy_local_caller(self):
        for actor in (None, ALICE, BOB):
            self.control.add(SONG["id"], "shared-request", actor=actor)
        self.assertEqual(len(self.control.queue), 3)
        self.assertEqual(len({row["entryId"] for row in self.control.queue}), 3)
        self.restart()
        for actor in (None, ALICE, BOB):
            self.control.add(SONG["id"], "shared-request", actor=actor)
        self.assertEqual(len(self.control.queue), 3)
        self.assertEqual(len(self.control.history(ALICE["id"])), 1)
        self.assertEqual(len(self.control.history(BOB["id"])), 1)
        self.assertError("idempotency_conflict", self.control.add, OTHER["id"], "shared-request", actor=ALICE)

    def test_actor_name_or_email_changes_do_not_create_duplicate_order(self):
        self.control.add(SONG["id"], "request", actor=ALICE)
        changed = dict(ALICE, name="改名后", email="new@example.org")
        self.control.add(SONG["id"], "request", actor=changed)
        self.assertEqual(len(self.control.queue), 1)
        self.assertEqual(self.control.queue[0]["requestedBy"]["name"], ALICE["name"])
        self.assertEqual(self.control.history(ALICE["id"])[0]["requestedBy"]["maskedEmail"], "al***@example.com")

    def test_queue_owner_and_play_operator_remain_distinct_after_success(self):
        self.control.add(SONG["id"], "add", actor=ALICE)
        entry = self.control.queue[0]["entryId"]
        created = self.control.history(ALICE["id"])[0]["createdAtMs"]
        self.observe()
        pending = self.control.next("next", actor=BOB)["command"]
        self.assertEqual(pending["requestedBy"]["id"], ALICE["id"])
        self.assertEqual(pending["operatedBy"]["id"], BOB["id"])
        command = self.control.delivery("bridge-1")
        self.assertNotIn("requestedBy", command)
        self.assertNotIn("operatedBy", command)
        self.assertNotIn("email", json.dumps(command).lower())
        self.assertEqual(self.control.history(ALICE["id"])[0]["status"], "sent")
        self.dispatched(command)
        self.confirm()
        self.assertEqual(self.control.queue, [])
        history = self.control.history(ALICE["id"])
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["id"], entry)
        self.assertEqual(history[0]["status"], "succeeded")
        self.assertEqual(history[0]["createdAtMs"], created)
        self.assertGreaterEqual(history[0]["updatedAtMs"], created)
        self.assertGreater(created, 1700000000000)  # Epoch time, not monotonic uptime.
        self.assertEqual(history[0]["operatedBy"]["id"], BOB["id"])
        self.assertEqual(self.control.history(BOB["id"]), [])
        self.restart()
        self.assertEqual(self.control.history(ALICE["id"]), history)
        public = self.control.snapshot()["command"]
        self.assertEqual(public["requestedBy"]["id"], ALICE["id"])
        self.assertEqual(public["operatedBy"]["id"], BOB["id"])
        self.assertNotIn(ALICE["email"], json.dumps(public))
        self.assertNotIn(BOB["email"], json.dumps(public))

    def test_play_explicit_queue_entry_preserves_owner_and_direct_play_has_own_owner(self):
        self.control.add(SONG["id"], "add", actor=ALICE)
        entry = self.control.queue[0]["entryId"]
        self.observe()
        queued = self.control.play(SONG["id"], "play-queue", entry, actor=BOB)["command"]
        self.assertEqual(queued["requestedBy"]["id"], ALICE["id"])
        command = self.control.delivery("bridge-1")
        self.observe(receipt={"id": command["id"], "status": "failed"})
        direct = self.control.play(SONG["id"], "play-direct", actor=BOB)["command"]
        self.assertEqual(direct["requestedBy"]["id"], BOB["id"])
        self.assertEqual(direct["operatedBy"]["id"], BOB["id"])
        command = self.control.delivery("bridge-1")
        self.dispatched(command)
        self.confirm()
        self.assertEqual(len(self.control.queue), 1)
        self.assertEqual(self.control.history(ALICE["id"])[0]["status"], "failed")
        self.assertEqual(self.control.history(BOB["id"])[0]["status"], "succeeded")

    def test_other_actor_removal_updates_owner_history_without_claiming_it(self):
        self.control.add(SONG["id"], "add", actor=ALICE)
        entry = self.control.queue[0]["entryId"]
        self.control.remove(entry, actor=BOB)
        history = self.control.history(ALICE["id"])
        self.assertEqual(history[0]["status"], "removed")
        self.assertEqual(history[0]["userId"], ALICE["id"])
        self.assertEqual(history[0]["requestedBy"]["id"], ALICE["id"])
        self.assertEqual(history[0]["operatedBy"]["id"], BOB["id"])
        self.assertEqual(self.control.history(BOB["id"]), [])
        self.control.remove(entry, actor=ALICE)
        self.assertEqual(self.control.history(ALICE["id"]), history)

    def test_failed_queued_order_reuses_original_history_and_creation_time_on_retry(self):
        self.control.add(SONG["id"], "add", actor=ALICE)
        created = self.control.history(ALICE["id"])[0]["createdAtMs"]
        self.observe()
        self.control.next("next", actor=BOB)
        command = self.control.delivery("bridge-1")
        self.observe(receipt={"id": command["id"], "status": "failed"})
        self.assertEqual(self.control.history(ALICE["id"])[0]["status"], "failed")
        self.control.next("retry", actor=ALICE)
        history = self.control.history(ALICE["id"])
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["status"], "queued")
        self.assertEqual(history[0]["createdAtMs"], created)
        self.assertEqual(history[0]["requestedBy"]["id"], ALICE["id"])
        self.assertEqual(history[0]["operatedBy"]["id"], ALICE["id"])

    def test_restart_marks_actor_play_history_failed_and_retry_does_not_dispatch(self):
        self.observe()
        original = self.control.play(SONG["id"], "play", actor=ALICE)["command"]
        self.control.delivery("bridge-1")
        self.assertEqual(self.control.history(ALICE["id"])[0]["status"], "sent")
        self.restart()
        history = self.control.history(ALICE["id"])
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["status"], "failed")
        self.observe()
        duplicate = self.control.play(SONG["id"], "play", actor=ALICE)["command"]
        self.assertEqual(duplicate["id"], original["id"])
        self.assertIsNone(self.control.delivery("bridge-1"))
        self.assertEqual(self.control.history(ALICE["id"]), history)
        self.control.register_songs([SONG])
        own = self.control.play(SONG["id"], "play", actor=BOB)["command"]
        self.assertNotEqual(own["id"], original["id"])
        self.assertEqual(own["requestedBy"]["id"], BOB["id"])

    def test_history_only_returns_owner_records_newest_activity_first_and_copies(self):
        self.control.add(SONG["id"], "first", actor=ALICE)
        first = self.control.queue[0]["entryId"]
        self.control.add(OTHER["id"], "second", actor=ALICE)
        second = self.control.queue[1]["entryId"]
        self.control.add(SONG["id"], "bob", actor=BOB)
        self.assertEqual([row["id"] for row in self.control.history(ALICE["id"])], [second, first])
        self.control.remove(first, actor=BOB)
        history = self.control.history(ALICE["id"])
        self.assertEqual([row["id"] for row in history], [first, second])
        history[0]["requestedBy"]["id"] = BOB["id"]
        self.assertEqual(self.control.history(ALICE["id"])[0]["requestedBy"]["id"], ALICE["id"])
        for identifier in (None, "unknown", [], "invalid\n"):
            self.assertEqual(self.control.history(identifier), [])

    def test_history_is_bounded_but_keeps_still_queued_order(self):
        self.control.MAX_HISTORY = 5
        self.control.add(SONG["id"], "long-queued", actor=ALICE)
        protected = self.control.queue[0]["entryId"]
        for index in range(10):
            self.control.add(OTHER["id"], "bob-%d" % index, actor=BOB)
            self.control.remove(self.control.queue[-1]["entryId"], actor=BOB)
        self.assertEqual(len(self.control._history), 5)
        self.assertEqual(len(self.store.saved["songControlHistory"]), 5)
        self.assertEqual(self.control.history(ALICE["id"])[0]["id"], protected)
        self.assertEqual(len(self.control.history(BOB["id"])), 4)

    def test_actor_history_and_queue_roll_back_together_when_save_fails(self):
        self.store.fail = True
        self.assertError("storage_error", self.control.add, SONG["id"], "add", actor=ALICE)
        self.assertEqual(self.control.queue, [])
        self.assertEqual(self.control.history(ALICE["id"]), [])
        self.store.fail = False
        self.control.add(SONG["id"], "add", actor=ALICE)
        before_history = self.control.history(ALICE["id"])
        before_saved = copy.deepcopy(self.store.saved)
        self.store.fail = True
        self.assertError("storage_error", self.control.remove, self.control.queue[0]["entryId"], actor=BOB)
        self.assertEqual(self.control.history(ALICE["id"]), before_history)
        self.assertEqual(self.store.values, before_saved)
        self.observe()
        self.assertError("storage_error", self.control.next, "next", actor=BOB)
        self.assertEqual(self.control.history(ALICE["id"]), before_history)
        self.assertIsNone(self.control.command)
        self.store.fail = False
        self.control.next("next", actor=BOB)
        command = self.control.delivery("bridge-1")
        self.dispatched(command)
        before_history = self.control.history(ALICE["id"])
        self.store.fail = True
        self.assertError("storage_error", self.confirm)
        self.assertEqual(self.control.history(ALICE["id"]), before_history)
        self.assertEqual(len(self.control.queue), 1)
        self.assertEqual(self.control.command["status"], "sent")

    def test_legacy_queue_has_no_owner_and_operator_cannot_claim_it(self):
        self.store = MemoryStore({"songQueue": [dict(SONG, entryId="legacy-entry")]})
        self.control = SongControl(self.store, "server-1", self.clock)
        self.assertIsNone(self.control.queue[0]["requestedBy"])
        self.observe()
        command = self.control.next("next", actor=BOB)["command"]
        self.assertIsNone(command["requestedBy"])
        self.assertEqual(command["operatedBy"]["id"], BOB["id"])
        self.assertEqual(self.control.history(BOB["id"]), [])

    def test_malformed_actor_rejected_and_email_as_name_masked(self):
        for actor in ("alice", {}, {"id": []}, {"id": "bad\n"}):
            self.assertError("invalid_actor", self.control.add, SONG["id"], "add", actor=actor)
        result = self.control.add(SONG["id"], "add", actor=dict(ALICE, name=ALICE["email"]))
        self.assertEqual(result["queue"][0]["requestedBy"]["name"], "al***@example.com")
        self.assertNotIn(ALICE["email"], json.dumps(result))

    def test_loaded_history_rederives_owner_and_drops_unexpected_private_fields(self):
        self.control.add(SONG["id"], "add", actor=ALICE)
        self.store.saved["songControlHistory"][0].update(userId=BOB["id"], email=ALICE["email"], secret="private")
        self.restart()
        self.assertEqual(self.control.history(BOB["id"]), [])
        history = self.control.history(ALICE["id"])
        self.assertEqual(history[0]["userId"], ALICE["id"])
        self.assertNotIn("email", history[0])
        self.assertNotIn("secret", history[0])


if __name__ == "__main__":
    unittest.main()
