import asyncio
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from ktv_sync.phone_control import PhoneCommandExecutor, PhoneControlError


class PhoneControlTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.time = 10000
        self.mapping = SimpleNamespace(offset_ms=1000, rtt_ms=50, synced_local_ms=9000, server_session_id="epoch-one")
        self.sample = {"serverTimeMs": self.time, "serial": "192.168.1.20:5555", "deviceIdentity": "physical-phone"}
        self.reader = SimpleNamespace(_lock=asyncio.Lock(), _selected=self.sample["serial"],
                                      _pinned_identity="physical-phone", _identity=AsyncMock(return_value="physical-phone"),
                                      _run=AsyncMock(return_value="Starting: Intent\nStatus: ok\nComplete\n"))
        self.executor = PhoneCommandExecutor(self.reader, Path(self.temp.name), clock=lambda: self.time)

    async def asyncTearDown(self):
        await self.executor.close()
        self.temp.cleanup()

    def command(self, identifier="command-0001", **changes):
        result = {"id": identifier, "action": "play", "song": {"id": "3455170083", "title": "歌"},
                  "bridgeId": "bridge-0001", "serverSessionId": "epoch-one",
                  "issuedAtMs": self.time + 1000, "expiresAtMs": self.time + 11000}
        result.update(changes)
        return result

    def submit(self, command=None, sample=None):
        return self.executor.submit(command or self.command(), bridge_id="bridge-0001", mapping=self.mapping,
                                    sample=self.sample if sample is None else sample)

    async def finish(self):
        if self.executor.task:
            await self.executor.task

    async def test_whitelisted_command_only_after_durable_attempt_and_fresh_identity(self):
        async def launch(*args):
            record = json.loads(self.executor._path("command-0001").read_text())
            self.assertEqual(record["status"], "attempted")
            self.assertFalse(self.reader._lock.locked())
            self.reader._identity.assert_awaited_once_with(self.sample["serial"])
            return "Warning: Activity not started, intent delivered to running activity\nStatus: ok\n"
        self.reader._run.side_effect = launch
        self.assertTrue(self.submit())
        await self.finish()
        self.reader._run.assert_awaited_once_with(
            "-s", self.sample["serial"], "shell", "am", "start", "-W", "-a", "android.intent.action.VIEW",
            "-d", "orpheus://song/3455170083", "-p", "com.netease.cloudmusic", "2>&1")
        self.assertEqual(self.executor.receipt["status"], "dispatched")

    async def test_error_output_even_with_ok_status_is_not_success(self):
        self.reader._run.return_value = "Error: Activity not found\nStatus: ok\n"
        self.submit()
        await self.finish()
        self.assertEqual(self.executor.receipt["status"], "failed")

    async def test_missing_hardware_identity_fails_without_disrupting_reader(self):
        self.submit(sample=dict(self.sample, deviceIdentity=None))
        self.assertEqual(self.executor.receipt["status"], "failed")
        self.assertIn("身份未确认", self.executor.receipt["message"])
        self.reader._run.assert_not_awaited()

    async def test_changed_hardware_is_rejected_at_execution(self):
        self.reader._identity.return_value = "different-phone"
        self.submit()
        await self.finish()
        self.assertEqual(self.executor.receipt["status"], "failed")
        self.reader._run.assert_not_awaited()

    async def test_reselected_device_cannot_receive_original_command(self):
        self.submit()
        self.reader._selected = "another-serial"
        await self.finish()
        self.assertEqual(self.executor.receipt["status"], "failed")
        self.reader._run.assert_not_awaited()

    async def test_duplicate_and_ack_then_same_id_never_relaunch(self):
        self.submit()
        await self.finish()
        self.assertFalse(self.submit())
        self.assertTrue(self.executor.acknowledge("command-0001"))
        self.assertIsNone(self.executor.receipt)
        self.assertFalse(self.submit())
        self.reader._run.assert_awaited_once()

    async def test_receipt_and_dedup_survive_process_restart(self):
        self.submit()
        await self.finish()
        restored = PhoneCommandExecutor(self.reader, self.temp.name, clock=lambda: self.time)
        self.assertEqual(restored.receipt, self.executor.receipt)
        self.assertFalse(restored.submit(self.command(), bridge_id="bridge-0001", mapping=self.mapping, sample=self.sample))
        self.reader._run.assert_awaited_once()
        await restored.close()

    async def test_crashed_attempt_becomes_failed_and_is_not_replayed(self):
        self.executor._reserve(self.command(), self.mapping)
        restored = PhoneCommandExecutor(self.reader, self.temp.name, clock=lambda: self.time)
        self.assertEqual(restored.receipt["status"], "failed")
        self.assertIn("未确认", restored.receipt["message"])
        self.assertFalse(restored.submit(self.command(), bridge_id="bridge-0001", mapping=self.mapping, sample=self.sample))
        self.reader._run.assert_not_awaited()
        await restored.close()

    async def test_wrong_epoch_bridge_expiry_action_and_non_numeric_song_fail(self):
        changes = [{"serverSessionId": "old"}, {"bridgeId": "wrong"}, {"expiresAtMs": 10999},
                   {"expiresAtMs": 50000}, {"action": "shell"}, {"song": {"id": "1;reboot"}},
                   {"song": {"id": True}}, {"song": {"id": "１２３"}}]
        for index, change in enumerate(changes):
            command = self.command("invalid-%04d" % index, **change)
            self.submit(command)
            self.assertEqual(self.executor.receipt["status"], "failed")
            self.executor.acknowledge(command["id"])
        self.reader._run.assert_not_awaited()

    async def test_invalid_command_does_not_block_later_valid_receipt(self):
        self.submit(self.command("invalid-0001", action="shell"))
        self.executor.acknowledge("invalid-0001")
        self.assertTrue(self.submit(self.command("valid-000001")))
        await self.finish()
        self.assertEqual(self.executor.receipt["id"], "valid-000001")
        self.assertEqual(self.executor.receipt["status"], "dispatched")

    async def test_epoch_change_during_identity_check_prevents_launch(self):
        started, proceed = asyncio.Event(), asyncio.Event()
        async def identity(serial):
            started.set()
            await proceed.wait()
            return "physical-phone"
        self.reader._identity.side_effect = identity
        self.submit()
        await started.wait()
        self.executor.observe(self.sample, mapping=SimpleNamespace(**dict(vars(self.mapping), server_session_id="new-epoch")))
        proceed.set()
        await self.finish()
        self.reader._run.assert_not_awaited()
        self.assertEqual(self.executor.receipt["status"], "failed")

    async def test_pending_launch_does_not_hold_sampling_lock_and_early_ack_is_ignored(self):
        started, proceed = asyncio.Event(), asyncio.Event()
        async def launch(*args):
            started.set()
            await proceed.wait()
            return "Status: ok\n"
        self.reader._run.side_effect = launch
        self.submit()
        await started.wait()
        await asyncio.wait_for(self.reader._lock.acquire(), timeout=0.1)
        self.reader._lock.release()
        self.assertFalse(self.executor.acknowledge("command-0001"))
        self.assertFalse(self.submit())
        proceed.set()
        await self.finish()
        self.assertIsNotNone(self.executor.receipt)

    async def test_timeout_and_subprocess_errors_are_sanitized(self):
        self.reader._run.side_effect = RuntimeError("private-ip TOP-SECRET")
        self.submit()
        await self.finish()
        self.assertNotIn("TOP-SECRET", self.executor.receipt["message"])
        self.executor.acknowledge("command-0001")
        self.executor.timeout = 0.02
        self.reader._run.side_effect = lambda *args: None
        async def never_finish(*args):
            await asyncio.Event().wait()
        self.reader._run.side_effect = never_finish
        self.submit(self.command("command-0002"))
        await asyncio.wait_for(self.finish(), timeout=0.5)
        self.assertEqual(self.executor.receipt["status"], "failed")

    async def test_journal_is_bounded_and_only_expired_acknowledged_records_pruned(self):
        with patch("ktv_sync.phone_control._MAX_RECORDS", 2):
            self.submit(self.command("invalid-0001", action="shell"))
            self.submit(self.command("invalid-0002", action="shell"))
            with self.assertRaises(PhoneControlError):
                self.submit(self.command("invalid-0003", action="shell"))
            self.executor.acknowledge("invalid-0001")
            self.time = 22000
            self.sample["serverTimeMs"] = self.time
            self.submit(self.command("invalid-0003", action="shell"))
            self.assertEqual(len(list(self.executor.directory.glob("*.json"))), 2)
            self.assertEqual(self.executor.receipt["id"], "invalid-0002")

    async def test_disk_failure_before_reservation_never_launches(self):
        with patch("ktv_sync.phone_control.os.open", side_effect=OSError("secret")):
            with self.assertRaises(OSError):
                self.submit()
        self.reader._run.assert_not_awaited()


class PlaybackControlTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = PhoneControlTests.asyncTearDown
    submit = PhoneControlTests.submit
    finish = PhoneControlTests.finish
    async def asyncSetUp(self):
        await PhoneControlTests.asyncSetUp(self)
        from ktv_sync.adb import parse_media_sessions
        self.dump = (Path(__file__).parent / "fixtures" / "media_session_live.txt").read_text()
        self.sample.update(parse_media_sessions(self.dump)[0])
        self.listing = "Sessions:\n tag=MediaSession, package=com.netease.cloudmusic\n"
        self.output = "V2Monitoring session MediaSession... available commands: play, pause, next, previous\n(q)uit: finish monitoring\n"
        self.reader._run.side_effect = self.device_response

    async def device_response(self, *args):
        if "list-sessions" in args:
            return self.listing
        if "dumpsys" in args:
            return self.dump
        return self.output

    def command(self, identifier="command-0001", **changes):
        result = PhoneControlTests.command(self, identifier, action="pause")
        result.pop("song")
        result["track"] = {key: self.sample[key] for key in ("trackKey", "title", "artist", "sessionId")}
        result.update(changes)
        return result

    def dispatched_calls(self):
        return [call for call in self.reader._run.await_args_list if any(" | cmd media_session monitor " in item for item in call.args)]

    async def test_explicit_pause_and_resume_are_session_scoped_and_journaled(self):
        for index, (action, word) in enumerate((("pause", "pause"), ("resume", "play"))):
            command = self.command("transport-%04d" % index, action=action)
            self.assertTrue(self.submit(command))
            await self.finish()
            self.assertEqual(self.executor.receipt["status"], "dispatched")
            expected = "printf '" + word + "\\nq\\n' | cmd media_session monitor 'MediaSession' 2>&1"
            self.assertEqual(self.dispatched_calls()[-1].args, ("-s", self.sample["serial"], "shell", expected))
            record = json.loads(self.executor._path(command["id"]).read_text())
            self.assertEqual(record["status"], "dispatched")
            self.assertFalse(self.submit(command))
            self.executor.acknowledge(command["id"])
        self.assertEqual(len(self.dispatched_calls()), 2)

    async def test_transport_replay_survives_restart_without_dispatch(self):
        self.submit()
        await self.finish()
        restored = PhoneCommandExecutor(self.reader, self.temp.name, clock=lambda: self.time)
        self.assertFalse(restored.submit(self.command(), bridge_id="bridge-0001", mapping=self.mapping, sample=self.sample))
        self.assertEqual(len(self.dispatched_calls()), 1)
        await restored.close()

    async def test_missing_or_changed_track_fields_and_shell_tag_are_rejected(self):
        original = self.command()["track"]
        for index, track in enumerate((None, {}, dict(original, title="Other"), dict(original, artist="Other"),
                                       dict(original, trackKey="other"), dict(original, sessionId="com.other.app/MediaSession/15"),
                                       dict(original, sessionId="com.netease.cloudmusic/MediaSession';reboot/15"))):
            self.submit(self.command("bad-track-%04d" % index, track=track))
            self.assertEqual(self.executor.receipt["status"], "failed")
            self.executor.acknowledge("bad-track-%04d" % index)
        self.reader._run.assert_not_awaited()

    async def test_fresh_dump_track_session_and_activation_change_fail_closed(self):
        original = self.dump
        changes = (original.replace("description=弯弯, 暗杠, null", "description=Other, 暗杠, null"),
                   original.replace("MediaSession/15", "MediaSession/16"),
                   original.replace("active=true", "active=false"),
                   original.replace("state=PLAYING(3)", "state=BUFFERING(6)"))
        for index, dump in enumerate(changes):
            self.dump = dump
            self.assertTrue(self.submit(self.command("changed-%04d" % index)))
            await self.finish()
            self.assertEqual(self.executor.receipt["status"], "failed")
            self.executor.acknowledge("changed-%04d" % index)
        self.assertFalse(self.dispatched_calls())

    async def test_duplicate_tag_in_any_package_or_unsupported_listing_fail_closed(self):
        original = self.listing
        listings = (original + " tag=MediaSession, package=com.other.app\n", original + original,
                    "Sessions:\n tag=Other, package=com.netease.cloudmusic\n", "Unknown command: list-sessions\n")
        for index, listing in enumerate(listings):
            self.listing = listing
            self.submit(self.command("listing-%04d" % index))
            await self.finish()
            self.assertEqual(self.executor.receipt["status"], "failed")
            self.executor.acknowledge("listing-%04d" % index)
        self.assertFalse(self.dispatched_calls())

    async def test_expiry_or_device_change_during_fresh_read_prevents_dispatch(self):
        original = self.device_response
        async def expire(*args):
            result = await original(*args)
            if "dumpsys" in args:
                self.time += 11000
            return result
        self.reader._run.side_effect = expire
        self.submit()
        await self.finish()
        self.assertEqual(self.executor.receipt["status"], "failed")
        self.assertFalse(self.dispatched_calls())

    async def test_observed_session_switch_during_fresh_read_prevents_dispatch(self):
        original = self.device_response
        async def switch(*args):
            result = await original(*args)
            if "dumpsys" in args:
                self.executor.observe(dict(self.sample, sessionId="com.netease.cloudmusic/MediaSession/16"))
            return result
        self.reader._run.side_effect = switch
        self.submit()
        await self.finish()
        self.assertEqual(self.executor.receipt["status"], "failed")
        self.assertFalse(self.dispatched_calls())

    async def test_monitor_errors_are_failures_but_state_error_null_is_not(self):
        original = self.output
        for index, output in enumerate(("No session found with id MediaSession", original + "Failed to dispatch 127\n",
                                        original + "Error registering monitor callback\n", original + "onSessionDestroyed\n")):
            self.output = output
            self.submit(self.command("monitor-%04d" % index))
            await self.finish()
            self.assertEqual(self.executor.receipt["status"], "failed")
            self.executor.acknowledge("monitor-%04d" % index)
        self.output = original + "onPlaybackStateChanged PlaybackState {state=PAUSED(2), error=null}\n"
        self.submit(self.command("monitor-valid"))
        await self.finish()
        self.assertEqual(self.executor.receipt["status"], "dispatched")

    async def test_stale_sample_or_unknown_state_never_dispatches(self):
        for index, changes in enumerate(({"serverTimeMs": self.time - 3001}, {"state": "UNKNOWN"}, {"active": False})):
            self.submit(self.command("stale-%04d" % index), sample=dict(self.sample, **changes))
            self.assertEqual(self.executor.receipt["status"], "failed")
            self.executor.acknowledge("stale-%04d" % index)
        self.reader._run.assert_not_awaited()

    async def test_transport_keeps_bridge_epoch_ttl_and_clock_validation(self):
        changes = ({"bridgeId": "other-bridge"}, {"serverSessionId": "other-epoch"},
                   {"issuedAtMs": self.time + 1251}, {"expiresAtMs": self.time + 1000},
                   {"expiresAtMs": self.time + 31001}, {"expiresAtMs": float("nan")})
        for index, change in enumerate(changes):
            command = self.command("invalid-transport-%04d" % index, **change)
            self.submit(command)
            self.assertEqual(self.executor.receipt["status"], "failed")
            self.executor.acknowledge(command["id"])
        self.mapping.rtt_ms = 2001
        self.submit(self.command("invalid-transport-rtt"))
        self.assertEqual(self.executor.receipt["status"], "failed")
        self.reader._run.assert_not_awaited()

    async def test_transport_identity_mismatch_never_reads_or_controls_session(self):
        self.reader._identity.return_value = "other-phone"
        self.submit()
        await self.finish()
        self.assertEqual(self.executor.receipt["status"], "failed")
        self.reader._run.assert_not_awaited()

    async def test_uncertain_monitor_timeout_never_retries_and_does_not_hold_reader(self):
        original = self.device_response
        self.executor.timeout = 0.05
        attempted = asyncio.Event()
        async def timeout(*args):
            if any(" | cmd media_session monitor " in arg for arg in args):
                record = json.loads(self.executor._path("command-0001").read_text())
                self.assertEqual(record["status"], "attempted")
                self.assertFalse(self.reader._lock.locked())
                attempted.set()
                await asyncio.Event().wait()
            return await original(*args)
        self.reader._run.side_effect = timeout
        self.submit()
        await asyncio.wait_for(attempted.wait(), 1)
        await self.finish()
        self.assertEqual(self.executor.receipt["status"], "failed")
        self.assertFalse(self.submit())
        self.assertEqual(len(self.dispatched_calls()), 1)

    async def test_device_selection_change_during_read_prevents_dispatch(self):
        original = self.device_response
        async def switch(*args):
            result = await original(*args)
            if "dumpsys" in args:
                self.reader._selected = "other-phone"
            return result
        self.reader._run.side_effect = switch
        self.submit()
        await self.finish()
        self.assertEqual(self.executor.receipt["status"], "failed")
        self.assertFalse(self.dispatched_calls())


if __name__ == "__main__":
    unittest.main()
