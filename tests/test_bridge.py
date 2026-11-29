import asyncio
import io
import json
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock

import aiohttp

from ktv_sync.bridge import (
    BridgeError, BridgeRunner, ClockMapping, HttpTransport, make_payload,
    normalize_url, read_token, retry_delay, stable_bridge_id, synchronize_clock,
)
from ktv_sync.phone_control import PhoneCommandExecutor


def control_reader():
    sample = {"serverTimeMs": 1000, "serial": "phone-serial", "deviceIdentity": "phone-hardware"}
    return Mock(read=AsyncMock(return_value=sample), _lock=asyncio.Lock(), _selected="phone-serial",
                _pinned_identity="phone-hardware", _identity=AsyncMock(return_value="phone-hardware"),
                _run=AsyncMock(return_value="Status: ok\n"))


def control_command():
    return {"id": "command-0001", "action": "play", "song": {"id": "3455170083"},
            "bridgeId": "bridge-test", "serverSessionId": "server", "issuedAtMs": 11000, "expiresAtMs": 21000}


class BridgePureTests(unittest.TestCase):
    def test_https_subpath_preserved(self):
        self.assertEqual(normalize_url("https://ktv.example.com/ktv/"), "https://ktv.example.com/ktv")
        self.assertEqual(normalize_url("http://127.0.0.1:8765/ktv"), "http://127.0.0.1:8765/ktv")

    def test_no_plaintext_or_url_credentials(self):
        for url in ("http://example.com/ktv", "https://user:secret@example.com/ktv", "https://example.com?token=secret", "https://example.com/#secret"):
            with self.subTest(url=url), self.assertRaises(ValueError) as result:
                normalize_url(url)
            self.assertNotIn("secret", str(result.exception))

    def test_token_sources_and_errors_do_not_expose_secret(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "token"
            path.write_text("file-secret\n")
            self.assertEqual(read_token(path, {"KTV_PUBLISH_TOKEN": "env-secret"}), "file-secret")
            self.assertEqual(read_token(None, {"KTV_PUBLISH_TOKEN": "env-secret"}), "env-secret")
            with self.assertRaises(ValueError) as result:
                read_token(None, {"KTV_PUBLISH_TOKEN": "secret\ninvalid"})
            self.assertNotIn("secret", str(result.exception))

    def test_bridge_id_stable_and_private(self):
        with tempfile.TemporaryDirectory() as directory:
            first = stable_bridge_id(Path(directory))
            self.assertEqual(stable_bridge_id(Path(directory)), first)
            self.assertEqual((Path(directory) / "bridge-id").stat().st_mode & 0o777, 0o600)

    def test_payload_maps_cross_machine_clock_without_leaking_device_identity(self):
        mapping = ClockMapping(700000, 60, 10000, "server-generation")
        sample = {"serverTimeMs": 10200, "estimatedPositionMs": 5500, "state": "PLAYING", "serial": "private-ip", "deviceIdentity": "private-hardware"}
        payload = make_payload("bridge", 4, sample, mapping, 10400)
        self.assertEqual(payload["capturedServerTimeMs"], 710200)
        self.assertEqual(payload["sampleAgeMs"], 200)
        self.assertEqual(payload["clockAgeMs"], 400)
        self.assertEqual(payload["serverSessionId"], "server-generation")
        self.assertNotIn("serverTimeMs", payload["sample"])
        self.assertNotIn("serial", payload["sample"])
        self.assertNotIn("deviceIdentity", payload["sample"])
        self.assertEqual(sample["serverTimeMs"], 10200)

    def test_stale_samples_and_stale_clock_are_discarded(self):
        mapping = ClockMapping(0, 50, 1000, "server")
        for capture, current, code in [(1000, 4001, "stale_sample"), (2000, 1999, "stale_sample"), (47000, 47000, "clock_stale")]:
            with self.subTest(code=code), self.assertRaises(BridgeError) as result:
                make_payload("bridge", 1, {"serverTimeMs": capture}, mapping, current)
            self.assertEqual(result.exception.code, code)

    def test_backoff_is_bounded_and_conflicts_do_not_flood(self):
        self.assertEqual([retry_delay(i, "network") for i in range(1, 7)], [1, 2, 4, 8, 15, 15])
        self.assertEqual(retry_delay(1, "bridge_conflict"), 15)
        self.assertEqual(retry_delay(1, "sequence_conflict"), 6)
        self.assertEqual(retry_delay(1, "rate_limit"), 30)

    def test_actual_receiver_uses_mapped_capture_time_for_network_compensation(self):
        from ktv_sync.relay import RelayReceiver
        sample = {
            "serverTimeMs": 1050, "estimatedPositionMs": 4000,
            "state": "PLAYING", "active": True, "speed": 1,
            "rawPositionMs": 0, "rawUpdatedMs": 1000,
            "sampleRttMs": 80, "syncStatus": "estimated",
            "durationMs": None, "title": "Song", "artist": "Artist",
            "trackKey": "track-one", "serial": "private-ip",
        }
        payload = make_payload("bridge-test", 1, sample, ClockMapping(10000, 100, 1000, "server"), 1100)
        normalized = RelayReceiver().accept(payload, 11200, "server")
        self.assertEqual(normalized["serverTimeMs"], 11050)
        # The cloud controller advances the original sample through the full
        # 150 ms capture-to-receipt delay, including the outbound HTTP transit.
        compensated = normalized["estimatedPositionMs"] + (11200 - normalized["serverTimeMs"]) * normalized["speed"]
        self.assertEqual(compensated, 4150)
        self.assertNotEqual(normalized["serial"], "private-ip")


class BridgeAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_control_capability_ack_before_repeated_command_never_relaunches(self):
        with tempfile.TemporaryDirectory() as directory:
            reader = control_reader()
            executor = PhoneCommandExecutor(reader, directory, clock=lambda: 1002)
            transport = Mock(publish=AsyncMock(side_effect=[
                {"command": control_command(), "receiptAck": None},
                {"command": control_command(), "receiptAck": "command-0001"},
            ]))
            runner = BridgeRunner(reader, transport, "bridge-test", clock=lambda: 1002, executor=executor)
            runner.mapping = ClockMapping(10000, 20, 1000, "server")
            try:
                initial = await runner.step()
                self.assertEqual(initial["controlCapabilities"], ["play-song-v1", "playback-control-v1"])
                self.assertIsNone(initial["controlReceipt"])
                await executor.task
                second = await runner.step()
                self.assertEqual(second["controlReceipt"]["status"], "dispatched")
                self.assertIsNone(executor.receipt)
                reader._run.assert_awaited_once()
            finally:
                await runner.close()

    async def test_pause_command_delivery_returns_receipt_with_both_capabilities(self):
        from ktv_sync.adb import parse_media_sessions
        dump = (Path(__file__).parent / "fixtures" / "media_session_live.txt").read_text()
        with tempfile.TemporaryDirectory() as directory:
            reader = control_reader()
            reader.read.return_value.update(parse_media_sessions(dump)[0])
            command = control_command()
            command.pop("song")
            command.update(action="pause", track={key: reader.read.return_value[key]
                                                  for key in ("trackKey", "title", "artist", "sessionId")})
            async def device(*args):
                if "list-sessions" in args:
                    return "Sessions:\n tag=MediaSession, package=com.netease.cloudmusic\n"
                if "dumpsys" in args:
                    return dump
                return "V2Monitoring session MediaSession... available commands: play, pause, next, previous\n"
            reader._run.side_effect = device
            executor = PhoneCommandExecutor(reader, directory, clock=lambda: 1002)
            transport = Mock(publish=AsyncMock(side_effect=[{"command": command},
                                                          {"receiptAck": command["id"]}]))
            runner = BridgeRunner(reader, transport, "bridge-test", clock=lambda: 1002, executor=executor)
            runner.mapping = ClockMapping(10000, 20, 1000, "server")
            try:
                first = await runner.step()
                self.assertEqual(first["controlCapabilities"], ["play-song-v1", "playback-control-v1"])
                self.assertEqual(first["sample"]["sessionId"], command["track"]["sessionId"])
                await executor.task
                second = await runner.step()
                self.assertEqual(second["controlReceipt"]["status"], "dispatched")
                self.assertIsNone(executor.receipt)
                self.assertIn("printf 'pause", reader._run.await_args_list[-1].args[-1])
                self.assertEqual(reader._run.await_count, 3)
            finally:
                await runner.close()

    async def test_control_receipt_retries_after_lost_publish_response(self):
        with tempfile.TemporaryDirectory() as directory:
            reader = control_reader()
            executor = PhoneCommandExecutor(reader, directory, clock=lambda: 1002)
            transport = Mock(publish=AsyncMock(side_effect=[
                {"command": control_command()}, BridgeError("network"),
                {"command": None, "receiptAck": "command-0001"},
            ]))
            runner = BridgeRunner(reader, transport, "bridge-test", clock=lambda: 1002, executor=executor)
            runner.mapping = ClockMapping(10000, 20, 1000, "server")
            try:
                await runner.step()
                await executor.task
                with self.assertRaises(BridgeError):
                    await runner.step()
                self.assertEqual(executor.receipt["id"], "command-0001")
                await runner.step()
                sent = [call.args[0]["controlReceipt"] for call in transport.publish.call_args_list]
                self.assertEqual(sent[1], sent[2])
                self.assertIsNone(executor.receipt)
                reader._run.assert_awaited_once()
            finally:
                await runner.close()

    async def test_samples_continue_while_phone_launch_is_pending(self):
        with tempfile.TemporaryDirectory() as directory:
            reader = control_reader()
            started, proceed = asyncio.Event(), asyncio.Event()
            async def launch(*args):
                started.set()
                await proceed.wait()
                return "Status: ok\n"
            reader._run.side_effect = launch
            executor = PhoneCommandExecutor(reader, directory, clock=lambda: 1002)
            transport = Mock(publish=AsyncMock(return_value={"command": control_command()}))
            runner = BridgeRunner(reader, transport, "bridge-test", clock=lambda: 1002, executor=executor)
            runner.mapping = ClockMapping(10000, 20, 1000, "server")
            try:
                await runner.step()
                await started.wait()
                await asyncio.wait_for(runner.step(), timeout=0.2)
                self.assertEqual(reader.read.await_count, 2)
                self.assertEqual(transport.publish.await_count, 2)
                self.assertFalse(executor.task.done())
                proceed.set()
                await executor.task
                reader._run.assert_awaited_once()
            finally:
                await runner.close()

    async def test_clock_uses_lowest_rtt_midpoint(self):
        transport = Mock()
        transport.clock = AsyncMock(side_effect=[
            {"serverTimeMs": 1050, "serverSessionId": "a"},
            {"serverTimeMs": 1105, "serverSessionId": "a"},
            {"serverTimeMs": 1160, "serverSessionId": "a"},
        ])
        clock = Mock(side_effect=[0, 100, 100, 110, 110, 210])
        mapping = await synchronize_clock(transport, clock)
        self.assertEqual(mapping.offset_ms, 1000)
        self.assertEqual(mapping.rtt_ms, 10)
        self.assertEqual(mapping.synced_local_ms, 110)

    async def test_restart_during_clock_sync_discards_old_epoch(self):
        transport = Mock()
        transport.clock = AsyncMock(side_effect=[
            {"serverTimeMs": 1005, "serverSessionId": "old"},
            {"serverTimeMs": 120, "serverSessionId": "new"},
            {"serverTimeMs": 150, "serverSessionId": "new"},
        ])
        mapping = await synchronize_clock(transport, Mock(side_effect=[0, 10, 10, 40, 40, 60]))
        self.assertEqual(mapping.server_session_id, "new")
        self.assertEqual(mapping.offset_ms, 100)

    async def test_excessive_clock_rtt_rejected(self):
        transport = Mock(clock=AsyncMock(return_value={"serverTimeMs": 1, "serverSessionId": "a"}))
        with self.assertRaises(BridgeError) as result:
            await synchronize_clock(transport, Mock(side_effect=[0, 3000, 3000, 6000, 6000, 9000]))
        self.assertEqual(result.exception.code, "clock_stale")

    async def test_retries_sample_fresh_state_and_never_reuse_sequence(self):
        reader = Mock(read=AsyncMock(side_effect=[{"serverTimeMs": 1000}, {"serverTimeMs": 1001}]))
        transport = Mock(publish=AsyncMock(side_effect=[BridgeError("network"), {}]))
        runner = BridgeRunner(reader, transport, "bridge", clock=lambda: 1002)
        runner.mapping = ClockMapping(10000, 20, 1000, "server")
        with self.assertRaises(BridgeError):
            await runner.step()
        await runner.step()
        self.assertEqual([call.args[0]["sequence"] for call in transport.publish.call_args_list], [1, 2])
        self.assertEqual([call.args[0]["capturedServerTimeMs"] for call in transport.publish.call_args_list], [11000, 11001])

    async def test_clock_error_refreshes_mapping_and_logs_no_response_body(self):
        stream = io.StringIO()
        logger = logging.getLogger("test.bridge.safe")
        handler = logging.StreamHandler(stream)
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        runner = BridgeRunner(Mock(), Mock(), "bridge", logger=logger)
        runner.mapping = ClockMapping(0, 20, 0, "old")
        runner.step = AsyncMock(side_effect=BridgeError("clock_stale"))
        runner.sleep = AsyncMock(side_effect=asyncio.CancelledError())
        try:
            with self.assertRaises(asyncio.CancelledError):
                await runner.run()
            self.assertIsNone(runner.mapping)
            self.assertEqual(runner.sleep.call_args.args, (1.0,))
            runner.step = AsyncMock(side_effect=RuntimeError("request header Bearer TOP-SECRET"))
            with self.assertRaises(asyncio.CancelledError):
                await runner.run()
            self.assertNotIn("TOP-SECRET", stream.getvalue())
            self.assertNotIn("Bearer", stream.getvalue())
        finally:
            logger.removeHandler(handler)

    async def test_auth_failure_stops_instead_of_retrying(self):
        runner = BridgeRunner(Mock(), Mock(), "bridge", sleep=AsyncMock())
        runner.step = AsyncMock(side_effect=BridgeError("auth"))
        with self.assertRaises(BridgeError) as result:
            await runner.run()
        self.assertEqual(result.exception.code, "auth")
        runner.sleep.assert_not_called()

    async def test_transport_preserves_prefix_auth_and_disables_redirects(self):
        response = Mock(status=200)
        response.content.read = AsyncMock(side_effect=[b'{"server', b'TimeMs":123}', b""])
        context = AsyncMock()
        context.__aenter__.return_value = response
        session = Mock(request=Mock(return_value=context))
        transport = HttpTransport(session, "https://example.com/ktv", "TOP-SECRET")
        result = await transport.clock()
        self.assertEqual(result, {"serverTimeMs": 123})
        args, kwargs = session.request.call_args
        self.assertEqual(args, ("GET", "https://example.com/ktv/api/clock"))
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer TOP-SECRET")

    async def test_transport_network_exception_is_sanitized(self):
        session = Mock(request=Mock(side_effect=aiohttp.ClientConnectionError("Bearer TOP-SECRET")))
        with self.assertRaises(BridgeError) as result:
            await HttpTransport(session, "https://example.com/ktv", "TOP-SECRET").clock()
        self.assertEqual(result.exception.code, "network")
        self.assertNotIn("TOP-SECRET", str(result.exception))

    async def test_conflict_code_is_allowlisted_without_server_message(self):
        response = Mock(status=409)
        response.content.read = AsyncMock(side_effect=[json.dumps({"code": "bridge_conflict", "message": "TOP-SECRET"}).encode(), b""])
        context = AsyncMock()
        context.__aenter__.return_value = response
        with self.assertRaises(BridgeError) as result:
            await HttpTransport(Mock(request=Mock(return_value=context)), "https://example.com", "token").publish({})
        self.assertEqual(result.exception.code, "bridge_conflict")
        self.assertNotIn("TOP-SECRET", str(result.exception))


if __name__ == "__main__":
    unittest.main()
