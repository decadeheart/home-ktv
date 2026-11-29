"""Room reactions only: no network, account verification or phone actions."""

import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from ktv_sync.interactions import InteractionHub
from ktv_sync.song_control import ControlError


ALICE = {"id": "alice", "name": "小明", "email": "alice@example.com"}
BOB = {"id": "bob", "name": "小明", "email": "bob@example.net"}


class Clock:
    def __init__(self):
        self.value = 100000.0

    def __call__(self):
        return self.value

    def advance(self, value):
        self.value += value


class InteractionTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.hub = InteractionHub("server-1", self.clock)

    def assertError(self, status, code, *args):
        with self.assertRaises(ControlError) as caught:
            self.hub.send(*args)
        self.assertEqual((caught.exception.status, caught.exception.code), (status, code))

    def actor(self, number):
        return {"id": "user-%s" % number, "name": "歌友", "email": "u%s@example.com" % number}

    def test_fixed_free_flower_and_minimal_public_identity(self):
        event = self.hub.send("flower", "ignored amount=999", "f1", ALICE)
        self.assertEqual(event["text"], "送出一朵鲜花")
        self.assertEqual(event["user"], {"name": "小明"})
        self.assertEqual(set(event), {"id", "seq", "kind", "text", "user", "createdAtMs", "expiresAtMs"})
        self.assertEqual(event["expiresAtMs"] - event["createdAtMs"], 15000)
        public = json.dumps(self.hub.snapshot())
        self.assertNotIn(ALICE["email"], public)
        self.assertNotIn('"alice"', public)
        self.assertNotIn("amount", public)

    def test_blessing_normalization_controls_and_unicode_length(self):
        first = self.hub.send("blessing", " \t祝\x00福\n大家\u202e  ", "b1", ALICE)
        self.assertEqual(first["text"], "祝福 大家")
        self.clock.advance(2000)
        self.assertEqual(self.hub.send("blessing", "好" * 60, "b2", ALICE)["text"], "好" * 60)
        self.clock.advance(2000)
        # Canonical normalization makes decomposed accents one code point.
        event = self.hub.send("blessing", "e\u0301" * 60, "b3", ALICE)
        self.assertEqual(len(event["text"]), 60)

    def test_invalid_content_and_request_ids_do_not_use_quota(self):
        for kind, message in [("blessing", ""), ("blessing", " \x00\u202e "),
                              ("blessing", "好" * 61), ("blessing", None),
                              ("blessing", 1), ("blessing", "x" * 4097),
                              ("unknown", "ok"), (None, "ok"), ([], "ok")]:
            self.assertError(400, "invalid_interaction", kind, message, "invalid", ALICE)
        for request in (None, "", "contains space", "a" * 129, [], True):
            self.assertError(400, "invalid_request", "flower", None, request, ALICE)
        self.assertEqual(self.hub.send("flower", None, "valid", ALICE)["seq"], 1)

    def test_requires_server_account_and_does_not_accept_body_identity(self):
        for actor in (None, {}, "alice", {"id": "alice", "name": "fake"},
                      dict(ALICE, id="bad id"), dict(ALICE, email="invalid"),
                      dict(ALICE, email="a @example.com"), {"actor": ALICE}):
            self.assertError(401, "login_required", "flower", None, "f1", actor)
        extra = dict(ALICE, verified=True, user={"name": "Impersonated"}, token="secret")
        event = self.hub.send("flower", {"actor": BOB}, "f1", extra)
        self.assertEqual(event["user"], {"name": ALICE["name"]})
        self.assertNotIn("secret", json.dumps(event))

    def test_email_names_are_hidden_and_control_characters_removed(self):
        for number, name in enumerate(("alice@example.com", "Alice <alice@example.com>",
                                      "ALICE＠EXAMPLE.COM", "\x00\u202e")):
            event = self.hub.send("flower", None, "f-%s" % number, dict(self.actor(number), name=name))
            self.assertEqual(event["user"], {"name": "歌友"})
        event = self.hub.send("flower", None, "clean", dict(BOB, name="  小\x00明\n 同学\u202e "))
        self.assertEqual(event["user"]["name"], "小明 同学")

    def test_user_rate_limit_boundary_and_invalid_attempt_no_consumption(self):
        self.hub.send("flower", None, "first", ALICE)
        self.clock.advance(1999)
        self.assertError(429, "rate_limited", "blessing", "好听", "next", ALICE)
        self.clock.advance(1)
        self.assertEqual(self.hub.send("blessing", "好听", "next", ALICE)["seq"], 2)
        self.assertEqual(self.hub.send("flower", None, "same-time-other", BOB)["seq"], 3)

    def test_room_sliding_window_and_rejected_request_retry(self):
        for i in range(10):
            self.hub.send("flower", None, "f", self.actor(i))
        self.assertError(429, "rate_limited", "flower", None, "retry", self.actor(10))
        self.clock.advance(4999)
        self.assertError(429, "rate_limited", "flower", None, "retry", self.actor(10))
        self.clock.advance(1)
        self.assertEqual(self.hub.send("flower", None, "retry", self.actor(10))["seq"], 11)

    def test_idempotency_is_per_account_and_duplicates_do_not_consume_rates(self):
        first = self.hub.send("blessing", "大家  开心", "same", ALICE)
        for unused in range(20):
            self.assertEqual(self.hub.send("blessing", " 大家\n开心 ", "same", ALICE), first)
        second = self.hub.send("blessing", "大家 开心", "same", BOB)
        self.assertEqual(second["seq"], 2)
        self.assertNotEqual(second["id"], first["id"])
        self.assertError(409, "request_conflict", "flower", None, "same", ALICE)
        self.assertError(409, "request_conflict", "blessing", "不同内容", "same", ALICE)
        self.assertEqual(len(self.hub.snapshot()["events"]), 2)

    def test_expired_retry_returns_original_without_rebroadcast_or_sequence_change(self):
        event = self.hub.send("flower", None, "same", ALICE)
        self.clock.advance(14999)
        self.assertEqual(len(self.hub.snapshot()["events"]), 1)
        self.clock.advance(1)
        self.assertEqual(self.hub.snapshot(), {"sessionId": "server-1", "latestSeq": 1, "events": []})
        self.assertEqual(self.hub.send("flower", None, "same", ALICE), event)
        self.assertEqual(self.hub.snapshot()["events"], [])
        self.assertEqual(self.hub.send("flower", None, "new", ALICE)["seq"], 2)

    def test_request_retention_expires_independently_after_ten_minutes(self):
        original = self.hub.send("flower", None, "same", ALICE)
        self.clock.advance(600000 - 1)
        self.assertEqual(self.hub.send("flower", None, "same", ALICE), original)
        self.clock.advance(1)
        new = self.hub.send("flower", None, "same", ALICE)
        self.assertEqual(new["seq"], 2)
        self.assertNotEqual(new["id"], original["id"])

    def test_memory_bounds_and_restart_are_explicit(self):
        # A higher test-only room ceiling exercises the independent event cap.
        self.hub.ROOM_LIMIT = 300
        for i in range(270):
            self.hub.send("flower", None, "f", self.actor(i))
        snapshot = self.hub.snapshot()
        self.assertEqual(len(snapshot["events"]), 64)
        self.assertEqual(snapshot["events"][0]["seq"], 207)
        self.assertEqual(snapshot["latestSeq"], 270)
        self.assertEqual(len(self.hub._requests), 256)
        restarted = InteractionHub("server-2", self.clock)
        self.assertEqual(restarted.snapshot(), {"sessionId": "server-2", "latestSeq": 0, "events": []})

    def test_returned_objects_cannot_mutate_shared_or_dedupe_state(self):
        original = self.hub.send("flower", None, "f", ALICE)
        original["user"]["name"] = "changed"
        snap = self.hub.snapshot()
        snap["events"][0]["text"] = "changed"
        self.assertEqual(self.hub.send("flower", None, "f", ALICE)["user"]["name"], "小明")
        self.assertEqual(self.hub.snapshot()["events"][0]["text"], "送出一朵鲜花")

    def test_concurrent_sends_have_unique_order_and_atomic_idempotency(self):
        barrier = threading.Barrier(10)

        def send(number):
            barrier.wait()
            return self.hub.send("flower", None, "f", self.actor(number))

        with ThreadPoolExecutor(max_workers=10) as pool:
            events = list(pool.map(send, range(10)))
        self.assertEqual(sorted(e["seq"] for e in events), list(range(1, 11)))
        self.assertEqual([e["seq"] for e in self.hub.snapshot()["events"]], list(range(1, 11)))
        self.assertEqual(len({e["id"] for e in events}), 10)
        self.clock.advance(5000)
        with ThreadPoolExecutor(max_workers=10) as pool:
            repeated = list(pool.map(lambda unused: self.hub.send("flower", None, "retry", ALICE), range(10)))
        self.assertEqual(len({e["id"] for e in repeated}), 1)
        self.assertEqual(self.hub.snapshot()["latestSeq"], 11)


if __name__ == "__main__":
    unittest.main()
