"""Private, durable household bar orders from server-verified Google accounts.

The API supplies verified actors; no browser-provided ownership or role is used.
Orders never enter the public KTV state or websocket. Request keys remain stored
with their payload hash so uncertain network retries cannot create another order.
"""
from contextlib import contextmanager
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid

from .interactions import _account, _clean
from .song_control import ControlError

# 吧台管理员的 Google 邮箱，从环境变量读取；不设置时没有人拥有吧台管理权限。
BAR_ADMIN_EMAIL = os.environ.get("KTV_BAR_ADMIN_EMAIL", "").strip().casefold()
_REQUEST_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_ORDER_ID = re.compile(r"^[0-9a-f]{32}$")
_DRINK_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
STATUSES = ("pending", "preparing", "completed", "cancelled")


def is_bar_admin(actor):
    try:
        _account(actor)
    except ControlError:
        return False
    # GoogleLogin already requires a verified email claim. No alias folding.
    return bool(BAR_ADMIN_EMAIL) and actor["email"].casefold() == BAR_ADMIN_EMAIL


def load_menu():
    path = Path(__file__).with_name("bar_menu.json")
    menu = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(menu, dict) or not isinstance(menu.get("title"), str)
            or not isinstance(menu.get("categories"), list)
            or not isinstance(menu.get("drinks"), list)
            or not 1 <= len(menu["drinks"]) <= 100):
        raise ValueError("Bar menu is invalid")
    identifiers = set()
    for drink in menu["drinks"]:
        if (not isinstance(drink, dict) or not isinstance(drink.get("id"), str)
                or not _DRINK_ID.fullmatch(drink["id"]) or drink["id"] in identifiers
                or not isinstance(drink.get("name"), str) or not 1 <= len(drink["name"]) <= 80):
            raise ValueError("Bar menu is invalid")
        identifiers.add(drink["id"])
    return menu


