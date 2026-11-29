import asyncio
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from ktv_sync.adb import (
    AdbError, AdbReader, choose_session, estimate_position,
    parse_clock_sample, parse_devices, parse_media_sessions,
)


FIXTURE = (Path(__file__).parent / "fixtures" / "media_session_live.txt").read_text()


def session_block(number=1, active="true", state="PLAYING(3)", position=1000, updated=10000, metadata="Song, Artist, null"):
    return (
        "    MediaSession com.netease.cloudmusic/MediaSession/" + str(number) + " (userId=0)\n"
        "      ownerPid=100, ownerUid=10312, userId=0\n"
        "      package=com.netease.cloudmusic\n"
        "      active=" + active + "\n"
        "      state=PlaybackState {state=" + state + ", position=" + str(position)
        + ", buffered position=999999, speed=1.0, updated=" + str(updated) + ", actions=822}\n"
        "      metadata: size=11, description=" + metadata + "\n"
    )


def sample_output(dump=FIXTURE, before="2309200.00", after="2309200.04"):
    return "__KTV_UPTIME_BEFORE__\n" + before + " 200.00\n" + dump + "__KTV_UPTIME_AFTER__\n" + after + " 200.01\n"


class ParsingTests(unittest.TestCase):
    def test_real_full_dump_keeps_large_timestamps(self):
        sessions = parse_media_sessions(FIXTURE)
        self.assertEqual(len(sessions), 1)
        session = sessions[0]
        self.assertEqual(session["title"], "弯弯")
        self.assertEqual(session["artist"], "暗杠")
        self.assertEqual(session["rawUpdatedMs"], 2308996633)
        self.assertEqual(session["rawPositionMs"], 0)
        self.assertIsNone(session["durationMs"])
        self.assertIsNone(session["album"])

    def test_active_pause_beats_stale_inactive_playing(self):
        text = session_block(1, active="false", updated=90000) + session_block(2, state="PAUSED(2)", updated=10000)
        chosen = choose_session(parse_media_sessions(text))
        self.assertTrue(chosen["sessionId"].endswith("/2"))
        self.assertEqual(chosen["state"], "PAUSED")

    def test_ambiguous_active_sessions_raise(self):
        with self.assertRaises(AdbError):
            choose_session(parse_media_sessions(session_block(1) + session_block(2)))

    def test_duplicate_global_priority_summary_not_two_sessions(self):
        block = "Global priority session is com.netease.cloudmusic/MediaSession/1 (userId=0)\n" + session_block()
        self.assertEqual(len(parse_media_sessions(block)), 1)

    def test_missing_fields_stay_unknown(self):
        block = session_block()
        block = block.replace("state=PlaybackState {state=PLAYING(3), position=1000, buffered position=999999, speed=1.0, updated=10000, actions=822}", "state=null")
        session = parse_media_sessions(block)[0]
        self.assertIsNone(session["rawPositionMs"])
        self.assertIsNone(session["speed"])
        self.assertEqual(session["state"], "UNKNOWN")

    def test_numeric_state_and_multiartist_name(self):
        session = parse_media_sessions(session_block(state="2", metadata="朋友圈 (要怪就怪我不争气), 高宇Slient/#0000FF/Sapling/B.T.M, null"))[0]
        self.assertEqual(session["state"], "PAUSED")
        self.assertEqual(session["artist"], "高宇Slient/#0000FF/Sapling/B.T.M")

    def test_explicit_metadata_wins_and_id_stays_opaque(self):
        text = session_block(metadata="Wrong, Other, null") + (
            "      android.media.metadata.TITLE=Right, song\n"
            "      android.media.metadata.ARTIST=Artist, One\n"
            "      android.media.metadata.ALBUM=Album\n"
            "      android.media.metadata.MEDIA_ID=opaque:123\n"
            "      android.media.metadata.DURATION=123456\n"
        )
        session = parse_media_sessions(text)[0]
        self.assertEqual(session["title"], "Right, song")
        self.assertEqual(session["artist"], "Artist, One")
        self.assertEqual(session["album"], "Album")
        self.assertEqual(session["durationMs"], 123456)
        self.assertTrue(session["trackKey"].endswith(":id:opaque:123"))

    def test_ambiguous_description_does_not_guess(self):
        session = parse_media_sessions(session_block(metadata="Song, Part two, Artist, null"))[0]
        self.assertIsNone(session["title"])
        self.assertIsNone(session["trackKey"])
        self.assertIn("metadataError", session)

    def test_version_qualifier_comma_is_preserved(self):
        session = parse_media_sessions(session_block(metadata="Song (Live, 2026), Artist, null"))[0]
        self.assertEqual(session["title"], "Song (Live, 2026)")

    def test_metadata_hash_stable_across_sessions(self):
        first = parse_media_sessions(session_block(1))[0]
        second = parse_media_sessions(session_block(99))[0]
        self.assertEqual(first["trackKey"], second["trackKey"])

    def test_no_target_session_is_actionable(self):
        with self.assertRaisesRegex(AdbError, "网易云"):
            choose_session(parse_media_sessions("MEDIA SESSION SERVICE\n"))


