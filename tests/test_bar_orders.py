"""Order privacy, durable request identity, bounded inputs and state transitions."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import sqlite3
import tempfile
import unittest

import ktv_sync.bar_orders as _bar_orders
_bar_orders.BAR_ADMIN_EMAIL = "owner@example.com"  # 测试用的吧台管理员，正式运行时来自 KTV_BAR_ADMIN_EMAIL
from ktv_sync.bar_orders import BarOrders, BAR_ADMIN_EMAIL, is_bar_admin, load_menu
from ktv_sync.song_control import ControlError

MENU = {"drinks": [{"id": "gin-tonic", "name": "金汤力"}, {"id": "mojito", "name": "莫吉托"}]}
ALICE = {"id": "alice", "name": "歌友甲", "email": "alice@example.com"}
BOB = {"id": "bob", "name": "歌友乙", "email": "bob@example.com"}
ADMIN = {"id": "admin", "name": "主人", "email": BAR_ADMIN_EMAIL}
ITEMS = [{"drinkId": "gin-tonic", "quantity": 1}]


class BarOrdersTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = 1795000000000
        self.orders = BarOrders(self.temp.name, MENU, clock=lambda: self.now)
        self.addCleanup(lambda: self.orders.close())

    def error(self, status, code, method, *args, **kwargs):
        with self.assertRaises(ControlError) as caught:
            method(*args, **kwargs)
        self.assertEqual((caught.exception.status, caught.exception.code), (status, code))

    def submit(self, actor=ALICE, key="request-1", items=None, note=""):
        return self.orders.submit(ITEMS if items is None else items, note, key, actor)

    def test_actual_menu_is_canonical_and_contains_no_prices(self):
        menu = load_menu()
        self.assertEqual(len(menu["drinks"]), 18)
        self.assertEqual(len({item["id"] for item in menu["drinks"]}), 18)
        self.assertNotIn("price", json.dumps(menu).lower())

    def test_submit_uses_server_names_and_private_minimal_actor(self):
        row, changed = self.submit(items=[dict(ITEMS[0], name="伪造", price=1, status="completed")])
        self.assertTrue(changed)
        self.assertEqual(row["items"], [{"drinkId": "gin-tonic", "quantity": 1, "name": "金汤力"}])
        self.assertEqual(row["user"], {"id": "alice", "name": "歌友甲"})
        self.assertEqual((row["status"], row["version"]), ("pending", 1))
        self.assertEqual(row["createdAtMs"], self.now)
        self.assertNotIn("email", json.dumps(row))
        self.assertEqual(os.stat(self.orders.database_path).st_mode & 0o777, 0o600)

    def test_only_exact_verified_actor_email_grants_admin(self):
        self.assertTrue(is_bar_admin(ADMIN))
        self.assertTrue(is_bar_admin(dict(ADMIN, email=BAR_ADMIN_EMAIL.upper())))
        for actor in (None, {}, ALICE, dict(ALICE, isAdmin=True), dict(ADMIN, email="owner+bar@example.com"),
                      dict(ADMIN, email="ow.ner@example.com"), {"email": BAR_ADMIN_EMAIL},
                      dict(ADMIN, email=" " + BAR_ADMIN_EMAIL)):
            self.assertFalse(is_bar_admin(actor))
        self.error(403, "bar_admin_required", self.orders.list_admin, ALICE)

    def test_missing_actor_and_invalid_request_keys_fail(self):
        for actor in (None, {}, {"id": "alice"}, {"id": "not valid", "email": "x@example.com"}):
            self.error(401, "login_required", self.submit, actor)
        for key in (None, "", True, [], "a b", "x" * 129):
            self.error(400, "invalid_request", self.submit, key=key)

    def test_quantities_ids_note_and_shape_are_bounded(self):
        bad = ([], None, {}, [None], [{"drinkId": "unknown", "quantity": 1}], ITEMS * 2,
               [{"drinkId": "gin-tonic", "quantity": q} for q in []])
        for items in bad:
            self.error(400, "invalid_order", self.orders.submit, items, "", "key", ALICE)
        for quantity in (0, 7, -1, True, 1.5, "1", None):
            self.error(400, "invalid_order", self.submit, items=[{"drinkId": "gin-tonic", "quantity": quantity}])
        for note in ([], {}, 4, "x" * 161):
            self.error(400, "invalid_note", self.submit, note=note)
        row, _ = self.submit(items=[{"drinkId": "gin-tonic", "quantity": 6}, {"drinkId": "mojito", "quantity": 6}])
        self.assertEqual(sum(i["quantity"] for i in row["items"]), 12)

    def test_retry_is_durable_and_payload_change_conflicts(self):
        first, _ = self.submit(note="少冰")
        repeated, changed = self.submit(note=" 少冰 ")
        self.assertFalse(changed)
        self.assertEqual(repeated, first)
        self.error(409, "request_conflict", self.submit, note="不要冰")
        self.orders.close()
        self.orders = BarOrders(self.temp.name, MENU, clock=lambda: self.now)
        again, changed = self.submit(note="少冰")
        self.assertFalse(changed)
        self.assertEqual(again, first)

    def test_payload_order_is_not_an_identity_difference(self):
        items = [{"drinkId": "mojito", "quantity": 2}, ITEMS[0]]
        first, _ = self.submit(items=items)
        again, changed = self.submit(items=list(reversed(items)))
        self.assertFalse(changed)
        self.assertEqual(again, first)

    def test_shared_request_key_is_scoped_to_account_and_lists_are_private(self):
        a, _ = self.submit()
        b, _ = self.submit(BOB)
        self.assertNotEqual(a["id"], b["id"])
        self.assertEqual([o["id"] for o in self.orders.list_for(ALICE)["orders"]], [a["id"]])
        self.assertNotIn(b["id"], json.dumps(self.orders.list_for(ALICE)))
        result = self.orders.list_admin(ADMIN)
        self.assertEqual(result["counts"]["active"], 2)
        self.assertNotIn(BAR_ADMIN_EMAIL, json.dumps(result))
        self.assertNotIn(ALICE["email"], json.dumps(result))

    def test_limits_do_not_block_known_retries(self):
        first, _ = self.submit()
        self.error(429, "order_rate_limited", self.submit, key="new")
        for index in (2, 3):
            self.now += 30000
            self.submit(key=str(index))
        self.now += 30000
        self.error(429, "too_many_orders", self.submit, key="four")
        again, changed = self.submit()
        self.assertFalse(changed)
        self.assertEqual(again["id"], first["id"])

    def test_total_capacity_and_room_active_limit(self):
        self.orders.MAX_ACTIVE = 1
        self.submit()
        self.error(429, "bar_busy", self.submit, BOB)
        self.orders.MAX_ACTIVE = 100
        self.orders.MAX_RECORDS = 1
        self.error(503, "bar_capacity", self.submit, BOB)

    def test_cancellation_requires_owner_pending_and_version(self):
        row, _ = self.submit()
        self.error(404, "order_not_found", self.orders.cancel, row["id"], 1, BOB)
        self.error(409, "order_version_conflict", self.orders.cancel, row["id"], 2, ALICE)
        cancelled, changed = self.orders.cancel(row["id"], 1, ALICE)
        self.assertTrue(changed)
        self.assertEqual((cancelled["status"], cancelled["version"]), ("cancelled", 2))
        again, changed = self.orders.cancel(row["id"], 1, ALICE)
        self.assertFalse(changed)
        self.assertEqual(again, cancelled)
        self.error(409, "order_status_conflict", self.orders.update, row["id"], "preparing", 2, ADMIN)

    def test_preparing_order_can_only_be_cancelled_by_admin(self):
        row, _ = self.submit()
        self.orders.update(row["id"], "preparing", 1, ADMIN)
        self.error(409, "order_status_conflict", self.orders.cancel, row["id"], 2, ALICE)
        done, changed = self.orders.update(row["id"], "cancelled", 2, ADMIN)
        self.assertTrue(changed)
        self.assertEqual(done["status"], "cancelled")

    def test_admin_status_versions_idempotency_and_terminal_lock(self):
        row, _ = self.submit()
        self.error(403, "bar_admin_required", self.orders.update, row["id"], "completed", 1, ALICE)
        first, _ = self.orders.update(row["id"], "preparing", 1, ADMIN)
        self.error(409, "order_version_conflict", self.orders.update, row["id"], "completed", 1, ADMIN)
        second, changed = self.orders.update(row["id"], "completed", 2, ADMIN)
        self.assertTrue(changed)
        self.assertEqual(second["version"], 3)
        same, changed = self.orders.update(row["id"], "completed", 2, ADMIN)
        self.assertFalse(changed)
        self.assertEqual(same, second)
        self.error(409, "order_status_conflict", self.orders.update, row["id"], "cancelled", 3, ADMIN)
        for version in (None, True, 0, 1.5, "1"):
            self.error(400, "invalid_version", self.orders.update, row["id"], "completed", version, ADMIN)
        self.error(400, "invalid_status", self.orders.update, row["id"], "pending", 3, ADMIN)

    def test_list_filters_counts_and_bounded_paging(self):
        a, _ = self.submit()
        b, _ = self.submit(BOB)
        self.orders.update(a["id"], "completed", 1, ADMIN)
        result = self.orders.list_admin(ADMIN, "all", limit=1)
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["nextOffset"], 1)
        self.assertEqual(result["counts"], {"pending": 1, "preparing": 0, "completed": 1,
                                           "cancelled": 0, "active": 1, "total": 2})
        self.assertEqual(self.orders.list_admin(ADMIN)["orders"][0]["id"], b["id"])
        self.assertEqual(len(self.orders.list_admin(ADMIN, "completed")["orders"]), 1)
        for limit, offset in ((0, 0), (101, 0), (True, 0), (2, -1), (1, 100001)):
            self.error(400, "invalid_page", self.orders.list_for, ALICE, limit, offset)
        self.error(400, "invalid_status", self.orders.list_admin, ADMIN, "garbage")

    def test_concurrent_identical_submits_commit_one_order_across_connections(self):
        other = BarOrders(self.temp.name, MENU, clock=lambda: self.now)
        self.addCleanup(other.close)
        def submit(index):
            store = self.orders if index % 2 else other
            return store.submit(ITEMS, "", "same", ALICE)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(submit, range(8)))
        self.assertEqual(sum(changed for _, changed in results), 1)
        self.assertEqual(len({row["id"] for row, _ in results}), 1)
        self.assertEqual(self.orders.list_for(ALICE)["total"], 1)

    def test_simultaneous_status_updates_have_one_winner(self):
        row, _ = self.submit()
        def change(index):
            try:
                return self.orders.update(row["id"], ("preparing", "completed")[index], 1, ADMIN)[0]["status"]
            except ControlError as error:
                return error.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(change, range(2)))
        self.assertEqual(result.count("order_version_conflict"), 1)

    def test_failed_commit_rolls_back_and_cannot_leak_into_next_request(self):
        connection = self.orders._db

        class FailCommitOnce:
            failed = False

            def __getattr__(self, name):
                return getattr(connection, name)

            def commit(self):
                if not self.failed:
                    self.failed = True
                    raise sqlite3.OperationalError("disk full")
                return connection.commit()

        self.orders._db = FailCommitOnce()
        with self.assertRaises(sqlite3.OperationalError):
            self.submit()
        self.assertEqual(self.orders.list_for(ALICE)["total"], 0)
        row, changed = self.submit()
        self.assertTrue(changed)
        self.assertEqual(self.orders.list_for(ALICE)["total"], 1)

    def test_notification_summary_requires_exact_admin_and_has_no_order_details(self):
        empty = self.orders.notifications(ADMIN)
        self.assertEqual(empty, {"userId": ADMIN["id"], "pendingCount": 0,
                                 "preparingCount": 0, "totalCount": 0, "latestSequence": 0})
        self.error(401, "login_required", self.orders.notifications, None)
        for actor in (ALICE, dict(ALICE, isAdmin=True), dict(ADMIN, email="owner+extra@example.com")):
            self.error(403, "bar_admin_required", self.orders.notifications, actor)
        row, _ = self.submit(note="private-note")
        summary = self.orders.notifications(ADMIN)
        self.assertEqual(set(summary), set(empty))
        self.assertEqual((summary["pendingCount"], summary["totalCount"], summary["latestSequence"]), (1, 1, 1))
        for private in (row["id"], "private-note", ALICE["email"], ALICE["name"], ADMIN["email"]):
            self.assertNotIn(private, json.dumps(summary, ensure_ascii=False))

    def test_notification_sequence_tracks_creates_not_status_changes_or_retries(self):
        row, _ = self.submit()
        first = self.orders.notifications(ADMIN)
        self.submit()
        self.assertEqual(self.orders.notifications(ADMIN), first)
        self.orders.update(row["id"], "preparing", 1, ADMIN)
        preparing = self.orders.notifications(ADMIN)
        self.assertEqual((preparing["pendingCount"], preparing["preparingCount"]), (0, 1))
        self.assertEqual(preparing["latestSequence"], first["latestSequence"])
        self.orders.update(row["id"], "completed", 2, ADMIN)
        done = self.orders.notifications(ADMIN)
        self.assertEqual((done["pendingCount"], done["preparingCount"], done["totalCount"]), (0, 0, 1))
        self.assertEqual(done["latestSequence"], first["latestSequence"])
        self.submit(BOB)
        second = self.orders.notifications(ADMIN)
        self.assertEqual((second["pendingCount"], second["totalCount"]), (1, 2))
        self.assertGreater(second["latestSequence"], first["latestSequence"])
        self.orders.close()
        self.orders = BarOrders(self.temp.name, MENU, clock=lambda: self.now)
        self.assertEqual(self.orders.notifications(ADMIN), second)

    def test_notification_snapshot_excludes_uncommitted_insert_and_rollback(self):
        self.submit()
        committed = self.orders.notifications(ADMIN)
        other = BarOrders(self.temp.name, MENU, clock=lambda: self.now)
        self.addCleanup(other.close)
        other._db.execute("BEGIN IMMEDIATE")
        try:
            other._db.execute("""INSERT INTO bar_orders VALUES
                (?,?,?,?,?,?,?,'pending',?,?,1,NULL)""",
                ("f" * 32, "uncommitted-user", "private-name", "uncommitted-key", "hash",
                 "[]", "private-note", self.now, self.now))
            self.assertEqual(self.orders.notifications(ADMIN), committed)
        finally:
            other._db.rollback()
        self.assertEqual(self.orders.notifications(ADMIN), committed)
        self.submit(BOB)
        self.assertEqual(self.orders.notifications(ADMIN)["totalCount"], 2)

    def test_notification_sequence_does_not_include_failed_commit(self):
        connection = self.orders._db

        class FailCommitOnce:
            failed = False

            def __getattr__(self, name):
                return getattr(connection, name)

            def commit(self):
                if not self.failed:
                    self.failed = True
                    raise sqlite3.OperationalError("disk full")
                return connection.commit()

        self.orders._db = FailCommitOnce()
        with self.assertRaises(sqlite3.OperationalError):
            self.submit()
        self.assertEqual(self.orders.notifications(ADMIN),
                         {"userId": ADMIN["id"], "pendingCount": 0, "preparingCount": 0,
                          "totalCount": 0, "latestSequence": 0})