class BarOrders:
    MAX_USER_ACTIVE = 3
    MAX_ACTIVE = 100
    MAX_RECORDS = 50000
    USER_INTERVAL_MS = 30000

    def __init__(self, directory, menu=None, clock=None):
        menu = load_menu() if menu is None else copy.deepcopy(menu)
        self.drinks = {item["id"]: item["name"] for item in menu["drinks"]}
        self.clock = clock or (lambda: time.time() * 1000)
        self._lock = threading.RLock()
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        self.database_path = directory / "bar-orders.sqlite3"
        descriptor = os.open(str(self.database_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
        finally:
            os.close(descriptor)
        self._db = sqlite3.connect(str(self.database_path), timeout=1.0, check_same_thread=False)
        try:
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA journal_mode=DELETE")
            self._db.execute("PRAGMA synchronous=FULL")
            with self._db:
                self._db.executescript("""
                    CREATE TABLE IF NOT EXISTS bar_orders (
                        id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        user_name TEXT NOT NULL,
                        request_key TEXT NOT NULL,
                        content_hash TEXT NOT NULL,
                        items_json TEXT NOT NULL,
                        note TEXT NOT NULL,
                        status TEXT NOT NULL CHECK(status IN ('pending','preparing','completed','cancelled')),
                        created_ms REAL NOT NULL,
                        updated_ms REAL NOT NULL,
                        version INTEGER NOT NULL DEFAULT 1,
                        reviewer_id TEXT,
                        UNIQUE(user_id, request_key)
                    );
                    CREATE INDEX IF NOT EXISTS bar_user_recent ON bar_orders(user_id, created_ms DESC);
                    CREATE INDEX IF NOT EXISTS bar_status_recent ON bar_orders(status, created_ms DESC);
                """)
        except BaseException:
            self._db.close()
            raise

    @contextmanager
    def _transaction(self, write=True):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield
                self._db.commit()
            except BaseException:
                try:
                    self._db.rollback()
                except sqlite3.Error:
                    self._db.close()
                raise

    def _now(self):
        value = self.clock()
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or not 0 <= value <= 4102444800000):
            raise ValueError("Clock must return finite UTC epoch milliseconds")
        return float(value)

    @staticmethod
    def _public(row):
        return {"id": row["id"], "items": json.loads(row["items_json"]), "note": row["note"],
                "status": row["status"], "createdAtMs": row["created_ms"],
                "updatedAtMs": row["updated_ms"], "version": row["version"],
                "user": {"id": row["user_id"], "name": row["user_name"]}}

    def _content(self, items, note):
        if not isinstance(items, list) or not 1 <= len(items) <= 10:
            raise ControlError(400, "invalid_order", "每单请选择 1 到 10 种酒")
        cleaned, seen, total = [], set(), 0
        for item in items:
            if not isinstance(item, dict):
                raise ControlError(400, "invalid_order", "酒品格式无效，请刷新酒单后重试")
            drink, quantity = item.get("drinkId"), item.get("quantity")
            if (not isinstance(drink, str) or drink not in self.drinks
                    or drink in seen or isinstance(quantity, bool)
                    or not isinstance(quantity, int) or not 1 <= quantity <= 6):
                raise ControlError(400, "invalid_order", "请选择酒单中的酒，每种 1 到 6 杯，不要重复添加")
            seen.add(drink)
            total += quantity
            cleaned.append({"drinkId": drink, "name": self.drinks[drink], "quantity": quantity})
        if total > 12:
            raise ControlError(400, "invalid_order", "每单最多 12 杯")
        if note is None:
            note = ""
        if not isinstance(note, str) or len(note) > 160:
            raise ControlError(400, "invalid_note", "备注请控制在 160 字以内")
        note = _clean(note)
        cleaned.sort(key=lambda item: item["drinkId"])
        # Names are a display snapshot, not part of request identity. A later
        # spelling correction to the menu must not break an existing retry.
        payload = {"items": [{"drinkId": i["drinkId"], "quantity": i["quantity"]} for i in cleaned],
                   "note": note}
        digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                          separators=(",", ":")).encode()).hexdigest()
        return cleaned, note, digest

    def submit(self, items, note, request_id, actor):
        user_id, public_user = _account(actor)
        if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
            raise ControlError(400, "invalid_request", "请求标识无效，请重试")
        items, note, digest = self._content(items, note)
        now = self._now()
        with self._transaction():
            old = self._db.execute("SELECT * FROM bar_orders WHERE user_id=? AND request_key=?",
                                   (user_id, request_id)).fetchone()
            if old is not None:
                if old["content_hash"] != digest:
                    raise ControlError(409, "request_conflict", "此请求已提交，请刷新后再创建新订单")
                return self._public(old), False
            total = self._db.execute("SELECT COUNT(*) FROM bar_orders").fetchone()[0]
            if total >= self.MAX_RECORDS:
                raise ControlError(503, "bar_capacity", "订单记录已满，请联系主人")
            user_active = self._db.execute(
                "SELECT COUNT(*) FROM bar_orders WHERE user_id=? AND status IN ('pending','preparing')",
                (user_id,)).fetchone()[0]
            if user_active >= self.MAX_USER_ACTIVE:
                raise ControlError(429, "too_many_orders", "你还有订单正在制作，请稍等再点")
            active = self._db.execute(
                "SELECT COUNT(*) FROM bar_orders WHERE status IN ('pending','preparing')").fetchone()[0]
            if active >= self.MAX_ACTIVE:
                raise ControlError(429, "bar_busy", "当前订单较多，请稍后再点")
            last = self._db.execute("SELECT MAX(created_ms) FROM bar_orders WHERE user_id=?", (user_id,)).fetchone()[0]
            if last is not None and now - last < self.USER_INTERVAL_MS:
                raise ControlError(429, "order_rate_limited", "订单已收到，请稍等 30 秒再提交新订单")
            identifier = uuid.uuid4().hex
            self._db.execute(
                "INSERT INTO bar_orders VALUES (?,?,?,?,?,?,?,'pending',?,?,1,NULL)",
                (identifier, user_id, public_user["name"], request_id, digest,
                 json.dumps(items, ensure_ascii=False, separators=(",", ":")), note, now, now))
            row = self._db.execute("SELECT * FROM bar_orders WHERE id=?", (identifier,)).fetchone()
            return self._public(row), True

    @staticmethod
    def _page(limit, offset):
        if (isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100
                or isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 100000):
            raise ControlError(400, "invalid_page", "分页参数无效")
        return limit, offset

    def list_for(self, actor, limit=100, offset=0):
        user_id, _ = _account(actor)
        limit, offset = self._page(limit, offset)
        with self._transaction(False):
            total = self._db.execute("SELECT COUNT(*) FROM bar_orders WHERE user_id=?", (user_id,)).fetchone()[0]
            rows = self._db.execute(
                "SELECT * FROM bar_orders WHERE user_id=? ORDER BY created_ms DESC,id DESC LIMIT ? OFFSET ?",
                (user_id, limit, offset)).fetchall()
        has_more = offset + len(rows) < total
        return {"orders": [self._public(row) for row in rows], "total": total,
                "hasMore": has_more, "nextOffset": offset + len(rows) if has_more else None}

    def list_admin(self, actor, status="active", limit=100, offset=0):
        _account(actor)
        if not is_bar_admin(actor):
            raise ControlError(403, "bar_admin_required", "此页面仅限深夜 Bar 管理员")
        limit, offset = self._page(limit, offset)
        if not isinstance(status, str) or status not in (*STATUSES, "active", "all"):
            raise ControlError(400, "invalid_status", "订单状态筛选无效")
        where, parameters = "", ()
        if status == "active":
            where = " WHERE status IN ('pending','preparing')"
        elif status != "all":
            where, parameters = " WHERE status=?", (status,)
        with self._transaction(False):
            counts = {state: 0 for state in STATUSES}
            for row in self._db.execute("SELECT status,COUNT(*) AS n FROM bar_orders GROUP BY status"):
                counts[row["status"]] = row["n"]
            counts["active"] = counts["pending"] + counts["preparing"]
            counts["total"] = sum(counts[state] for state in STATUSES)
            total = self._db.execute("SELECT COUNT(*) FROM bar_orders" + where, parameters).fetchone()[0]
            rows = self._db.execute("SELECT * FROM bar_orders" + where
                                    + " ORDER BY created_ms DESC,id DESC LIMIT ? OFFSET ?",
                                    parameters + (limit, offset)).fetchall()
        has_more = offset + len(rows) < total
        return {"orders": [self._public(row) for row in rows], "counts": counts, "total": total,
                "hasMore": has_more, "nextOffset": offset + len(rows) if has_more else None}

    def notifications(self, actor):
        """Return an administrator-only summary from one committed read snapshot.

        Orders are append-only: rowid changes only when a new order commits,
        unlike updated_ms/version which also change during normal bar service.
        A database reset may lower the sequence; clients must then rebaseline.
        """
        user_id, _ = _account(actor)
        if not is_bar_admin(actor):
            raise ControlError(403, "bar_admin_required", "此信息仅限深夜 Bar 管理员")
        with self._transaction(False):
            row = self._db.execute("""SELECT
                COALESCE(SUM(status = 'pending'), 0) AS pending_count,
                COALESCE(SUM(status = 'preparing'), 0) AS preparing_count,
                COUNT(*) AS total_count,
                COALESCE(MAX(rowid), 0) AS latest_sequence
                FROM bar_orders""").fetchone()
        return {"userId": user_id, "pendingCount": row["pending_count"],
                "preparingCount": row["preparing_count"], "totalCount": row["total_count"],
                "latestSequence": row["latest_sequence"]}

    def update(self, order_id, status, expected_version, actor, cancel_own=False):
        user_id, _ = _account(actor)
        if not cancel_own and not is_bar_admin(actor):
            raise ControlError(403, "bar_admin_required", "此操作仅限深夜 Bar 管理员")
        if not isinstance(order_id, str) or not _ORDER_ID.fullmatch(order_id):
            raise ControlError(404, "order_not_found", "没有找到这笔订单")
        if (not isinstance(status, str) or status not in ("preparing", "completed", "cancelled")
                or (cancel_own and status != "cancelled")):
            raise ControlError(400, "invalid_status", "请选择有效的订单状态")
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 1:
            raise ControlError(400, "invalid_version", "订单版本无效，请刷新后重试")
        now = self._now()
        with self._transaction():
            row = self._db.execute("SELECT * FROM bar_orders WHERE id=?", (order_id,)).fetchone()
            if row is None or (cancel_own and row["user_id"] != user_id):
                raise ControlError(404, "order_not_found", "没有找到这笔订单")
            if row["status"] == status:
                return self._public(row), False
            if row["version"] != expected_version:
                raise ControlError(409, "order_version_conflict", "订单已更新，请刷新后重试")
            if (row["status"] in ("completed", "cancelled")
                    or (cancel_own and row["status"] != "pending")
                    or (row["status"] == "preparing" and status == "preparing")):
                raise ControlError(409, "order_status_conflict", "订单状态已变化，请刷新后重试")
            self._db.execute(
                "UPDATE bar_orders SET status=?,updated_ms=?,version=version+1,reviewer_id=? WHERE id=?",
                (status, now, user_id, order_id))
            updated = self._db.execute("SELECT * FROM bar_orders WHERE id=?", (order_id,)).fetchone()
            return self._public(updated), True

    def cancel(self, order_id, expected_version, actor):
        return self.update(order_id, "cancelled", expected_version, actor, cancel_own=True)

    def close(self):
        with self._lock:
            self._db.close()

