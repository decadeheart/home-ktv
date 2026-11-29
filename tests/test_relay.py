import copy
import unittest

from ktv_sync.relay import RelayError, RelayReceiver


def payload(now=10000, sequence=1, bridge="mac-00000001"):
    return {
        "schemaVersion": 1, "bridgeId": bridge, "sequence": sequence,
        "serverSessionId": "server-session-one", "capturedServerTimeMs": now - 100,
        "sampleAgeMs": 30, "clockRttMs": 80, "clockAgeMs": 1000,
        "sample": {
            "trackKey": "com.netease.cloudmusic:meta:original", "title": "原创演示",
            "artist": "测试歌手", "album": None, "durationMs": 90000,
            "state": "PLAYING", "active": True, "speed": 1,
            "estimatedPositionMs": 12345, "rawPositionMs": 12000,
            "rawUpdatedMs": 2306929381, "sampleRttMs": 120,
            "syncStatus": "estimated", "serverTimeMs": 987654321,
            "serial": "192.168.1.20:5555", "deviceIdentity": "hardware-serial",
            "deviceTimeMs": 2306929726, "rawDump": "private debugging data",
        },
    }


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.receiver = RelayReceiver()
        self.session = "server-session-one"

    def assert_rejected(self, data, code, status=400, now=10000):
        with self.assertRaises(RelayError) as result:
            self.receiver.accept(data, now, self.session)
        self.assertEqual(result.exception.status, status)
        self.assertEqual(result.exception.code, code)

    def test_maps_only_explicit_server_clock_and_strips_private_fields(self):
        value = self.receiver.accept(payload(), 10000, self.session)
        self.assertEqual(value["serverTimeMs"], 9900)
        self.assertEqual(value["estimatedPositionMs"], 12345)
        self.assertEqual(value["serial"], "本地采集端")
        for private in ("deviceIdentity", "deviceTimeMs", "rawDump", "bridgeId"):
            self.assertNotIn(private, value)
        self.assertEqual(self.receiver.last_received_ms, 10000)

    def test_media_session_binding_is_preserved_and_bounded(self):
        data = payload()
        data["sample"]["sessionId"] = "com.netease.cloudmusic/MediaSession (userId=0)"
        value = self.receiver.accept(data, 10000, self.session)
        self.assertEqual(value["sessionId"], data["sample"]["sessionId"])
        for invalid in (True, {}, "x" * 513, "bad\x00session"):
            data["sample"]["sessionId"] = invalid
            self.assert_rejected(data, "invalid_payload")

    def test_input_is_not_mutated(self):
        data = payload()
        original = copy.deepcopy(data)
        self.receiver.accept(data, 10000, self.session)
        self.assertEqual(data, original)

    def test_rejects_missing_or_boolean_protocol_version(self):
        for version in (None, True, 2, "1"):
            data = payload()
            data["schemaVersion"] = version
            self.assert_rejected(data, "invalid_payload")

    def test_old_server_session_requires_clock_resync(self):
        data = payload()
        data["serverSessionId"] = "server-before-restart"
        self.assert_rejected(data, "clock_stale", 409)

    def test_rejects_stale_clock_and_excessive_rtt(self):
        for field, value in (("clockAgeMs", 45001), ("clockRttMs", 2001)):
            data = payload()
            data[field] = value
            self.assert_rejected(data, "clock_stale", 409)

    def test_age_and_future_are_checked_in_server_clock(self):
        for captured, local_age in ((6999, 10), (10251, 10), (9900, 3001)):
            data = payload()
            data.update(capturedServerTimeMs=captured, sampleAgeMs=local_age)
            self.assert_rejected(data, "stale_sample", 409)

    def test_rejects_nan_infinity_boolean_and_negative_ages(self):
        for field, value in (("clockRttMs", float("nan")), ("sampleAgeMs", float("inf")),
                             ("clockAgeMs", True), ("sampleAgeMs", -1),
                             ("clockAgeMs", 10 ** 1000)):
            data = payload()
            data[field] = value
            self.assert_rejected(data, "invalid_payload")

    def test_valid_active_source_retains_lease(self):
        self.receiver.accept(payload(), 10000, self.session)
        self.assert_rejected(payload(11000, bridge="mac-00000002"), "bridge_conflict", 409, now=11000)
        self.assertEqual(self.receiver.active_bridge_id, "mac-00000001")
        self.assertEqual(self.receiver.last_received_ms, 10000)

    def test_duplicate_or_out_of_order_does_not_renew_lease(self):
        self.receiver.accept(payload(sequence=10), 10000, self.session)
        for seq in (10, 9):
            self.assert_rejected(payload(11000, sequence=seq), "sequence_conflict", 409, now=11000)
        self.assertEqual(self.receiver.last_received_ms, 10000)

    def test_old_capture_cannot_replace_newer_capture_even_with_new_sequence(self):
        self.receiver.accept(payload(), 10000, self.session)
        data = payload(sequence=2)
        data["capturedServerTimeMs"] = 9800
        self.assert_rejected(data, "stale_sample", 409, now=10500)

    def test_expired_lease_allows_new_source_with_fresh_sample(self):
        self.receiver.accept(payload(), 10000, self.session)
        value = self.receiver.accept(payload(15000, bridge="mac-00000002"), 15000, self.session)
        self.assertEqual(value["serverTimeMs"], 14900)
        self.assertEqual(self.receiver.active_bridge_id, "mac-00000002")

    def test_restarted_same_source_can_reset_sequence_after_lease(self):
        self.receiver.accept(payload(sequence=100), 10000, self.session)
        self.receiver.accept(payload(15000, sequence=1), 15000, self.session)
        self.assertEqual(self.receiver.last_sequence, 1)
        self.assert_rejected(payload(sequence=101), "stale_sample", 409, now=15001)

    def test_invalid_source_does_not_claim_or_extend_lease(self):
        data = payload()
        data["sample"]["state"] = "HACKED"
        self.assert_rejected(data, "invalid_payload")
        self.assertIsNone(self.receiver.active_bridge_id)
        self.receiver.accept(payload(), 10000, self.session)
        data = payload(14000, 2)
        data["sample"]["speed"] = float("inf")
        self.assert_rejected(data, "invalid_payload", now=14000)
        self.assertEqual(self.receiver.last_received_ms, 10000)

    def test_unavailable_sample_cannot_extrapolate(self):
        data = payload()
        data["sample"].update(syncStatus="unavailable", speed=None)
        value = self.receiver.accept(data, 10000, self.session)
        self.assertIsNone(value["estimatedPositionMs"])
        self.assertEqual(value["speed"], 0)

    def test_state_position_duration_and_speed_must_be_consistent(self):
        cases = ({"estimatedPositionMs": None}, {"active": False}, {"speed": 0},
                 {"durationMs": 100}, {"sampleRttMs": 2001}, {"state": "UNKNOWN"})
        for updates in cases:
            data = payload()
            data["sample"].update(updates)
            self.assert_rejected(data, "invalid_payload")

    def test_metadata_lengths_and_types_are_bounded(self):
        for field, value in (("title", "x" * 513), ("artist", ["name"]), ("trackKey", "a\x00b")):
            data = payload()
            data["sample"][field] = value
            self.assert_rejected(data, "invalid_payload")

    def test_new_server_session_clears_previous_lease(self):
        self.receiver.accept(payload(sequence=100), 10000, self.session)
        data = payload(11000, bridge="mac-00000002")
        data["serverSessionId"] = "new-session"
        self.receiver.accept(data, 11000, "new-session")
        self.assertEqual(self.receiver.active_bridge_id, "mac-00000002")


if __name__ == "__main__":
    unittest.main()
