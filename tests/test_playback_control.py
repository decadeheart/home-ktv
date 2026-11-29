"""Explicit desired-state controls with durable replay and phone confirmation gates."""
import copy
import unittest

from ktv_sync.song_control import ControlError, SongControl
from tests.test_song_control import ALICE, BOB, Clock, MemoryStore, OTHER, SONG


CAPABILITIES = ["play-song-v1", "playback-control-v1"]


class PlaybackControlTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.store = MemoryStore()
        self.control = SongControl(self.store, "server-1", self.clock)
        self.control.register_songs([SONG, OTHER])

    def observe(self, state="PLAYING", receipt=None, capabilities=None, bridge="bridge-1", **changes):
        sample = {"serverTimeMs": self.clock(), "title": OTHER["title"], "artist": OTHER["artist"],
                  "trackKey": OTHER["id"], "sessionId": "com.netease.cloudmusic/MediaSession/15",
                  "state": state, "active": True, "speed": 1, "syncStatus": "estimated",
                  "estimatedPositionMs": 10000, "rawPositionMs": 10000, "rawUpdatedMs": 1000}
        sample.update(changes)
        return self.control.observe(sample, bridge, CAPABILITIES if capabilities is None else capabilities, receipt)

    def error(self, code, method, *args, **kwargs):
        with self.assertRaises(ControlError) as raised:
            method(*args, **kwargs)
        self.assertEqual(raised.exception.code, code)

    def start(self, action="pause", request="request-pause", actor=ALICE):
        self.observe("PLAYING" if action == "pause" else "PAUSED")
        self.control.playback(action, request, actor)
        return self.control.delivery("bridge-1")

    def advance(self, state, receipt=None, **changes):
        self.clock.advance()
        return self.observe(state, receipt, **changes)

    def test_old_bridge_missing_session_and_unknown_player_are_unavailable(self):
        for changes in ({"capabilities": ["play-song-v1"]}, {"capabilities": "playback-control-v1"},
                        {"sessionId": None}, {"sessionId": ""}, {"sessionId": "x" * 513}, {"sessionId": "com.other.player/MediaSession/15"},
                        {"sessionId": "com.netease.cloudmusic/unsafe tag/15"}, {"title": "bad\nmetadata"},
                        {"title": ""}, {"active": False}, {"active": None}, {"state": "BUFFERING"}):
            self.observe(**changes)
            self.assertFalse(self.control.snapshot()["playbackControl"]["available"])
            self.error("control_unavailable", self.control.playback, "pause", "invalid")
            self.assertIsNone(self.control.delivery("bridge-1"))
        self.observe()
        self.assertTrue(self.control.snapshot()["playbackControl"]["available"])
        self.clock.advance(3001)
        self.assertFalse(self.control.snapshot()["playbackControl"]["available"])
        self.assertIsNone(self.control.snapshot()["playbackControl"]["state"])

    def test_transport_capability_is_independent_of_song_opening_capability(self):
        self.observe(capabilities=["playback-control-v1"])
        self.assertFalse(self.control.snapshot()["available"])
        self.control.playback("pause", "pause-only")
        self.assertEqual(self.control.delivery("bridge-1")["action"], "pause")

    def test_explicit_wire_command_is_bound_and_cannot_mutate_queue_or_history(self):
        self.control.add(SONG["id"], "queued", ALICE)
        before_queue, before_history = copy.deepcopy(self.control.queue), self.control.history(ALICE["id"])
        command = self.start()
        self.assertEqual(command["action"], "pause")
        self.assertNotIn("song", command)
        self.assertEqual(set(command["track"]), {"trackKey", "title", "artist", "sessionId"})
        self.assertEqual(command["serverSessionId"], "server-1")
        self.assertEqual(command["bridgeId"], "bridge-1")
        self.assertEqual(command["expiresAtMs"] - command["issuedAtMs"], 20000)
        self.assertEqual(self.control.delivery("bridge-1"), command)
        self.assertIsNone(self.control.delivery("wrong-bridge"))
        self.advance("PAUSED", {"id": command["id"], "status": "dispatched"})
        self.advance("PAUSED")
        self.assertEqual(self.control.command["status"], "succeeded")
        self.assertEqual(self.control.queue, before_queue)
        self.assertEqual(self.control.history(ALICE["id"]), before_history)
        self.assertEqual(self.control.drain_dedications(), [])
        self.assertEqual(self.control.snapshot()["command"]["action"], "pause")

    def test_resume_waits_for_fresh_later_phone_playing_sample(self):
        command = self.start("resume", "resume-request")
        self.advance("PLAYING")  # State alone, no receipt.
        self.assertEqual(self.control.command["status"], "sent")
        self.advance("PLAYING", {"id": command["id"], "status": "dispatched"})
        self.assertEqual(self.control.command["status"], "sent")
        self.observe("PLAYING")  # Same capture timestamp as receipt.
        self.assertEqual(self.control.command["status"], "sent")
        self.advance("PAUSED")
        self.assertEqual(self.control.command["status"], "sent")
        self.advance("PLAYING")
        self.assertEqual(self.control.command["status"], "succeeded")
        self.assertIsNone(self.control.delivery("bridge-1"))

    def test_changed_song_or_media_session_cancels_instead_of_controlling_new_target(self):
        for changes in ({"trackKey": "different"}, {"title": "different"}, {"artist": "different"},
                        {"sessionId": "different-session"}, {"active": False}):
            with self.subTest(changes=changes):
                self.setUp()
                command = self.start()
                self.advance("PAUSED", {"id": command["id"], "status": "dispatched"}, **changes)
                self.assertEqual(self.control.command["status"], "failed")
                self.assertIsNone(self.control.delivery("bridge-1"))

    def test_changed_bridge_offline_gap_and_capability_loss_cancel(self):
        for changes in ({"bridge": "bridge-2"}, {"capabilities": ["play-song-v1"]},
                        {"serverTimeMs": self.clock() - 4000}):
            with self.subTest(changes=changes):
                self.setUp()
                self.start()
                self.advance("PLAYING", **changes)
                self.assertEqual(self.control.command["status"], "failed")
        self.setUp()
        self.start()
        self.clock.advance(3001)
        self.observe()
        self.assertEqual(self.control.command["status"], "failed")

    def test_timeout_failed_receipt_and_foreign_receipt_never_confirm(self):
        command = self.start()
        self.advance("PAUSED", {"id": "wrong-command", "status": "dispatched"})
        self.advance("PAUSED")
        self.assertEqual(self.control.command["status"], "sent")
        self.advance("PAUSED", {"id": command["id"], "status": "failed", "message": "无法发送"})
        self.assertEqual(self.control.command["status"], "failed")
        self.setUp()
        self.start()
        for _ in range(40):
            self.advance("PLAYING")
        self.assertEqual(self.control.command["status"], "failed")
        self.assertIn("20 秒", self.control.command["message"])

    def test_shared_slot_serializes_play_and_transport(self):
        self.start()
        self.error("command_in_progress", self.control.playback, "resume", "other")
        self.error("command_in_progress", self.control.play, SONG["id"], "play-other")
        self.setUp()
        self.observe()
        self.control.play(SONG["id"], "play-first")
        self.error("command_in_progress", self.control.playback, "pause", "pause-other")

    def test_request_retries_are_durable_and_scoped_before_desired_state_validation(self):
        command = self.start()
        self.advance("PAUSED", {"id": command["id"], "status": "dispatched"})
        self.advance("PAUSED")
        self.assertEqual(self.control.playback("pause", "request-pause", ALICE)["command"]["id"], command["id"])
        self.error("idempotency_conflict", self.control.playback, "resume", "request-pause", ALICE)
        self.error("playback_state_changed", self.control.playback, "pause", "request-pause", BOB)
        self.control = SongControl(MemoryStore(self.store.saved), "server-2", self.clock)
        self.assertEqual(self.control.playback("pause", "request-pause", ALICE)["command"]["id"], command["id"])
        self.assertIsNone(self.control.delivery("bridge-1"))

    def test_restart_cancels_pending_transport_and_does_not_replay(self):
        command = self.start()
        self.control = SongControl(MemoryStore(self.store.saved), "server-2", self.clock)
        self.observe()
        self.assertEqual(self.control.command["status"], "failed")
        self.assertEqual(self.control.playback("pause", "request-pause", ALICE)["command"]["id"], command["id"])
        self.assertIsNone(self.control.delivery("bridge-1"))

    def test_bad_actions_requests_and_failed_storage_cannot_dispatch(self):
        self.observe()
        self.error("invalid_playback_action", self.control.playback, "toggle", "toggle")
        self.error("invalid_request_id", self.control.playback, "pause", "")
        self.error("playback_state_changed", self.control.playback, "resume", "wrong-state")
        self.store.fail = True
        self.error("storage_error", self.control.playback, "pause", "storage-fail")
        self.assertIsNone(self.control.command)
        self.assertEqual(self.control.requests, {})

    def test_pause_resets_auto_next_and_preserves_confirmed_song_duration(self):
        self.observe()
        self.control.play(OTHER["id"], "original")
        sent = self.control.delivery("bridge-1")
        # Catalog metadata can provide the only reliable track duration.
        self.control.command["song"]["durationMs"] = 100000
        self.advance("PLAYING", {"id": sent["id"], "status": "dispatched"}, rawUpdatedMs=2000,
                     rawPositionMs=0, estimatedPositionMs=100)
        self.advance("PLAYING", rawUpdatedMs=2000, rawPositionMs=0, estimatedPositionMs=600)
        self.assertEqual(self.control.command["status"], "succeeded")
        self.control.set_auto_next(True)
        self.control._auto_trajectory = {"simulated": True}
        self.control.playback("pause", "pause-duration")
        self.assertIsNone(self.control._auto_trajectory)
        self.assertTrue(self.control.auto_next_enabled)
        self.assertEqual(self.control.playback_duration(self.control.sample), 100000)
        self.control = SongControl(MemoryStore(self.store.saved), "server-2", self.clock)
        self.observe()
        self.assertEqual(self.control.playback_duration(self.control.sample), 100000)
        self.assertIsNone(self.control.playback_duration(dict(self.control.sample, title="another")))
