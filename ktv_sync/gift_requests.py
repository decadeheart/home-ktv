"""Durable, administrator-reviewed requests for optional room animations.

Only pass accounts verified by the server's Google login layer. This module
does not authenticate browser-provided identity. Cup counts are fixed descriptive
conditions for offline review; no drinking or payment is measured or enforced.
An approval commits before changed=True is returned. Broadcast only then: a
crash between commit and broadcast deliberately loses that temporary animation
instead of replaying an approval after restart.
"""

from contextlib import contextmanager
import hashlib
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid

from .interactions import _account
from .song_control import ControlError


_REQUEST_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_ROW_ID = re.compile(r"^[0-9a-f]{32}$")


def _email(value):
    return (isinstance(value, str) and len(value) <= 320 and value.count("@") == 1
            and all(value.split("@")) and not any(char.isspace() for char in value))


class GiftRequests:
    CUPS = {"rocket": 1, "carnival": 3}
    MAX_PENDING = 100
    MAX_RECORDS = 10000
    USER_INTERVAL_MS = 30000

    def __init__(self, directory, admin_email=None, clock=None):
        if admin_email not in (None, "") and not _email(admin_email):
            raise ValueError("administrator email configuration is invalid")
        self._admin_email = admin_email.casefold() if admin_email else None
        self.configured = self._admin_email is not None
        self.clock = clock or (lambda: time.time() * 1000)
        self._lock = threading.RLock()
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        self.database_path = directory / "gift-requests.sqlite3"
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
                CREATE TABLE IF NOT EXISTS gift_requests (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    user_name TEXT NOT NULL,
                    request_key TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK(kind IN ('rocket','carnival')),
                    status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected')),
                    created_ms REAL NOT NULL,
                    updated_ms REAL NOT NULL,
                    reviewer_id TEXT,
                    UNIQUE(user_id, request_key)
                );
                CREATE UNIQUE INDEX IF NOT EXISTS gift_pending_user
                    ON gift_requests(user_id) WHERE status='pending';
                CREATE INDEX IF NOT EXISTS gift_user_recent ON gift_requests(user_id,created_ms DESC);
                CREATE INDEX IF NOT EXISTS gift_status_recent ON gift_requests(status,updated_ms DESC);
                """)
        except BaseException:
            self._db.close()
            raise

    @contextmanager
    def _transaction(self, write=True):
        # The Python lock protects a shared connection; BEGIN IMMEDIATE also
        # serializes quotas/idempotency across separate processes/connections.
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield
                self._db.commit()
            except BaseException:
                # Python 3.9's connection context manager may leave a failed
                # COMMIT transaction open. Never let a later request commit a
                # decision whose caller received an error instead of changed.
                try:
                    self._db.rollback()
                except sqlite3.Error:
                    self._db.close()
                raise

    def _now(self):
        value = self.clock()
        try:
            valid = (not isinstance(value, bool) and isinstance(value, (int, float))
                     and math.isfinite(value) and 0 <= value <= 4102444800000)
        except (ValueError, OverflowError):
            valid = False
        if not valid:
            raise ValueError("clock must return finite UTC epoch milliseconds")
        return float(value)

    def _enabled(self):
        if not self.configured:
            raise ControlError(503, "gifts_unavailable", "管理员尚未配置，暂不能提交申请")

    def is_admin(self, actor):
        try:
            _account(actor)
        except ControlError:
            return False
        return bool(self.configured and actor["email"].casefold() == self._admin_email)

    @classmethod
    def _public(cls, row):
        return {"id": row["id"], "kind": row["kind"], "cups": cls.CUPS[row["kind"]],
                "status": row["status"], "createdAtMs": row["created_ms"],
                "updatedAtMs": row["updated_ms"],
                "user": {"id": row["user_id"], "name": row["user_name"]}}

    def submit(self, kind, request_id, actor):
        user_id, user = _account(actor)
        self._enabled()
        if not isinstance(kind, str) or kind not in self.CUPS:
            raise ControlError(400, "invalid_gift", "请选择火箭或嘉年华")
        if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
            raise ControlError(400, "invalid_request", "请求标识无效，请重试")
        request_key = hashlib.sha256(request_id.encode("utf-8")).hexdigest()
        with self._transaction():
            prior = self._db.execute("SELECT * FROM gift_requests WHERE user_id=? AND request_key=?",
                                     (user_id, request_key)).fetchone()
            if prior is not None:
                if prior["kind"] != kind:
                    raise ControlError(409, "request_conflict", "同一请求不能申请不同内容")
                return self._public(prior)
            if self._db.execute("SELECT 1 FROM gift_requests WHERE user_id=? AND status='pending'",
                                (user_id,)).fetchone():
                raise ControlError(409, "gift_pending", "你已有一条待审核申请")
            now = self._now()
            latest = self._db.execute("SELECT MAX(created_ms) FROM gift_requests WHERE user_id=?", (user_id,)).fetchone()[0]
            if latest is not None and now - latest < self.USER_INTERVAL_MS:
                raise ControlError(429, "rate_limited", "申请需间隔 30 秒，请稍后再试")
            pending = self._db.execute("SELECT COUNT(*) FROM gift_requests WHERE status='pending'").fetchone()[0]
            if pending >= self.MAX_PENDING:
                raise ControlError(429, "gift_queue_full", "待审核申请较多，请稍后再试")
            total = self._db.execute("SELECT COUNT(*) FROM gift_requests").fetchone()[0]
            if total >= self.MAX_RECORDS:
                # Never prune idempotency records and accidentally allow an old
                # request to be approved/emitted again. Maintenance is explicit.
                raise ControlError(503, "gift_storage_full", "申请记录已满，请联系管理员")
            identifier = uuid.uuid4().hex
            self._db.execute("""INSERT INTO gift_requests
                (id,user_id,user_name,request_key,kind,status,created_ms,updated_ms)
                VALUES (?,?,?,?,?,'pending',?,?)""",
                             (identifier, user_id, user["name"], request_key, kind, now, now))
            row = self._db.execute("SELECT * FROM gift_requests WHERE id=?", (identifier,)).fetchone()
            return self._public(row)

    def list_for(self, actor, limit=40):
        user_id, _ = _account(actor)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ControlError(400, "invalid_limit", "查询数量必须为 1 到 100")
        admin = self.is_admin(actor)
        where, parameters = ("1=1", []) if admin else ("user_id=?", [user_id])
        with self._transaction(write=False):
            total = self._db.execute("SELECT COUNT(*) FROM gift_requests WHERE " + where, parameters).fetchone()[0]
            pending = self._db.execute("SELECT COUNT(*) FROM gift_requests WHERE " + where + " AND status='pending'",
                                       parameters).fetchone()[0]
            rows = self._db.execute("SELECT * FROM gift_requests WHERE " + where
                                    + " ORDER BY (status='pending') DESC,updated_ms DESC,id DESC LIMIT ?",
                                    parameters + [limit]).fetchall()
        return {"items": [self._public(row) for row in rows], "total": total,
                "pendingCount": pending, "isAdmin": admin}

    def decide(self, identifier, decision, actor):
        reviewer_id, _ = _account(actor)
        self._enabled()
        if not self.is_admin(actor):
            raise ControlError(403, "admin_required", "此操作需要管理员审核")
        if not isinstance(identifier, str) or not _ROW_ID.fullmatch(identifier):
            raise ControlError(400, "invalid_gift_request", "申请标识无效")
        if not isinstance(decision, str) or decision not in ("approved", "rejected"):
            raise ControlError(400, "invalid_decision", "请选择通过或拒绝")
        with self._transaction():
            row = self._db.execute("SELECT * FROM gift_requests WHERE id=?", (identifier,)).fetchone()
            if row is None:
                raise ControlError(404, "gift_not_found", "申请不存在")
            if row["status"] == decision:
                return self._public(row), False
            if row["status"] != "pending":
                raise ControlError(409, "gift_decision_conflict", "该申请已审核，不能更改结果")
            now = max(self._now(), row["created_ms"])
            self._db.execute("UPDATE gift_requests SET status=?,updated_ms=?,reviewer_id=? WHERE id=?",
                             (decision, now, reviewer_id, identifier))
            row = self._db.execute("SELECT * FROM gift_requests WHERE id=?", (identifier,)).fetchone()
            return self._public(row), True

    def close(self):
        with self._lock:
            self._db.close()