class ClockTests(unittest.TestCase):
    def setUp(self):
        self.session = parse_media_sessions(session_block())[0]

    def test_fixed_anchor_advances_without_resetting(self):
        first = estimate_position(self.session, 12000)[0]
        second = estimate_position(self.session, 18000)[0]
        self.assertEqual(first, 3000)
        self.assertEqual(second - first, 6000)

    def test_pause_freezes_even_with_speed_one(self):
        self.session["state"] = "PAUSED"
        self.assertEqual(estimate_position(self.session, 90000)[0], 1000)

    def test_seek_uses_new_anchor(self):
        self.session.update(rawPositionMs=55000, rawUpdatedMs=12000)
        self.assertEqual(estimate_position(self.session, 13000)[0], 56000)
        self.session.update(rawPositionMs=5000, rawUpdatedMs=14000)
        self.assertEqual(estimate_position(self.session, 15000)[0], 6000)

    def test_invalid_anchors_do_not_guess(self):
        for changes, now in [
            ({"rawPositionMs": -1}, 12000),
            ({"rawUpdatedMs": None}, 12000),
            ({"rawUpdatedMs": 13000}, 12000),
            ({"speed": float("nan")}, 12000),
            ({"speed": 0}, 12000),
            ({}, 30000000),
            ({"active": False}, 12000),
            ({"durationMs": 100}, 30000),
        ]:
            with self.subTest(changes=changes):
                sample = dict(self.session, **changes)
                estimated, status, error = estimate_position(sample, now)
                self.assertIsNone(estimated)
                self.assertEqual(status, "unavailable")
                self.assertTrue(error)

    def test_clock_sample_maps_at_host_receipt(self):
        dump, device_time = parse_clock_sample(sample_output(before="100.00", after="100.04"), 500, 700)
        self.assertEqual(dump, FIXTURE)
        self.assertEqual(device_time, 100120)

    def test_clock_reboot_and_inconsistent_sample_rejected(self):
        for before, after in [("100.00", "99.00"), ("100.00", "105.00"), ("nan", "nan")]:
            with self.subTest(before=before, after=after):
                with self.assertRaises(AdbError):
                    parse_clock_sample(sample_output(before=before, after=after), 500, 700)


