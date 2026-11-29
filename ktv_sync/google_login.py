"""Google Identity Services login; Google credentials are never stored.

Only a Web client ID is needed. The browser submits its ID token, and the
server verifies Google's signature and this browser's one-use nonce before
issuing an unrelated, revocable session cookie. No Google API scopes are used.
"""
import asyncio
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
import hashlib
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
import unicodedata


class GoogleLoginError(Exception):
    def __init__(self, status, message, code):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


def _google_verify(credential, client_id):
    # Import lazily so a disabled installation does not load Google libraries.
    import requests
    from google.auth.transport.requests import Request
    from google.oauth2.id_token import verify_oauth2_token

    class BoundedRequest(Request):
        def __call__(self, *args, **kwargs):
            kwargs["timeout"] = (2, 3)
            return super().__call__(*args, **kwargs)

    with requests.Session() as session:
        return verify_oauth2_token(credential, BoundedRequest(session=session),
                                  audience=client_id, clock_skew_in_seconds=60)


def _hash(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def _opaque(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{43}", value) is not None


def _same(first, second):
    return (isinstance(first, str) and isinstance(second, str) and first.isascii()
            and second.isascii() and secrets.compare_digest(first, second))


def _number(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


class GoogleLogin:
    challenge_seconds = 5 * 60
    session_seconds = 7 * 24 * 60 * 60

    def __init__(self, store_directory, client_id, base_path="/ktv", secure=True,
                 verifier=None, clock=None, verification_timeout=5, max_workers=2,
                 pending_limit=256, session_limit=2048, per_user_limit=20,
                 user_limit=10000, rate_limit=30):
        if client_id is not None and (not isinstance(client_id, str) or len(client_id) > 256
                                      or not re.fullmatch(r"[0-9]+-[A-Za-z0-9_-]+\.apps\.googleusercontent\.com", client_id)):
            raise ValueError("Google Client ID 格式无效")
        if not isinstance(base_path, str) or not re.fullmatch(r"(?:/[A-Za-z0-9_/-]*)?", base_path):
            raise ValueError("登录 Cookie 路径无效")
        for limit in (max_workers, pending_limit, session_limit, per_user_limit, user_limit, rate_limit):
            if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
                raise ValueError("登录资源限制必须为正整数")
        if not _number(verification_timeout) or verification_timeout <= 0:
            raise ValueError("登录验证超时必须为正数")
        self.client_id = client_id
        self.configured = bool(client_id)
        self.secure = bool(secure)
        self.cookie_path = base_path.rstrip("/") + "/"
        prefix = "__Secure-" if self.secure else ""
        self.cookie_name = prefix + "ktv_google_session"
        self.challenge_cookie_name = prefix + "ktv_google_challenge"
        self._clock = clock or time.time
        self._verify = verifier or _google_verify
        self._timeout = verification_timeout
        self._max_workers = max_workers
        self._pending_limit = pending_limit
        self._session_limit = session_limit
        self._per_user_limit = per_user_limit
        self._user_limit = user_limit
        self._rate_limit = rate_limit
        self._pending = OrderedDict()
        self._attempts = OrderedDict()
        self._inflight = set()
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="google-login")
        self._closed = False

        directory = Path(store_directory)
        directory.mkdir(parents=True, exist_ok=True)
        self.database_path = directory / "google-login.sqlite3"
        # Pre-create securely; SQLite journals inherit the database's permissions.
        descriptor = os.open(str(self.database_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
        finally:
            os.close(descriptor)
        self._db = sqlite3.connect(str(self.database_path), timeout=0.1)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=DELETE")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS google_users (
                id TEXT PRIMARY KEY, google_sub TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL, email TEXT NOT NULL,
                created_at REAL NOT NULL, updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS google_sessions (
                token_hash TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES google_users(id),
                csrf_token TEXT NOT NULL, client_id TEXT NOT NULL,
                created_at REAL NOT NULL, expires_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS google_sessions_expiry ON google_sessions(expires_at);
            CREATE INDEX IF NOT EXISTS google_sessions_user ON google_sessions(user_id, created_at);
        """)
        with self._db:
            self._db.execute("DELETE FROM google_sessions WHERE expires_at <= ?", (self._clock(),))

    def _enabled(self):
        if self._closed or not self.configured:
            raise GoogleLoginError(503, "Google 登录尚未配置，请联系管理员", "google_unconfigured")

    def _rate(self, request, purpose):
        now = self._clock()
        # request.remote is the connection peer, not an arbitrary forwarded header.
        address = getattr(request, "remote", None)
        address = address[:128] if isinstance(address, str) else "unknown"
        key = (address, purpose)
        recent = self._attempts.setdefault(key, deque())
        self._attempts.move_to_end(key)
        while recent and now - recent[0] >= 60:
            recent.popleft()
        while len(self._attempts) > 1024:
            self._attempts.popitem(last=False)
        if len(recent) >= self._rate_limit:
            raise GoogleLoginError(429, "登录请求过于频繁，请稍后再试", "login_rate_limited")
        recent.append(now)

    def begin(self, request):
        """Return (public challenge, transient HttpOnly cookie value)."""
        self._enabled()
        self._rate(request, "challenge")
        now = self._clock()
        for key, challenge in list(self._pending.items()):
            if challenge["expires"] <= now:
                self._pending.pop(key, None)
        old_cookie = request.cookies.get(self.challenge_cookie_name)
        if _opaque(old_cookie):
            self._pending.pop(_hash(old_cookie), None)
        if len(self._pending) >= self._pending_limit:
            raise GoogleLoginError(429, "登录服务繁忙，请稍后再试", "login_busy")
        cookie = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        self._pending[_hash(cookie)] = {"nonce": nonce, "csrf": csrf, "created": now,
                                       "expires": now + self.challenge_seconds}
        return {"clientId": self.client_id, "nonce": nonce, "csrfToken": csrf}, cookie

    async def _verified_claims(self, credential):
        # A timed-out async caller cannot cancel an executing thread. Count the
        # underlying futures until completion, rather than releasing a semaphore
        # on timeout and allowing an unbounded executor backlog.
        self._inflight = {future for future in self._inflight if not future.done()}
        if len(self._inflight) >= self._max_workers:
            raise GoogleLoginError(429, "登录服务繁忙，请稍后再试", "login_busy")
        future = self._pool.submit(self._verify, credential, self.client_id)
        self._inflight.add(future)
        wrapped = asyncio.wrap_future(future)
        # Consume eventual errors even if the HTTP caller times out/disconnects.
        wrapped.add_done_callback(lambda item: item.exception() if not item.cancelled() else None)
        try:
            return await asyncio.wait_for(asyncio.shield(wrapped), timeout=self._timeout)
        except asyncio.TimeoutError:
            raise GoogleLoginError(503, "Google 验证暂时超时，请重新登录", "google_unavailable") from None
        except ValueError:
            raise GoogleLoginError(401, "Google 登录验证失败，请重新登录", "invalid_google_token") from None
        except Exception:
            # Do not propagate provider exceptions: they may contain credentials.
            raise GoogleLoginError(503, "Google 验证暂不可用，请稍后再试", "google_unavailable") from None

    def _validate_claims(self, claims, challenge):
        now = self._clock()
        invalid = GoogleLoginError(401, "Google 登录验证失败，请重新登录", "invalid_google_token")
        if not isinstance(claims, dict):
            raise invalid
        if claims.get("aud") != self.client_id or claims.get("iss") not in (
                "accounts.google.com", "https://accounts.google.com"):
            raise invalid
        if "azp" in claims and claims["azp"] != self.client_id:
            raise invalid
        issued, expires = claims.get("iat"), claims.get("exp")
        if (not _number(issued) or not _number(expires) or expires <= now or issued > now + 60
                or issued < challenge["created"] - 60 or expires <= issued):
            raise invalid
        if claims.get("email_verified") is not True or not _same(claims.get("nonce"), challenge["nonce"]):
            raise invalid
        subject, email = claims.get("sub"), claims.get("email")
        if not isinstance(subject, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", subject):
            raise invalid
        if (not isinstance(email, str) or not 3 <= len(email) <= 320 or "@" not in email
                or any(char.isspace() or unicodedata.category(char).startswith("C") for char in email)):
            raise invalid
        name = claims.get("name")
        name = "" if not isinstance(name, str) else " ".join(
            "".join(char for char in name if not unicodedata.category(char).startswith("C")).split())[:80]
        return {"sub": subject, "name": name or "Google 用户", "email": email}

    async def login(self, request, credential, csrf_token):
        self._enabled()
        self._rate(request, "login")
        cookie = request.cookies.get(self.challenge_cookie_name)
        challenge = self._pending.get(_hash(cookie)) if _opaque(cookie) else None
        if (not challenge or challenge["expires"] <= self._clock()
                or not _same(csrf_token, challenge["csrf"])):
            raise GoogleLoginError(403, "登录页面已失效，请重新打开登录", "invalid_login_challenge")
        # Consume before any external work, including validation failures.
        self._pending.pop(_hash(cookie), None)
        if (not isinstance(credential, str) or not 20 <= len(credential) <= 12288
                or not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", credential)):
            raise GoogleLoginError(400, "Google 登录凭据无效", "invalid_google_token")
        claims = await self._verified_claims(credential)
        if self._closed:
            raise GoogleLoginError(503, "登录服务正在关闭，请稍后再试", "google_unavailable")
        profile = self._validate_claims(claims, challenge)
        now = self._clock()
        session = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        try:
            with self._db:
                self._db.execute("DELETE FROM google_sessions WHERE expires_at <= ?", (now,))
                row = self._db.execute("SELECT id FROM google_users WHERE google_sub = ?", (profile["sub"],)).fetchone()
                if row is None:
                    count = self._db.execute("SELECT COUNT(*) FROM google_users").fetchone()[0]
                    if count >= self._user_limit:
                        raise GoogleLoginError(503, "登录用户数量已达上限，请联系管理员", "login_capacity")
                    user_id = secrets.token_urlsafe(18)
                    self._db.execute("INSERT INTO google_users VALUES (?, ?, ?, ?, ?, ?)",
                                     (user_id, profile["sub"], profile["name"], profile["email"], now, now))
                else:
                    user_id = row["id"]
                    self._db.execute("UPDATE google_users SET name = ?, email = ?, updated_at = ? WHERE id = ?",
                                     (profile["name"], profile["email"], now, user_id))
                previous = request.cookies.get(self.cookie_name)
                if _opaque(previous):
                    self._db.execute("DELETE FROM google_sessions WHERE token_hash = ?", (_hash(previous),))
                # Prune before inserting, so the new session always survives ties.
                self._prune_sessions("user_id = ?", (user_id,), self._per_user_limit - 1)
                self._prune_sessions("1 = 1", (), self._session_limit - 1)
                self._db.execute("INSERT INTO google_sessions VALUES (?, ?, ?, ?, ?, ?)",
                                 (_hash(session), user_id, csrf, self.client_id, now, now + self.session_seconds))
        except sqlite3.Error:
            raise GoogleLoginError(503, "登录状态暂时无法保存，请稍后再试", "login_storage_unavailable") from None
        return session, {"id": user_id, "name": profile["name"], "email": profile["email"], "csrfToken": csrf}

    def _prune_sessions(self, condition, parameters, retained):
        # All SQL fragments here are fixed internal constants, never request data.
        self._db.execute("DELETE FROM google_sessions WHERE token_hash IN ("
                         "SELECT token_hash FROM google_sessions WHERE " + condition
                         + " ORDER BY created_at DESC, rowid DESC LIMIT -1 OFFSET ?)", parameters + (retained,))

    def user(self, request):
        if not self.configured or self._closed:
            return None
        token = request.cookies.get(self.cookie_name)
        if not _opaque(token):
            return None
        try:
            row = self._db.execute("""SELECT u.id, u.name, u.email, s.csrf_token FROM google_sessions s
                JOIN google_users u ON s.user_id = u.id
                WHERE s.token_hash = ? AND s.expires_at > ? AND s.client_id = ?""",
                                   (_hash(token), self._clock(), self.client_id)).fetchone()
        except sqlite3.Error:
            raise GoogleLoginError(503, "登录状态暂不可用，请稍后再试", "login_storage_unavailable") from None
        return None if row is None else {"id": row["id"], "name": row["name"], "email": row["email"], "csrfToken": row["csrf_token"]}

    def validate_csrf(self, request, token):
        user = self.user(request)
        if user is None:
            raise GoogleLoginError(401, "请先使用 Google 账号登录", "login_required")
        if not _same(token, user["csrfToken"]):
            raise GoogleLoginError(403, "登录校验已失效，请刷新页面后重试", "csrf_invalid")
        return user

    def logout(self, request, csrf_token):
        self.validate_csrf(request, csrf_token)
        try:
            with self._db:
                self._db.execute("DELETE FROM google_sessions WHERE token_hash = ?", (_hash(request.cookies[self.cookie_name]),))
        except sqlite3.Error:
            raise GoogleLoginError(503, "暂时无法退出登录，请稍后再试", "login_storage_unavailable") from None

    def set_challenge_cookie(self, response, cookie):
        response.set_cookie(self.challenge_cookie_name, cookie, max_age=self.challenge_seconds,
                            path=self.cookie_path, secure=self.secure, httponly=True, samesite="Lax")

    def set_cookie(self, response, cookie):
        response.set_cookie(self.cookie_name, cookie, max_age=self.session_seconds,
                            path=self.cookie_path, secure=self.secure, httponly=True, samesite="Lax")
        response.del_cookie(self.challenge_cookie_name, path=self.cookie_path,
                            secure=self.secure, httponly=True, samesite="Lax")

    def clear_cookie(self, response):
        for name in (self.cookie_name, self.challenge_cookie_name):
            response.del_cookie(name, path=self.cookie_path, secure=self.secure, httponly=True, samesite="Lax")

    async def close(self):
        if self._closed:
            return
        self._closed = True
        self._pending.clear()
        self._db.close()
        # No queued verification work exists: submit is capped at max_workers.
        # Running workers have transport timeouts and cannot touch the closed DB.
        self._pool.shutdown(wait=False, cancel_futures=True)
