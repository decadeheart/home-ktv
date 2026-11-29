"""Automatic queue advance is driven by observed endings, never a timer."""
import copy
import unittest

from ktv_sync.song_control import ControlError, SongControl
from tests.test_song_control import ALICE, Clock, MemoryStore


OLD = {"provider": "netease", "id": "100", "title": "正在唱的歌", "artist": "测试歌手", "durationMs": 30000}
NATIVE = {"provider": "netease", "id": "200", "title": "手机原列表下一曲", "artist": "测试歌手", "durationMs": 40000}
QUEUED = {"provider": "netease", "id": "300", "title": "网页待唱曲", "artist": "测试歌手", "durationMs": 50000}
_DEFAULT = object()


class AutoNextTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.store = MemoryStore()
        self.control = SongControl(self.store, "server-1", self.clock, auto_next_default=True)
        self.control.register_songs([OLD, NATIVE, QUEUED])

    def sample(self, position, song=OLD, **changes):
        sample = {"serverTimeMs": self.clock(), "trackKey": song["id"], "title": song["title"],
                  "artist": song["artist"], "album": None, "durationMs": None,
                  "state": "PLAYING", "active": True, "speed": 1, "rawPositionMs": 0,
                  "rawUpdatedMs": 1000 if song == OLD else 2000,
                  "estimatedPositionMs": position, "syncStatus": "estimated", "sampleRttMs": 20}
        sample.update(changes)
        return sample

    def observe(self, position, song=OLD, step=500, hint=_DEFAULT, bridge="bridge-1", receipt=None, **changes):
        self.clock.advance(step)
        sample = self.sample(position, song, **changes)
        self.control.observe(sample, bridge, ["play-song-v1"], receipt,
                             duration_hint=song if hint is _DEFAULT else hint)
        return sample

    def queue(self, song=QUEUED, request="queue-1"):
        self.control.add(song["id"], request, actor=ALICE)
        return self.control.queue[-1]["entryId"]

    def tail(self, hint=_DEFAULT, **changes):
        for position in range(15000, 30000, 500):
            self.observe(position, hint=hint, **changes)

    def boundary(self, song=NATIVE, buffering=False, **changes):
        if buffering:
            self.observe(0, song, state="BUFFERING", **changes)
            self.observe(500, song, **changes)
        else:
            self.observe(0, song, **changes)
        return self.control.delivery("bridge-1")

    def confirm(self, command, song=QUEUED, updated=3000):
        self.observe(100, song, rawUpdatedMs=updated, receipt={"id": command["id"], "status": "dispatched"})
        self.assertEqual(len(self.control.queue), 1)
        self.observe(600, song, rawUpdatedMs=updated)

    def restart(self):
        self.store = MemoryStore(self.store.saved)
        self.control = SongControl(self.store, "server-2", self.clock, auto_next_default=True)
        self.control.register_songs([OLD, NATIVE, QUEUED])

    def test_defaults_strict_persistence_and_setting_save_rollback(self):
        self.assertFalse(SongControl(MemoryStore(), "local", self.clock).snapshot()["autoNext"]["enabled"])
        self.assertTrue(self.control.snapshot()["autoNext"]["enabled"])
        self.control.set_auto_next(False, actor=ALICE)
        self.restart()
        self.assertFalse(self.control.auto_next_enabled)
        for invalid in (None, 0, 1, "true", [], {}):
            with self.assertRaises(ControlError):
                self.control.set_auto_next(invalid)
        invalid = SongControl(MemoryStore({"autoNextEnabled": "false"}), "bad", self.clock, auto_next_default=True)
        self.assertFalse(invalid.auto_next_enabled)
        previous = copy.deepcopy(self.store.values)
        self.store.fail = True
        with self.assertRaises(ControlError):
            self.control.set_auto_next(True)
        self.assertEqual(self.store.values, previous)
        self.assertFalse(self.control.auto_next_enabled)

    def test_natural_boundary_uses_original_command_confirmation_and_system_attribution(self):
        entry = self.queue()
        self.tail()
        command = self.boundary()
        self.assertIsNotNone(command)
        public = self.control.snapshot()["command"]
        self.assertEqual(public["trigger"], "auto")
        self.assertEqual(public["requestedBy"]["id"], ALICE["id"])
        self.assertIsNone(public["operatedBy"])
        self.assertEqual(self.store.saved["songControlCommand"]["trigger"], "auto")
        self.assertEqual(self.control.queue[0]["entryId"], entry)
        self.confirm(command)
        self.assertEqual(self.control.queue, [])
        self.assertEqual(self.control.history(ALICE["id"])[0]["status"], "succeeded")
        self.assertIsNone(self.control.history(ALICE["id"])[0]["operatedBy"])

    def test_buffering_transition_preserves_near_end_evidence(self):
        self.queue()
        self.tail()
        command = self.boundary(buffering=True)
        self.assertIsNotNone(command)
        self.assertEqual(self.control.snapshot()["autoNext"]["status"], "pending")

    def test_two_seconds_of_native_buffering_do_not_extend_previous_song(self):
        for next_song in (NATIVE, OLD):
            with self.subTest(next_song=next_song["title"]):
                self.setUp()
                self.queue()
                self.tail()
                # The final old-song sample is at 29.5s. Buffering starts at
                # 30s and lasts two seconds, still inside the 3s freshness cap.
                self.observe(0, next_song, state="BUFFERING", rawUpdatedMs=2000)
                self.observe(0, next_song, step=1500, state="BUFFERING", rawUpdatedMs=2000)
                self.assertIsNone(self.control.delivery("bridge-1"))
                self.observe(0, next_song, step=500, rawUpdatedMs=2000)
                command = self.control.delivery("bridge-1")
                self.assertIsNotNone(command)
                self.assertEqual(command["song"]["id"], QUEUED["id"])
                self.assertEqual(self.control.snapshot()["command"]["trigger"], "auto")
                self.assertEqual(len(self.control.queue), 1)
                self.confirm(command)
                self.assertEqual(self.control.queue, [])

    def test_early_buffering_cannot_supply_missing_playback_to_reach_song_end(self):
        for last_position in (15000, 27000):
            with self.subTest(last_position=last_position):
                self.setUp()
                self.queue()
                for position in range(0, last_position + 1, 500):
                    self.observe(position)
                self.observe(0, NATIVE, state="BUFFERING")
                self.observe(0, NATIVE, step=1500, state="BUFFERING")
                self.observe(0, NATIVE)
                self.assertIsNone(self.control.delivery("bridge-1"))
                self.assertIsNone(self.control.command)
                self.assertEqual(len(self.control.queue), 1)

    def test_natural_end_buffering_still_expires_after_three_seconds(self):
        self.queue()
        self.tail()
        self.observe(0, NATIVE, state="BUFFERING")
        self.observe(0, NATIVE, step=2000, state="BUFFERING")
        self.observe(0, NATIVE, step=501)
        self.assertIsNone(self.control.delivery("bridge-1"))
        self.assertIsNone(self.control.command)
        self.assertEqual(len(self.control.queue), 1)

    def test_natural_same_song_repeat_is_a_new_cycle_not_track_key_change(self):
        self.queue()
        self.tail()
        command = self.boundary(OLD, rawUpdatedMs=2000)
        self.assertIsNotNone(command)
        self.assertEqual(command["song"]["id"], QUEUED["id"])

    def test_changed_metadata_without_new_playback_anchor_is_not_an_end(self):
        self.queue()
        self.tail()
        self.assertIsNone(self.boundary(rawUpdatedMs=1000))

    def test_matching_catalog_alias_can_supply_duration(self):
        self.queue()
        self.tail(hint=dict(OLD, title="English Song", aliases=[OLD["title"]]))
        self.assertIsNotNone(self.boundary())

    def test_native_next_already_is_queue_head_requires_new_anchor_and_consumes_once(self):
        first = self.queue(NATIVE)
        second = self.queue(NATIVE, "queue-2")
        self.tail()
        command = self.boundary(NATIVE)
        self.observe(500, NATIVE, receipt={"id": command["id"], "status": "dispatched"})
        self.observe(1000, NATIVE)
        self.assertEqual(self.control.command["status"], "sent")
        self.assertEqual(len(self.control.queue), 2)  # Existing native play is not a dispatch confirmation.
        self.observe(100, NATIVE, rawUpdatedMs=3000)
        self.assertEqual([row["entryId"] for row in self.control.queue], [second])
        self.assertNotEqual(first, second)
        for position in (600, 1100, 1600):
            self.observe(position, NATIVE, rawUpdatedMs=3000)
        self.assertEqual(len(self.control.queue), 1)
        self.assertIsNone(self.control.delivery("bridge-1"))

    def test_current_song_also_queued_does_not_disappear_before_replay_confirmation(self):
        self.queue(OLD)
        self.tail()
        command = self.boundary()
        self.assertEqual(command["song"]["id"], OLD["id"])
        self.assertEqual(len(self.control.queue), 1)
        self.confirm(command, OLD)
        self.assertEqual(self.control.queue, [])

    def test_empty_queue_keeps_trajectory_so_late_added_song_can_advance(self):
        self.tail()
        self.assertEqual(self.control.snapshot()["autoNext"]["status"], "waiting")
        self.queue()
        self.assertIsNotNone(self.boundary())

    def test_reaching_duration_while_still_playing_never_dispatches(self):
        self.queue()
        self.tail()
        for position in (30000, 30500, 31000, 31500, 32000):
            self.observe(position)
            self.assertIsNone(self.control.delivery("bridge-1"))
        for _ in range(10):
            self.control.snapshot()
        self.assertIsNone(self.control.command)

    def test_catalog_duration_can_underreport_natural_end_by_up_to_three_seconds(self):
        for overrun in (1500, 2500, 3000):
            with self.subTest(overrun=overrun):
                self.setUp()
                self.queue()
                for position in range(15000, OLD["durationMs"] + overrun, 500):
                    self.observe(position)
                    self.assertIsNone(self.control.delivery("bridge-1"))
                command = self.boundary()
                self.assertIsNotNone(command)
                self.assertEqual(command["song"]["id"], QUEUED["id"])
                self.assertEqual(len(self.control.queue), 1)

    def test_end_grace_is_bounded_and_never_allows_an_earlier_skip(self):
        for last_position, boundary_step in ((32500, 501), (33500, 500), (28000, 500)):
            with self.subTest(last_position=last_position):
                self.setUp()
                self.queue()
                for position in range(15000, last_position + 1, 500):
                    self.observe(position)
                self.assertIsNone(self.boundary(step=boundary_step))
                self.assertIsNone(self.control.command)
                self.assertEqual(len(self.control.queue), 1)

    def test_end_grace_does_not_relax_progress_checks_after_a_small_seek(self):
        self.queue()
        for position in range(15000, 25500, 500):
            self.observe(position)
        # A 1.5s forward seek exceeds the 1s progress tolerance. Even though
        # it lands near the end, it must start a fresh eight-second watch.
        for position in range(27000, 32000, 500):
            self.observe(position)
        self.assertIsNone(self.boundary())
        self.assertIsNone(self.control.command)
        self.assertEqual(len(self.control.queue), 1)

    def test_pause_stop_errors_and_inactive_at_end_disarm(self):
        for changes in ({"state": "PAUSED"}, {"state": "STOPPED"}, {"state": "ERROR"},
                        {"active": False}, {"syncStatus": "unavailable", "estimatedPositionMs": None}):
            with self.subTest(changes=changes):
                self.setUp()
                self.queue()
                self.tail()
                self.observe(29900, **changes)
                self.assertIsNone(self.boundary())

    def test_early_manual_skip_seek_and_short_progress_do_not_trigger(self):
        self.queue()
        for position in range(1000, 15000, 500):
            self.observe(position)
        self.assertIsNone(self.boundary())
        for position in range(20000, 30000, 500):
            self.observe(position)
        self.observe(1000)  # Seek back is far too early to be a natural repeat.
        self.observe(29500)  # Seek almost to the end: not eight seconds of playback.
        self.assertIsNone(self.boundary())

    def test_tail_seek_rearms_after_eight_seconds_of_real_progress(self):
        self.queue()
        self.observe(1000)
        self.tail()  # Jump to 15s, then play the entire final 15s naturally.
        self.assertIsNotNone(self.boundary())

    def test_stationary_playing_samples_do_not_accumulate_natural_progress(self):
        self.queue()
        for _ in range(24):
            self.observe(29500)
        self.assertIsNone(self.boundary())

    def test_missing_invalid_or_unrelated_duration_never_arms(self):
        hints = [None, dict(OLD, durationMs=None), dict(OLD, durationMs=True), dict(OLD, durationMs=float("inf")),
                 dict(OLD, durationMs=10 ** 1000), dict(OLD, artist="其他歌手"), dict(OLD, title=OLD["title"] + " (Live)"),
                 dict(OLD, provider="lrclib"), dict(OLD, id="not-a-song-id")]
        for hint in hints:
            with self.subTest(hint=str(hint)[:80]):
                self.setUp()
                self.queue()
                self.tail(hint=hint)
                self.assertIsNone(self.boundary())
                self.assertEqual(len(self.control.queue), 1)

    def test_phone_duration_takes_priority_over_catalog_and_hint_change_resets(self):
        self.queue()
        self.tail(hint=dict(OLD, durationMs=100000), durationMs=30000)
        self.assertIsNotNone(self.boundary())
        self.setUp()
        self.queue()
        self.tail()
        self.observe(29900, step=400, hint=dict(OLD, id="101"))
        self.assertIsNone(self.boundary(step=100))

    def test_successful_command_duration_can_arm_without_phone_or_hint_duration(self):
        self.queue()
        self.observe(500, NATIVE)
        self.control.play(OLD["id"], "manual-first", actor=ALICE)
        command = self.control.delivery("bridge-1")
        self.observe(100, OLD, hint=None, rawUpdatedMs=3000,
                     receipt={"id": command["id"], "status": "dispatched"})
        self.observe(600, OLD, hint=None, rawUpdatedMs=3000)
        self.assertEqual(self.control.command["status"], "succeeded")
        self.assertEqual(self.control.command["trigger"], "manual")
        self.tail(hint=None, rawUpdatedMs=3000)
        self.assertIsNotNone(self.boundary(rawUpdatedMs=4000))

    def test_gaps_expired_future_duplicate_out_of_order_bridge_and_restart_do_not_trigger(self):
        for interruption in ("gap", "expired", "future", "duplicate", "backward", "bridge", "restart", "phone-reboot"):
            with self.subTest(interruption=interruption):
                self.setUp()
                self.queue()
                self.tail()
                if interruption == "gap":
                    result = self.boundary(step=3001)
                elif interruption == "expired":
                    result = self.boundary(serverTimeMs=self.clock() - 4000)
                elif interruption == "future":
                    result = self.boundary(serverTimeMs=self.clock() + 1000)
                elif interruption in ("duplicate", "backward"):
                    result = self.boundary(serverTimeMs=self.clock() - (500 if interruption == "backward" else 0))
                elif interruption == "bridge":
                    result = self.boundary(bridge="bridge-2")
                elif interruption == "phone-reboot":
                    result = self.boundary(rawUpdatedMs=5)
                else:
                    self.restart()
                    result = self.boundary()
                self.assertIsNone(result)
                self.assertEqual(len(self.control.queue), 1)

    def test_buffering_too_long_or_same_track_resume_restarts_arming(self):
        self.queue()
        self.tail()
        for _ in range(7):
            self.observe(0, NATIVE, state="BUFFERING")
        self.assertIsNone(self.boundary())
        self.setUp()
        self.queue()
        self.tail()
        self.observe(29500, state="BUFFERING")
        self.observe(29500)
        self.assertIsNone(self.boundary())

    def test_disabled_and_manual_command_in_progress_prevent_auto_dispatch(self):
        self.queue()
        self.tail()
        self.control.set_auto_next(False)
        self.assertIsNone(self.boundary())
        self.control.set_auto_next(True)
        self.tail()
        manual = self.control.play(NATIVE["id"], "manual", actor=ALICE)["command"]["id"]
        delivery = self.boundary()
        self.assertEqual(delivery["id"], manual)
        self.assertEqual(self.control.command["trigger"], "manual")

    def test_manual_control_cannot_race_an_active_automatic_command(self):
        self.queue()
        self.tail()
        command = self.boundary()
        with self.assertRaises(ControlError) as raised:
            self.control.play(OLD["id"], "racing-manual", actor=ALICE)
        self.assertEqual(raised.exception.code, "command_in_progress")
        self.assertEqual(self.control.command["id"], command["id"])
        self.assertNotIn("racing-manual", self.control.requests)

    def test_failed_auto_is_persistently_blocked_without_retry_or_queue_loss(self):
        self.queue()
        self.tail()
        command = self.boundary()
        self.observe(500, NATIVE, receipt={"id": command["id"], "status": "failed", "message": "手机拒绝"})
        self.assertEqual(self.control.snapshot()["autoNext"]["status"], "blocked")
        self.assertTrue(self.store.saved["autoNextBlocked"])
        self.tail()
        self.assertIsNone(self.boundary())
        self.restart()
        self.assertEqual(self.control.snapshot()["autoNext"]["status"], "blocked")
        self.tail()
        self.assertIsNone(self.boundary())
        self.assertEqual(len(self.control.queue), 1)
        self.control.set_auto_next(True)
        self.tail()
        self.assertIsNotNone(self.boundary())

    def test_restart_during_auto_attempt_blocks_and_manual_retry_recovers(self):
        self.queue()
        self.tail()
        command = self.boundary()
        self.restart()
        self.assertEqual(self.control.command["id"], command["id"])
        self.assertEqual(self.control.command["status"], "failed")
        self.assertTrue(self.store.saved["autoNextBlocked"])
        self.observe(2000, NATIVE)
        retry = self.control.next("manual-retry", actor=ALICE)["command"]
        self.assertEqual(retry["trigger"], "manual")
        self.assertFalse(self.store.saved["autoNextBlocked"])

    def test_timeout_and_disconnect_keep_queue_and_block_auto(self):
        for failure in ("timeout", "disconnect"):
            with self.subTest(failure=failure):
                self.setUp()
                self.queue()
                self.tail()
                self.boundary()
                if failure == "timeout":
                    for index in range(40):
                        self.observe(index * 500, NATIVE)
                else:
                    self.clock.advance(3001)
                self.assertEqual(self.control.snapshot()["autoNext"]["status"], "blocked")
                self.assertEqual(len(self.control.queue), 1)
                self.assertIsNone(self.control.delivery("bridge-1"))

    def test_auto_start_storage_failure_rolls_back_and_stops_automatic_retry(self):
        self.queue()
        self.tail()
        previous = copy.deepcopy(self.store.values)
        self.store.fail = True
        self.assertIsNone(self.boundary())
        self.assertEqual(self.store.values, previous)
        self.assertIsNone(self.control.command)
        self.assertEqual(len(self.control.queue), 1)
        self.assertEqual(self.control.snapshot()["autoNext"]["status"], "blocked")
        self.store.fail = False
        self.tail()
        self.assertIsNone(self.boundary())

    def test_recorded_netease_natural_ends_with_null_phone_duration(self):
        # Redacted/subsampled real captures. All old-track gaps remain <3s.
        # First case was sought to the final 15s; second starts in BUFFERING.
        cases = [
            ({"provider": "netease", "id": "29567193", "title": "我们的时光", "artist": "赵雷", "durationMs": 270746},
             [(0, 255323.305), (1986.618, 257311.530), (4001.519, 259322.216),
              (6077.124, 261419.028), (8004.899, 263336.963), (10034.044, 265366.452),
              (12005.224, 267333.263), (14044.639, 269369.904), (15092.923, 270420.027)],
             [(15532.902, "BUFFERING", 0), (16083.200, "PLAYING", 355.491)]),
            ({"provider": "netease", "id": "1974444806", "title": "少女", "artist": "赵雷", "durationMs": 249915},
             [(1963.379, 232746.340), (3990.005, 234778.516), (5955.372, 236740.042),
              (8023.285, 238791.439), (10011.493, 240793.176), (11974.451, 242758.838),
              (13972.021, 244757.698), (15994.617, 246782.611), (17971.796, 248753.957), (19010.144, 249797.144)],
             [(19570.152, "PLAYING", 117.793)]),
        ]
        for song, old_rows, new_rows in cases:
            with self.subTest(song=song["title"]):
                self.setUp()
                self.queue()
                start = self.clock()
                for elapsed, position in old_rows:
                    self.clock.value = start + elapsed
                    self.observe(position, song, step=0, rawUpdatedMs=2317680910)
                    self.assertIsNone(self.control.delivery("bridge-1"))
                for elapsed, state, position in new_rows:
                    self.clock.value = start + elapsed
                    self.observe(position, NATIVE, step=0, state=state, rawUpdatedMs=2317727658)
                self.assertIsNotNone(self.control.delivery("bridge-1"))
                self.assertEqual(len(self.control.queue), 1)

    def test_recorded_raw_tail_with_catalog_duration_and_adb_timing_drift(self):
        # Actual ADB captures with names/IDs replaced and capture/anchor clocks
        # shifted. Phone duration was absent; the catalog reported 250106ms.
        # The first native-song capture projects the end to 251116ms, just
        # 10ms beyond the former 1s cutoff. No BUFFERING sample occurred.
        song = dict(OLD, durationMs=250106)
        old_rows = [
            (0.000, 235773.339), (510.278, 236296.301), (1081.647, 236850.294),
            (1582.742, 237307.454), (2161.212, 237891.826), (2563.134, 238342.635),
            (3038.770, 238803.783), (3576.965, 239354.577), (4047.996, 239805.323),
            (4852.436, 240543.417), (5331.364, 241125.237), (5753.155, 241521.991),
            (6279.148, 242051.513), (6959.723, 242796.546), (7360.811, 243126.657),
            (8031.694, 243707.061), (8560.397, 244292.010), (8925.898, 244691.230),
            (9593.448, 245341.577), (10181.546, 245977.166), (10599.607, 246359.945),
            (11091.321, 246864.077), (11693.636, 247459.129), (12095.849, 247866.667),
            (12910.134, 248801.974), (13343.861, 249089.747), (13810.744, 249577.476),
            (14332.858, 250088.342), (15127.827, 250948.092),
        ]
        self.queue()
        start = self.clock()
        for elapsed, position in old_rows:
            self.clock.value = start + elapsed
            self.observe(position, song, step=0, rawUpdatedMs=1000)
            self.assertIsNone(self.control.delivery("bridge-1"))
        self.clock.value = start + 15827.183
        self.observe(531.372, NATIVE, step=0, rawUpdatedMs=252054)
        command = self.control.delivery("bridge-1")
        self.assertIsNotNone(command)
        self.assertEqual(command["song"]["id"], QUEUED["id"])
        self.assertEqual(self.control.snapshot()["command"]["trigger"], "auto")
        self.assertEqual(len(self.control.queue), 1)
        self.confirm(command, updated=253054)
        self.assertEqual(self.control.queue, [])


if __name__ == "__main__":
    unittest.main()
