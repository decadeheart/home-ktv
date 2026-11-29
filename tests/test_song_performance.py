"""Display attribution and one-time dedications after durable phone confirmation."""

import copy
import json
import unittest

from ktv_sync.song_control import ControlError, SongControl
from tests.test_song_control import ALICE, BOB, Clock, MemoryStore, OTHER, SONG


PERFORMANCE = {"singers": ["小明", "小红"], "dedication": "这首歌送给你"}
EMPTY = {"singers": [], "dedication": ""}
NATIVE = {"id": "999", "title": "手机原列表下一首", "artist": "另一位歌手"}


class SongPerformanceTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.store = MemoryStore()
        self.control = SongControl(self.store, "server-1", self.clock)
        self.control.register_songs([SONG, OTHER])

    def observe(self, song=OTHER, advance=500, receipt=None, **changes):
        self.clock.advance(advance)
        sample = {"serverTimeMs": self.clock(), "title": song["title"], "artist": song["artist"],
                  "album": None, "durationMs": None, "trackKey": song["id"], "state": "PLAYING",
                  "active": True, "rawPositionMs": 0, "rawUpdatedMs": 1000,
                  "estimatedPositionMs": 10000, "speed": 1, "syncStatus": "estimated"}
        sample.update(changes)
        return self.control.observe(sample, "bridge-1", ["play-song-v1"], receipt=receipt)

    def restart(self):
        self.store = MemoryStore(self.store.saved)
        self.control = SongControl(self.store, "server-2", self.clock)
        self.control.register_songs([SONG, OTHER])

    def error(self, code, method, *args, **kwargs):
        with self.assertRaises(ControlError) as caught:
            method(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def queued(self, performance=PERFORMANCE, request="add", actor=ALICE):
        self.control.add(SONG["id"], request, actor=actor, performance=copy.deepcopy(performance))
        return self.control.queue[-1]["entryId"]

    def send(self):
        command = self.control.delivery("bridge-1")
        self.assertIsNotNone(command)
        return command

    def receipt(self, command, song=SONG, **changes):
        changes.setdefault("rawUpdatedMs", 2000)
        changes.setdefault("estimatedPositionMs", 100)
        return self.observe(song, receipt={"id": command["id"], "status": "dispatched"}, **changes)

    def confirm(self, song=SONG, **changes):
        changes.setdefault("rawUpdatedMs", 2000)
        changes.setdefault("estimatedPositionMs", 600)
        return self.observe(song, **changes)

    def test_queue_metadata_is_distinct_from_real_owner_and_is_not_mutable_by_caller(self):
        supplied = copy.deepcopy(PERFORMANCE)
        snapshot = self.control.add(SONG["id"], "add", actor=ALICE, performance=supplied)
        supplied["singers"].append("forged")
        supplied["dedication"] = "changed"
        snapshot["queue"][0]["performance"]["singers"].clear()
        entry = self.control.queue[0]
        self.assertEqual(entry["performance"], PERFORMANCE)
        self.assertEqual(entry["requestedBy"]["id"], ALICE["id"])
        self.assertEqual(entry["requestedBy"]["name"], ALICE["name"])
        self.assertNotIn("email", json.dumps(entry["performance"]))
        self.assertEqual(self.control.history(ALICE["id"])[0]["performance"], PERFORMANCE)
        self.assertEqual(self.control.history(BOB["id"]), [])
        self.assertEqual(self.control.drain_dedications(), [])

    def test_defaults_and_partial_performance_are_canonical(self):
        for index, performance in enumerate((None, {}, {"singers": []}, {"dedication": ""})):
            self.control.add(SONG["id"], "empty-%d" % index, performance=performance)
            self.assertEqual(self.control.queue[-1]["performance"], EMPTY)
        self.control.add(SONG["id"], "single", performance={"singers": ["一位歌友"]})
        self.assertEqual(self.control.queue[-1]["performance"], {"singers": ["一位歌友"], "dedication": ""})
        self.control.add(SONG["id"], "message", performance={"dedication": "祝你开心"})
        self.assertEqual(self.control.queue[-1]["performance"], {"singers": [], "dedication": "祝你开心"})

    def test_control_whitespace_and_unicode_are_cleaned_without_truncation(self):
        supplied = {"singers": [" \t小\x00明\n 同学\u202e ", "e\u0301" * 32],
                    "dedication": " \t大家\x00\n开心\u202e "}
        self.control.add(SONG["id"], "clean", performance=supplied)
        self.assertEqual(self.control.queue[0]["performance"],
                         {"singers": ["小明 同学", "é" * 32], "dedication": "大家 开心"})
        self.control.add(SONG["id"], "maximum", performance={"singers": ["唱" * 32, "歌" * 32], "dedication": "福" * 60})
        self.assertEqual(len(self.control.queue[-1]["performance"]["dedication"]), 60)

    def test_invalid_performance_rejected_before_state_or_idempotency_changes(self):
        invalid = [False, "text", [], 1, {"singers": None}, {"singers": "Alice"},
                   {"singers": ("Alice",)}, {"singers": ["A", "B", "C"]},
                   {"singers": [""]}, {"singers": [" \x00\u202e "]}, {"singers": [None]},
                   {"singers": [1]}, {"singers": ["名" * 33]}, {"dedication": None},
                   {"dedication": []}, {"dedication": False}, {"dedication": "福" * 61},
                   {"requestedBy": ALICE}, {"singers": [], "admin": True}]
        for value in invalid:
            with self.subTest(value=value):
                self.error("invalid_performance", self.control.add, SONG["id"], "retry", performance=value)
                self.error("invalid_performance", self.control.play, SONG["id"], "retry-play", performance=value)
        self.assertEqual(self.control.queue, [])
        self.assertEqual(self.control.requests, {})
        self.assertEqual(self.store.writes, 0)
        self.queued(request="retry")

    def test_idempotency_normalizes_metadata_and_detects_content_changes(self):
        entry = self.queued()
        self.control.add(SONG["id"], "add", actor=ALICE,
                         performance={"singers": [" 小明 ", "小红"], "dedication": "这首歌送给你"})
        self.assertEqual([row["entryId"] for row in self.control.queue], [entry])
        for performance in ({"singers": ["小红", "小明"], "dedication": PERFORMANCE["dedication"]},
                            dict(PERFORMANCE, dedication="另一个祝福"), EMPTY):
            self.error("idempotency_conflict", self.control.add, SONG["id"], "add", actor=ALICE, performance=performance)
        self.control.add(SONG["id"], "add", actor=BOB, performance=PERFORMANCE)
        self.assertEqual(len(self.control.queue), 2)

    def test_nonempty_fingerprint_is_bounded_and_survives_restart(self):
        maximum = {"singers": ["🌻" * 32, "名" * 32], "dedication": "福" * 60}
        self.control.add(SONG["id"], "long", actor=ALICE, performance=maximum)
        fingerprint = next(iter(self.control.requests.values()))
        self.assertLessEqual(len(fingerprint), 1000)
        self.assertIn("performanceHash", json.loads(fingerprint))
        self.assertNotIn("福", fingerprint)
        self.restart()
        self.control.add(SONG["id"], "long", actor=ALICE, performance=maximum)
        self.assertEqual(len(self.control.queue), 1)
        self.assertEqual(self.control.queue[0]["performance"], maximum)

    def test_default_fingerprints_and_legacy_saved_rows_remain_compatible(self):
        self.control.add(SONG["id"], "old-add")
        self.assertEqual(json.loads(self.control.requests["old-add"]), {"action": "add", "songId": SONG["id"]})
        self.observe()
        self.control.play(SONG["id"], "old-play")
        self.assertEqual(json.loads(self.control.requests["old-play"]),
                         {"action": "play", "songId": SONG["id"], "entryId": None})
        for row in self.store.saved["songQueue"] + self.store.saved["songControlHistory"]:
            row.pop("performance", None)
        self.store.saved["songControlCommand"].pop("performance", None)
        self.restart()
        self.control.add(SONG["id"], "old-add", performance=EMPTY)
        self.control.play(SONG["id"], "old-play", performance={})
        self.assertEqual(len(self.control.queue), 1)
        self.assertEqual(self.control.queue[0]["performance"], EMPTY)
        self.assertEqual(self.control.snapshot()["command"]["performance"], EMPTY)
        self.assertTrue(all(row["performance"] == EMPTY for row in self.control._history))
        self.assertEqual(self.control.drain_dedications(), [])

    def test_move_restart_remove_preserve_entry_performance_and_original_owner(self):
        entry = self.queued()
        self.control.add(OTHER["id"], "other", actor=BOB)
        self.control.move(entry, "down", "move", actor=BOB)
        self.assertEqual(self.control.queue[-1]["performance"], PERFORMANCE)
        self.restart()
        self.assertEqual(self.control.queue[-1]["performance"], PERFORMANCE)
        self.control.remove(entry, actor=BOB)
        history = self.control.history(ALICE["id"])[0]
        self.assertEqual(history["performance"], PERFORMANCE)
        self.assertEqual(history["requestedBy"]["id"], ALICE["id"])
        self.assertEqual(history["operatedBy"]["id"], BOB["id"])
        self.assertEqual(history["status"], "removed")

    def test_queued_play_cannot_overwrite_original_performance_or_owner(self):
        entry = self.queued()
        self.observe()
        attempted = {"singers": ["冒名者"], "dedication": "被替换的祝福"}
        self.control.play(SONG["id"], "play-entry", entry, actor=BOB, performance=attempted)
        command = self.control.snapshot()["command"]
        self.assertEqual(command["performance"], PERFORMANCE)
        self.assertEqual(command["requestedBy"]["id"], ALICE["id"])
        self.assertEqual(command["operatedBy"]["id"], BOB["id"])
        delivered = self.send()
        self.receipt(delivered)
        self.confirm()
        event = self.control.drain_dedications()[0]
        self.assertEqual(event["performance"], PERFORMANCE)
        self.assertEqual(event["requestedBy"]["id"], ALICE["id"])
        self.control.play(SONG["id"], "play-entry", entry, actor=BOB, performance=attempted)
        self.assertEqual(self.control.drain_dedications(), [])
        self.error("idempotency_conflict", self.control.play, SONG["id"], "play-entry", entry,
                   actor=BOB, performance=PERFORMANCE)

    def test_manual_next_keeps_queued_performance_and_emits_only_after_confirmation(self):
        entry = self.queued()
        self.observe()
        self.control.next("next", actor=BOB)
        self.assertEqual(self.control.command["performance"], PERFORMANCE)
        self.assertEqual(self.control.drain_dedications(), [])
        command = self.send()
        self.assertEqual(set(command), {"id", "action", "song", "bridgeId", "serverSessionId", "issuedAtMs", "expiresAtMs"})
        self.assertEqual(self.control.drain_dedications(), [])
        self.assertEqual(self.receipt(command), command["id"])
        self.assertEqual(self.control.drain_dedications(), [])
        self.confirm(state="PAUSED")
        self.assertEqual(self.control.drain_dedications(), [])
        self.confirm()
        events = self.control.drain_dedications()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["commandId"], command["id"])
        self.assertEqual(events[0]["performance"], PERFORMANCE)
        self.assertEqual(events[0]["song"]["id"], SONG["id"])
        self.assertEqual(set(events[0]), {"commandId", "song", "requestedBy", "performance"})
        self.assertEqual(self.control.queue, [])
        self.assertEqual(self.control.history(ALICE["id"])[0]["performance"], PERFORMANCE)
        self.assertEqual(self.control.history(ALICE["id"])[0]["id"], entry)
        self.confirm()
        self.assertEqual(self.control.drain_dedications(), [])

    def test_direct_play_stores_performance_in_command_and_personal_history(self):
        self.observe()
        self.control.play(SONG["id"], "direct", actor=BOB, performance=PERFORMANCE)
        command = self.send()
        self.receipt(command)
        self.confirm()
        self.assertEqual(self.store.saved["songControlCommand"]["performance"], PERFORMANCE)
        self.assertEqual(self.control.history(BOB["id"])[0]["performance"], PERFORMANCE)
        event = self.control.drain_dedications()[0]
        self.assertEqual(event["requestedBy"]["id"], BOB["id"])
        self.control.play(SONG["id"], "direct", actor=BOB, performance=PERFORMANCE)
        self.assertEqual(self.control.drain_dedications(), [])

    def test_singers_without_dedication_never_create_a_blessing_event(self):
        self.observe()
        self.control.play(SONG["id"], "singers-only", performance={"singers": ["小明", "小红"]})
        command = self.send()
        self.receipt(command)
        self.confirm()
        self.assertEqual(self.control.command["status"], "succeeded")
        self.assertEqual(self.control.drain_dedications(), [])

    def test_same_song_manual_request_needs_new_beginning_before_dedication(self):
        self.observe(SONG)
        self.control.play(SONG["id"], "repeat", actor=ALICE, performance=PERFORMANCE)
        command = self.send()
        self.receipt(command, rawUpdatedMs=1000, estimatedPositionMs=10500)
        self.confirm(rawUpdatedMs=1000, estimatedPositionMs=11000)
        self.assertEqual(self.control.command["status"], "sent")
        self.assertEqual(self.control.drain_dedications(), [])
        self.confirm(rawUpdatedMs=2000, estimatedPositionMs=100)
        self.assertEqual(len(self.control.drain_dedications()), 1)
        self.confirm(rawUpdatedMs=2000, estimatedPositionMs=600)
        self.assertEqual(self.control.drain_dedications(), [])

    def test_failed_dispatch_timeout_and_restart_do_not_emit(self):
        self.queued()
        self.observe()
        self.control.next("first", actor=ALICE)
        command = self.send()
        self.observe(receipt={"id": command["id"], "status": "failed", "message": "test"})
        self.assertEqual(self.control.command["status"], "failed")
        self.assertEqual(self.control.drain_dedications(), [])
        self.control.next("second", actor=ALICE)
        command = self.send()
        self.clock.advance(20000)
        self.control.tick()
        self.assertEqual(self.control.command["status"], "failed")
        self.assertEqual(self.control.drain_dedications(), [])
        self.observe()
        self.control.next("third", actor=ALICE)
        self.send()
        self.restart()
        self.assertEqual(self.control.command["status"], "failed")
        self.assertEqual(self.control.command["performance"], PERFORMANCE)
        self.assertEqual(self.control.drain_dedications(), [])

    def test_failed_add_or_start_does_not_publish_or_consume_performance_request(self):
        before = copy.deepcopy(self.store.values)
        self.store.fail = True
        self.error("storage_error", self.control.add, SONG["id"], "retry", actor=ALICE, performance=PERFORMANCE)
        self.assertEqual(self.store.values, before)
        self.assertEqual(self.control.queue, [])
        self.assertEqual(self.control.requests, {})
        self.store.fail = False
        self.queued(request="retry")
        self.observe()
        before = copy.deepcopy(self.store.values)
        self.store.fail = True
        self.error("storage_error", self.control.next, "next", actor=BOB)
        self.assertEqual(self.store.values, before)
        self.assertIsNone(self.control.command)
        self.assertEqual(self.control.drain_dedications(), [])
        self.store.fail = False
        self.control.next("next", actor=BOB)
        self.assertEqual(self.control.command["performance"], PERFORMANCE)

    def test_confirmation_save_failure_rolls_back_queue_and_emits_only_after_retry(self):
        self.queued()
        self.observe()
        self.control.next("next", actor=BOB)
        command = self.send()
        self.receipt(command)
        before = copy.deepcopy(self.store.values)
        self.store.fail = True
        self.error("storage_error", self.confirm)
        self.assertEqual(self.store.values, before)
        self.assertEqual(self.control.command["status"], "sent")
        self.assertEqual(len(self.control.queue), 1)
        self.assertEqual(self.control.drain_dedications(), [])
        self.store.fail = False
        self.confirm()
        events = self.control.drain_dedications()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["performance"], PERFORMANCE)
        self.assertEqual(self.control.queue, [])

    def test_restart_does_not_replay_unclaimed_or_already_claimed_success(self):
        self.observe()
        self.control.play(SONG["id"], "direct", actor=ALICE, performance=PERFORMANCE)
        command = self.send()
        self.receipt(command)
        self.confirm()
        self.assertEqual(len(self.control._dedications), 1)
        self.restart()
        self.assertEqual(self.control.command["status"], "succeeded")
        self.assertEqual(self.control.command["performance"], PERFORMANCE)
        self.assertEqual(self.control.drain_dedications(), [])
        self.confirm()
        self.assertEqual(self.control.drain_dedications(), [])

    def test_auto_next_and_same_song_confirmation_preserve_original_performance(self):
        self.queued()
        self.control.set_auto_next(True)
        # The phone itself loops this song at its natural boundary. The queued
        # order must still confirm a fresh command before showing its dedication.
        for position in range(18000, 30000, 1000):
            self.observe(SONG, advance=1000, durationMs=30000, estimatedPositionMs=position)
        self.observe(SONG, advance=500, durationMs=30000, estimatedPositionMs=29500)
        self.observe(SONG, advance=500, durationMs=30000, estimatedPositionMs=0, rawUpdatedMs=2000)
        self.assertEqual(self.control.command["trigger"], "auto")
        self.assertEqual(self.control.command["performance"], PERFORMANCE)
        self.assertIsNone(self.control.command["operatedBy"])
        self.assertEqual(self.control.command["requestedBy"]["id"], ALICE["id"])
        command = self.send()
        self.receipt(command, rawUpdatedMs=2000, estimatedPositionMs=500)
        self.confirm(rawUpdatedMs=2000, estimatedPositionMs=1000)
        self.assertEqual(self.control.drain_dedications(), [])
        self.confirm(rawUpdatedMs=3000, estimatedPositionMs=100)
        event = self.control.drain_dedications()[0]
        self.assertEqual(event["performance"], PERFORMANCE)
        self.assertEqual(event["requestedBy"]["id"], ALICE["id"])
        self.assertEqual(self.control.queue, [])

    def test_buffer_is_bounded_and_drain_values_cannot_modify_saved_metadata(self):
        for index in range(self.control.MAX_DEDICATIONS + 3):
            self.observe()
            self.control.play(SONG["id"], "direct-%d" % index, actor=ALICE, performance=PERFORMANCE)
            command = self.send()
            self.receipt(command)
            self.confirm()
        events = self.control.drain_dedications()
        self.assertEqual(len(events), self.control.MAX_DEDICATIONS)
        self.assertEqual(events[-1]["commandId"], self.control.command["id"])
        events[-1]["performance"]["dedication"] = "changed"
        events[-1]["requestedBy"]["name"] = "changed"
        self.assertEqual(self.control.command["performance"], PERFORMANCE)
        self.assertEqual(self.control.command["requestedBy"]["name"], ALICE["name"])
        self.assertEqual(self.control.drain_dedications(), [])


if __name__ == "__main__":
    unittest.main()
