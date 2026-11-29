"""Persistent approvals, authorization and quotas; no broadcasts or phone work."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from ktv_sync.gift_requests import GiftRequests
from ktv_sync.song_control import ControlError


NOW = 1793635200000
ADMIN = {"id": "admin-user", "name": "管理员", "email": "admin@example.com"}
ALICE = {"id": "alice", "name": "小明", "email": "alice@example.com"}
BOB = {"id": "bob", "name": "小明", "email": "bob@example.net"}


class GiftRequestsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.now = NOW
        self.gifts = GiftRequests(self.directory.name, ADMIN["email"], clock=lambda: self.now)
        self.addCleanup(lambda: self.gifts.close())

    def error(self, status, code, method, *args, **kwargs):
        with self.assertRaises(ControlError) as caught:
            method(*args, **kwargs)
        self.assertEqual((caught.exception.status, caught.exception.code), (status, code))
        return caught.exception

    def actor(self, number):
        return {"id": "user-%d" % number, "name": "歌友", "email": "u%d@example.com" % number}

    def restart(self, admin_email=ADMIN["email"]):
        self.gifts.close()
        self.gifts = GiftRequests(self.directory.name, admin_email, clock=lambda: self.now)

    def test_submit_fixed_conditions_and_minimal_private_record(self):
        rocket = self.gifts.submit("rocket", "request-1", ALICE)
        carnival = self.gifts.submit("carnival", "request-1", BOB)
        self.assertEqual((rocket["cups"], carnival["cups"]), (1, 3))
        self.assertEqual(rocket["status"], "pending")
        self.assertEqual(rocket["user"], {"id": "alice", "name": "小明"})
        self.assertEqual(rocket["createdAtMs"], NOW)
        self.assertEqual(rocket["updatedAtMs"], NOW)
        self.assertEqual(set(rocket), {"id", "kind", "cups", "status", "createdAtMs", "updatedAtMs", "user"})
        self.assertNotIn("email", json.dumps(rocket))
        self.assertEqual(os.stat(self.gifts.database_path).st_mode & 0o777, 0o600)

    def test_admin_is_exact_casefold_configured_email_only(self):
        self.assertTrue(self.gifts.is_admin(ADMIN))
        self.assertTrue(self.gifts.is_admin(dict(ADMIN, email="ADMIN@EXAMPLE.COM")))
        for actor in (ALICE, dict(ALICE, isAdmin=True, admin=True), dict(ADMIN, email="ad.min@example.com"),
                      dict(ADMIN, email="admin+gift@example.com"), dict(ADMIN, email="admin@sub.example.com"),
                      dict(ADMIN, email=" admin@example.com"), dict(ADMIN, email="admin＠example.com"),
                      {"actor": ADMIN}, None, {}, {"email": ADMIN["email"]}):
            self.assertFalse(self.gifts.is_admin(actor), actor)

    def test_unconfigured_mode_fails_closed_without_exposing_email(self):
        self.restart(None)
        self.assertFalse(self.gifts.configured)
        self.assertFalse(self.gifts.is_admin(ADMIN))
        self.error(503, "gifts_unavailable", self.gifts.submit, "rocket", "new", ALICE)
        self.error(503, "gifts_unavailable", self.gifts.decide, "a" * 32, "approved", ADMIN)
        self.assertEqual(self.gifts.list_for(ALICE), {"items": [], "total": 0, "pendingCount": 0, "isAdmin": False})

    def test_invalid_config_is_rejected_without_putting_email_in_error(self):
        for email in (True, [], "not-an-email", "a b@example.com", "@example.com", "a@"):
            with self.assertRaises(ValueError) as caught:
                GiftRequests(self.directory.name, email)
            self.assertNotIn(str(email), str(caught.exception))

    def test_server_account_required_and_body_identity_flags_are_ignored(self):
        for actor in (None, {}, {"actor": ADMIN}, {"user": ADMIN}, {"id": "alice", "name": "x"},
                      dict(ALICE, id="bad id"), dict(ALICE, email="invalid")):
            self.error(401, "login_required", self.gifts.submit, "rocket", "bad", actor)
        fake = dict(ALICE, user=ADMIN, isAdmin=True, verified=True, cups=0)
        row = self.gifts.submit("rocket", "safe", fake)
        self.assertEqual(row["user"]["id"], "alice")
        self.assertEqual(row["cups"], 1)
        self.error(403, "admin_required", self.gifts.decide, row["id"], "approved", fake)

    def test_invalid_kind_request_and_decision_inputs_do_not_consume_quota(self):
        for kind in (None, [], {}, True, "flower", "Rocket", "carnival;DELETE"):
            self.error(400, "invalid_gift", self.gifts.submit, kind, "valid", ALICE)
        for identifier in (None, [], {}, True, "", "contains space", "a" * 129):
            self.error(400, "invalid_request", self.gifts.submit, "rocket", identifier, ALICE)
        row = self.gifts.submit("rocket", "valid", ALICE)
        for decision in (None, [], True, "approve", "pending", "cancelled", "APPROVED"):
            self.error(400, "invalid_decision", self.gifts.decide, row["id"], decision, ADMIN)
        for identifier in (None, [], True, "", "a" * 31, "' OR 1=1--", "g" * 32):
            self.error(400, "invalid_gift_request", self.gifts.decide, identifier, "approved", ADMIN)
        self.error(404, "gift_not_found", self.gifts.decide, "f" * 32, "approved", ADMIN)
        self.assertEqual(self.gifts.list_for(ALICE)["pendingCount"], 1)

    def test_submit_idempotency_is_account_scoped_and_survives_decision_restart(self):
        original = self.gifts.submit("rocket", "same", ALICE)
        self.assertEqual(self.gifts.submit("rocket", "same", dict(ALICE, name="changed")), original)
        self.error(409, "request_conflict", self.gifts.submit, "carnival", "same", ALICE)
        other = self.gifts.submit("carnival", "same", BOB)
        self.assertNotEqual(other["id"], original["id"])
        self.gifts.decide(original["id"], "approved", ADMIN)
        self.restart()
        retry = self.gifts.submit("rocket", "same", ALICE)
        self.assertEqual(retry["id"], original["id"])
        self.assertEqual(retry["status"], "approved")
        self.assertEqual(self.gifts.list_for(ADMIN)["total"], 2)
        self.error(409, "request_conflict", self.gifts.submit, "carnival", "same", ALICE)

    def test_only_one_pending_request_per_user_without_limit_on_other_users(self):
        self.gifts.submit("rocket", "first", ALICE)
        self.now += 100000
        self.error(409, "gift_pending", self.gifts.submit, "carnival", "second", ALICE)
        self.gifts.submit("carnival", "first", BOB)
        self.assertEqual(self.gifts.list_for(ADMIN)["pendingCount"], 2)

    def test_thirty_second_limit_persists_after_rejection_restart_and_clock_rollback(self):
        row = self.gifts.submit("rocket", "first", ALICE)
        self.gifts.decide(row["id"], "rejected", ADMIN)
        self.restart()
        self.now -= 1
        self.error(429, "rate_limited", self.gifts.submit, "rocket", "next", ALICE)
        self.now = NOW + 29999
        self.error(429, "rate_limited", self.gifts.submit, "rocket", "next", ALICE)
        self.now += 1
        self.assertEqual(self.gifts.submit("rocket", "next", ALICE)["status"], "pending")

    def test_room_pending_limit_recovers_when_one_request_is_reviewed(self):
        rows = [self.gifts.submit("rocket", "request", self.actor(index)) for index in range(100)]
        self.error(429, "gift_queue_full", self.gifts.submit, "carnival", "retry", self.actor(100))
        self.assertEqual(self.gifts.submit("rocket", "request", self.actor(0)), rows[0])
        self.gifts.decide(rows[0]["id"], "rejected", ADMIN)
        self.gifts.submit("carnival", "retry", self.actor(100))
        self.assertEqual(self.gifts.list_for(ADMIN)["pendingCount"], 100)

    def test_storage_bound_does_not_delete_idempotency_or_block_review(self):
        self.gifts.MAX_RECORDS = 2
        first = self.gifts.submit("rocket", "first", ALICE)
        self.gifts.submit("carnival", "second", BOB)
        self.error(503, "gift_storage_full", self.gifts.submit, "rocket", "third", ADMIN)
        self.assertEqual(self.gifts.submit("rocket", "first", ALICE), first)
        row, changed = self.gifts.decide(first["id"], "approved", ADMIN)
        self.assertTrue(changed)
        self.assertEqual(row["status"], "approved")

    def test_users_only_see_own_requests_and_admin_sees_pending_before_recent_decisions(self):
        alice = self.gifts.submit("rocket", "first", ALICE)
        bob = self.gifts.submit("carnival", "first", BOB)
        self.now += 1000
        self.gifts.decide(alice["id"], "approved", ADMIN)
        mine = self.gifts.list_for(ALICE)
        self.assertEqual([row["id"] for row in mine["items"]], [alice["id"]])
        self.assertEqual((mine["total"], mine["pendingCount"], mine["isAdmin"]), (1, 0, False))
        all_rows = self.gifts.list_for(ADMIN)
        self.assertEqual([row["id"] for row in all_rows["items"]], [bob["id"], alice["id"]])
        self.assertEqual((all_rows["total"], all_rows["pendingCount"], all_rows["isAdmin"]), (2, 1, True))
        self.assertEqual(len(self.gifts.list_for(ADMIN, limit=1)["items"]), 1)
        for limit in (0, -1, 101, 1.5, True, "40", None):
            self.error(400, "invalid_limit", self.gifts.list_for, ADMIN, limit)

    def test_approval_is_persistent_and_changed_true_only_once(self):
        pending = self.gifts.submit("rocket", "first", ALICE)
        self.now += 1234
        approved, changed = self.gifts.decide(pending["id"], "approved", ADMIN)
        self.assertTrue(changed)
        self.assertEqual(approved["updatedAtMs"], NOW + 1234)
        self.assertEqual(self.gifts.decide(pending["id"], "approved", ADMIN), (approved, False))
        self.error(409, "gift_decision_conflict", self.gifts.decide, pending["id"], "rejected", ADMIN)
        self.restart()
        self.assertEqual(self.gifts.decide(pending["id"], "approved", ADMIN), (approved, False))
        self.assertEqual(self.gifts._db.execute("SELECT reviewer_id FROM gift_requests").fetchone()[0], ADMIN["id"])
        # A failed/missing transient broadcast has no durable resend mechanism.
        self.assertNotIn("event", approved)

    def test_rejection_is_terminal_and_admin_may_review_own_request(self):
        pending = self.gifts.submit("carnival", "self", ADMIN)
        rejected, changed = self.gifts.decide(pending["id"], "rejected", ADMIN)
        self.assertTrue(changed)
        self.assertEqual(self.gifts.decide(pending["id"], "rejected", ADMIN), (rejected, False))
        self.error(409, "gift_decision_conflict", self.gifts.decide, pending["id"], "approved", ADMIN)
        self.now += 30000
        next_row = self.gifts.submit("rocket", "self-next", ADMIN)
        self.assertTrue(self.gifts.decide(next_row["id"], "approved", ADMIN)[1])

    def test_admin_email_change_does_not_grant_old_actor_cached_privileges(self):
        pending = self.gifts.submit("rocket", "first", ALICE)
        self.restart(BOB["email"])
        self.assertFalse(self.gifts.is_admin(ADMIN))
        self.assertTrue(self.gifts.is_admin(BOB))
        self.error(403, "admin_required", self.gifts.decide, pending["id"], "approved", ADMIN)
        self.assertTrue(self.gifts.decide(pending["id"], "approved", BOB)[1])

    def test_email_and_body_secrets_are_not_stored_or_returned(self):
        actor = dict(ALICE, name="Alice <alice@example.com>", token="private-token", requestedBy=BOB)
        pending = self.gifts.submit("rocket", "request-plain-id", actor)
        approved, unused = self.gifts.decide(pending["id"], "approved", ADMIN)
        self.assertEqual(approved["user"]["name"], "歌友")
        public = json.dumps(self.gifts.list_for(ADMIN))
        self.assertNotIn("reviewer_id", public)
        for text in (ALICE["email"], ADMIN["email"], "private-token", "request-plain-id"):
            self.assertNotIn(text, public)
            self.assertFalse(text.encode() in self.gifts.database_path.read_bytes())

    def test_return_values_cannot_change_persistent_state(self):
        first = self.gifts.submit("rocket", "first", ALICE)
        identifier = first["id"]
        first["user"]["name"] = "forged"
        first["status"] = "approved"
        listing = self.gifts.list_for(ALICE)
        self.assertEqual(listing["items"][0]["status"], "pending")
        self.assertEqual(listing["items"][0]["user"]["name"], "小明")
        listing["items"].clear()
        self.assertEqual(self.gifts.list_for(ALICE)["items"][0]["id"], identifier)

    def test_submit_storage_failure_rolls_back_and_same_request_retries(self):
        self.gifts._db.execute("""CREATE TRIGGER fail_insert BEFORE INSERT ON gift_requests
            BEGIN SELECT RAISE(ABORT, 'disk failure'); END""")
        with self.assertRaises(sqlite3.Error):
            self.gifts.submit("rocket", "retry", ALICE)
        self.assertEqual(self.gifts.list_for(ADMIN)["total"], 0)
        self.gifts._db.execute("DROP TRIGGER fail_insert")
        self.assertEqual(self.gifts.submit("rocket", "retry", ALICE)["status"], "pending")

    def test_approval_storage_failure_never_returns_changed_or_leaves_partial_review(self):
        pending = self.gifts.submit("rocket", "first", ALICE)
        self.gifts._db.execute("""CREATE TRIGGER fail_update BEFORE UPDATE ON gift_requests
            BEGIN SELECT RAISE(ABORT, 'disk failure'); END""")
        with self.assertRaises(sqlite3.Error):
            self.gifts.decide(pending["id"], "approved", ADMIN)
        self.assertEqual(self.gifts.list_for(ALICE)["items"], [pending])
        self.assertIsNone(self.gifts._db.execute("SELECT reviewer_id FROM gift_requests").fetchone()[0])
        self.gifts._db.execute("DROP TRIGGER fail_update")
        self.assertTrue(self.gifts.decide(pending["id"], "approved", ADMIN)[1])

    def test_failed_commit_rolls_back_approval_before_returning_changed(self):
        pending = self.gifts.submit("rocket", "first", ALICE)

        def authorize(action, arg1, arg2, database, source):
            if action == sqlite3.SQLITE_TRANSACTION and arg1 == "COMMIT":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.gifts._db.set_authorizer(authorize)
        try:
            with self.assertRaises(sqlite3.Error):
                self.gifts.decide(pending["id"], "approved", ADMIN)
        finally:
            # Clearing with None is only supported reliably by Python 3.11+.
            self.gifts._db.set_authorizer(lambda *args: sqlite3.SQLITE_OK)
        self.assertEqual(self.gifts.list_for(ALICE)["items"], [pending])
        self.assertTrue(self.gifts.decide(pending["id"], "approved", ADMIN)[1])

    def test_concurrent_same_submit_and_approval_each_create_one_result(self):
        barrier = threading.Barrier(8)

        def submit(unused):
            barrier.wait()
            return self.gifts.submit("rocket", "same", ALICE)

        with ThreadPoolExecutor(max_workers=8) as executor:
            rows = list(executor.map(submit, range(8)))
        self.assertEqual(len({row["id"] for row in rows}), 1)
        self.assertEqual(self.gifts.list_for(ADMIN)["total"], 1)
        identifier = rows[0]["id"]
        barrier = threading.Barrier(8)

        def approve(unused):
            barrier.wait()
            return self.gifts.decide(identifier, "approved", ADMIN)

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(approve, range(8)))
        self.assertEqual(sum(changed for row, changed in results), 1)

    def test_separate_connections_atomically_enforce_pending_quota_and_approvals(self):
        other = GiftRequests(self.directory.name, ADMIN["email"], clock=lambda: self.now)
        self.addCleanup(other.close)
        barrier = threading.Barrier(2)

        def submit(pair):
            manager, request = pair
            barrier.wait()
            try:
                return manager.submit("rocket", request, ALICE)
            except ControlError as error:
                return error.code

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(submit, [(self.gifts, "one"), (other, "two")]))
        self.assertEqual(sum(isinstance(row, dict) for row in results), 1)
        self.assertIn("gift_pending", results)
        identifier = next(row["id"] for row in results if isinstance(row, dict))
        barrier = threading.Barrier(2)

        def approve(manager):
            barrier.wait()
            return manager.decide(identifier, "approved", ADMIN)

        with ThreadPoolExecutor(max_workers=2) as executor:
            decisions = list(executor.map(approve, [self.gifts, other]))
        self.assertEqual(sum(changed for row, changed in decisions), 1)

    def test_concurrent_opposite_decisions_cannot_reverse_first_result(self):
        pending = self.gifts.submit("rocket", "first", ALICE)
        barrier = threading.Barrier(2)

        def decide(decision):
            barrier.wait()
            try:
                return self.gifts.decide(pending["id"], decision, ADMIN)
            except ControlError as error:
                return error.code

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(decide, ["approved", "rejected"]))
        self.assertEqual(sum(isinstance(row, tuple) and row[1] for row in results), 1)
        self.assertIn("gift_decision_conflict", results)

    def test_invalid_clock_does_not_consume_request_or_pending_capacity(self):
        for value in (None, True, -1, float("nan"), float("inf"), 10 ** 400):
            self.now = value
            with self.assertRaises(ValueError):
                self.gifts.submit("rocket", "first", ALICE)
        self.now = NOW
        self.assertEqual(self.gifts.submit("rocket", "first", ALICE)["status"], "pending")

    def test_constructor_closes_connection_if_pragma_or_schema_initialization_fails(self):
        for failing_method in ("execute", "executescript"):
            connection = MagicMock()
            getattr(connection, failing_method).side_effect = sqlite3.OperationalError("disk unavailable")
            with patch("ktv_sync.gift_requests.sqlite3.connect", return_value=connection):
                with self.assertRaises(sqlite3.Error):
                    GiftRequests(self.directory.name, ADMIN["email"])
            connection.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