class DeviceTests(unittest.IsolatedAsyncioTestCase):
    async def test_duplicate_ip_and_mdns_are_deduplicated_by_identity(self):
        reader = AdbReader()
        listing = "List of devices attached\n192.168.1.20:5555 device product:x\nadb-phone._adb-tls-connect._tcp device\n"
        reader._run = AsyncMock(side_effect=[listing, "same-phone\n", "same-phone\n"])
        serial, identity = await reader._select_device()
        self.assertEqual(serial, "192.168.1.20:5555")
        self.assertEqual(identity, "same-phone")
        for call in reader._run.call_args_list[1:]:
            self.assertEqual(call.args[0], "-s")

    async def test_multiple_real_devices_require_explicit_choice(self):
        reader = AdbReader()
        reader._run = AsyncMock(side_effect=["a device\nb device\n", "phone-one", "phone-two"])
        with self.assertRaisesRegex(AdbError, "--device"):
            await reader._select_device()

    async def test_unknown_identity_cannot_prove_duplicates(self):
        reader = AdbReader()
        reader._run = AsyncMock(side_effect=["a device\nb device\n", "", ""])
        with self.assertRaises(AdbError):
            await reader._select_device()

    async def test_explicit_target_never_falls_back(self):
        reader = AdbReader(device="wanted")
        reader._run = AsyncMock(return_value="other device\nwanted offline\n")
        with self.assertRaisesRegex(AdbError, "不会自动切换"):
            await reader._select_device()

    async def test_explicit_target_resolves_multiple_devices(self):
        reader = AdbReader(device="b")
        reader._run = AsyncMock(side_effect=["a device\nb device\n", "phone-two"])
        self.assertEqual(await reader._select_device(), ("b", "phone-two"))

    async def test_authorization_error_preserved(self):
        reader = AdbReader()
        reader._run = AsyncMock(return_value="phone unauthorized\n")
        with self.assertRaisesRegex(AdbError, "unauthorized"):
            await reader._select_device()

    async def test_last_wireless_target_is_reconnected_without_guessing(self):
        reader = AdbReader()
        serial = "192.168.1.20:5555"
        reader._run = AsyncMock(side_effect=[serial + " device\n", "phone-one"])
        self.assertEqual(await reader._select_device(), (serial, "phone-one"))
        reader._run = AsyncMock(side_effect=["", "connected", serial + " device\n", "phone-one"])
        self.assertEqual(await reader._select_device(), (serial, "phone-one"))
        self.assertEqual(reader._run.call_args_list[1].args, ("connect", serial))

    async def test_reconnect_has_five_second_cooldown(self):
        reader = AdbReader(device="192.168.1.20:5555")
        reader._run = AsyncMock(return_value="")
        with patch("ktv_sync.adb._monotonic", side_effect=[100, 104.9, 105]):
            self.assertTrue(await reader._reconnect_known(reader.device))
            self.assertFalse(await reader._reconnect_known(reader.device))
            self.assertTrue(await reader._reconnect_known(reader.device))
        self.assertEqual(reader._run.call_count, 2)
        self.assertEqual(reader._run.call_args.args, ("connect", reader.device))

    async def test_lost_auto_target_never_switches_to_another_phone(self):
        reader = AdbReader()
        serial = "192.168.1.20:5555"
        reader._run = AsyncMock(side_effect=[serial + " device\n", "phone-one"])
        await reader._select_device()
        reader._run = AsyncMock(side_effect=["other device\n", "failed", "other device\n", "phone-two"])
        with self.assertRaisesRegex(AdbError, "不会自动切换"):
            await reader._select_device()
        self.assertEqual(reader._run.call_args_list[1].args, ("connect", serial))

    async def test_same_phone_can_recover_via_verified_mdns_entry(self):
        reader = AdbReader()
        serial = "192.168.1.20:5555"
        mdns = "adb-phone._adb-tls-connect._tcp"
        reader._run = AsyncMock(side_effect=[serial + " device\n", "phone-one"])
        await reader._select_device()
        reader._run = AsyncMock(side_effect=[mdns + " device\n", "failed", mdns + " device\n", "phone-one"])
        self.assertEqual(await reader._select_device(), (mdns, "phone-one"))

    async def test_pinned_phone_remains_selected_when_another_phone_appears(self):
        reader = AdbReader()
        reader._run = AsyncMock(side_effect=["a device\n", "phone-one"])
        await reader._select_device()
        reader._run = AsyncMock(side_effect=["a device\nb device\n", "phone-one", "phone-two"])
        self.assertEqual(await reader._select_device(), ("a", "phone-one"))

    async def test_usb_and_service_names_never_get_connect_attempts(self):
        reader = AdbReader()
        reader._run = AsyncMock()
        self.assertFalse(await reader._reconnect_known("usb-serial"))
        self.assertFalse(await reader._reconnect_known("adb-phone._adb-tls-connect._tcp"))
        self.assertFalse(await reader._reconnect_known(None))
        reader._run.assert_not_called()

    async def test_explicit_reconnect_does_not_accept_different_identity(self):
        serial = "192.168.1.20:5555"
        reader = AdbReader(device=serial)
        reader._run = AsyncMock(side_effect=[serial + " device\n", "phone-one"])
        await reader._select_device()
        reader._run = AsyncMock(side_effect=["", "connected", serial + " device\n", "phone-two"])
        with self.assertRaisesRegex(AdbError, "身份发生变化"):
            await reader._select_device()

    async def test_read_contract_and_estimated_receipt_position(self):
        reader = AdbReader()
        reader._run = AsyncMock(side_effect=["phone device\n", "identity", sample_output()])
        with patch("ktv_sync.adb._monotonic", side_effect=[500.0, 500.1]):
            result = await reader.read()
        self.assertEqual(result["serverTimeMs"], 500100)
        self.assertAlmostEqual(result["sampleRttMs"], 100)
        self.assertAlmostEqual(result["deviceTimeMs"], 2309200070)
        self.assertAlmostEqual(result["estimatedPositionMs"], 203437)
        self.assertEqual(result["syncStatus"], "estimated")
        self.assertEqual(result["deviceIdentity"], "identity")
        self.assertEqual(reader._run.call_args.args[:3], ("-s", "phone", "shell"))

    async def test_slow_sample_does_not_drive_lyrics(self):
        reader = AdbReader()
        reader._run = AsyncMock(side_effect=["phone device\n", "identity", sample_output()])
        with patch("ktv_sync.adb._monotonic", side_effect=[500.0, 503.0]):
            result = await reader.read()
        self.assertIsNone(result["estimatedPositionMs"])
        self.assertEqual(result["syncStatus"], "unavailable")

    async def test_subprocess_timeout_kills_and_reaps(self):
        calls = []

        async def communicate():
            calls.append(True)
            if len(calls) == 1:
                await asyncio.sleep(10)
            return b"", b""

        process = Mock()
        process.communicate = communicate
        process.kill = Mock()
        reader = AdbReader(timeout=0.01)
        with patch("ktv_sync.adb.asyncio.create_subprocess_exec", AsyncMock(return_value=process)):
            with self.assertRaisesRegex(AdbError, "超时"):
                await reader._run("-s", "phone", "shell", "getprop", "ro.serialno")
        process.kill.assert_called_once()
        self.assertEqual(len(calls), 2)

    async def test_subprocess_cancellation_kills_and_reaps(self):
        started = asyncio.Event()
        calls = []

        async def communicate():
            calls.append(True)
            if len(calls) == 1:
                started.set()
                await asyncio.sleep(10)
            return b"", b""

        process = Mock()
        process.communicate = communicate
        process.kill = Mock()
        with patch("ktv_sync.adb.asyncio.create_subprocess_exec", AsyncMock(return_value=process)):
            task = asyncio.create_task(AdbReader()._run("-s", "phone", "shell", "getprop", "ro.serialno"))
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        process.kill.assert_called_once()
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
