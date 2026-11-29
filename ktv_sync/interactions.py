"""Short-lived room reactions from server-authenticated accounts.

The caller supplies the verified private account, never a browser-provided
actor. This module validates that contract; it does not verify login tokens.
Events and deduplication records are memory-only and disappear on restart.
"""

import copy
import math
import re
import threading
import unicodedata
import uuid
from collections import OrderedDict, deque

from .song_control import ControlError, now_ms


_IDENTIFIER = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


def _clean(value):
    value = unicodedata.normalize("NFC", value)
    value = "".join(" " if ch.isspace() else ch for ch in value
                    if ch.isspace() or not unicodedata.category(ch).startswith("C"))
    return " ".join(value.split())


def _account(actor):
    if not isinstance(actor, dict):
        raise ControlError(401, "login_required", "请先登录 Google 账号")
    identifier, email = actor.get("id"), actor.get("email")
    if (not isinstance(identifier, str) or not _IDENTIFIER.fullmatch(identifier)
            or not isinstance(email, str) or len(email) > 320
            or email.count("@") != 1 or any(ch.isspace() for ch in email)
            or not all(email.split("@"))):
        raise ControlError(401, "login_required", "账号信息无效，请重新登录")
    name = actor.get("name")
    name = _clean(name) if isinstance(name, str) and len(name) <= 4096 else ""
    # Some Google profiles use the full address as their display name, or
    # include one alongside a name. Never expose even part of that address.
    if "@" in unicodedata.normalize("NFKC", name):
        name = "歌友"
    return identifier, {"name": name[:60] or "歌友"}


class InteractionHub:
    EVENT_TTL_MS = 15000
    MAX_EVENTS = 64
    REQUEST_TTL_MS = 10 * 60 * 1000
    MAX_REQUESTS = 256
    USER_INTERVAL_MS = 2000
    ROOM_WINDOW_MS = 5000
    ROOM_LIMIT = 10
    FLOWER_TEXT = "送出一朵鲜花"

    def __init__(self, session_id, clock=now_ms):
        if not isinstance(session_id, str) or not session_id or len(session_id) > 128:
            raise ValueError("session_id must be a nonempty string of at most 128 characters")
        self.session_id, self.clock = session_id, clock
        self._seq = 0
        self._events = deque(maxlen=self.MAX_EVENTS)
        self._requests = OrderedDict()
        self._users = {}
        self._room = deque()
        # send/snapshot do not await; the lock also preserves sequence order if
        # the hub is later called from multiple HTTP worker threads.
        self._lock = threading.RLock()

    def _now(self):
        value = self.clock()
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError("clock must return finite monotonic milliseconds")
        return value

    def _prune(self, now):
        while self._events and self._events[0]["expiresAtMs"] <= now:
            self._events.popleft()
        while self._requests:
            first = next(iter(self._requests.values()))
            if first["createdAtMs"] + self.REQUEST_TTL_MS > now:
                break
            self._requests.popitem(last=False)
        while self._room and self._room[0] + self.ROOM_WINDOW_MS <= now:
            self._room.popleft()
        self._users = {user: sent for user, sent in self._users.items()
                       if sent + self.USER_INTERVAL_MS > now}

    def send(self, kind, text, request_id, actor):
        user_id, public_user = _account(actor)
        if not isinstance(request_id, str) or not _IDENTIFIER.fullmatch(request_id):
            raise ControlError(400, "invalid_request", "请求标识无效，请重试")
        if kind == "flower":
            message = self.FLOWER_TEXT
        elif kind == "blessing" and isinstance(text, str) and len(text) <= 4096:
            message = _clean(text)
            if not 1 <= len(message) <= 60:
                raise ControlError(400, "invalid_interaction", "祝福请填写 1 到 60 个字")
        else:
            raise ControlError(400, "invalid_interaction", "请选择送花或填写 1 到 60 个字的祝福")

        with self._lock:
            now = self._now()
            self._prune(now)
            key = (user_id, request_id)
            prior = self._requests.get(key)
            if prior is not None:
                if prior["fingerprint"] != (kind, message):
                    raise ControlError(409, "request_conflict", "同一请求不能发送不同内容")
                # Expired reactions stay expired. The original ID, sequence and
                # expiry let clients suppress a response retry without replay.
                return copy.deepcopy(prior["event"])
            if user_id in self._users:
                raise ControlError(429, "rate_limited", "发送太快啦，请稍等 2 秒")
            if len(self._room) >= self.ROOM_LIMIT:
                raise ControlError(429, "rate_limited", "大家的祝福有点多，请稍后再发")

            self._seq += 1
            event = {"id": uuid.uuid4().hex, "seq": self._seq, "kind": kind,
                     "text": message, "user": public_user,
                     "createdAtMs": now, "expiresAtMs": now + self.EVENT_TTL_MS}
            self._events.append(event)
            self._requests[key] = {"fingerprint": (kind, message), "event": event,
                                   "createdAtMs": now}
            while len(self._requests) > self.MAX_REQUESTS:
                self._requests.popitem(last=False)
            self._users[user_id] = now
            self._room.append(now)
            return copy.deepcopy(event)

    def publish_approved_gift(self, kind, name):
        """Internal entry point AFTER a durable administrator approval.

        Never expose this as a direct browser action: send() intentionally only
        allows flowers/blessings. Persistent approval owns deduplication.
        """
        messages = {"rocket": "送出一枚火箭", "carnival": "送出一场嘉年华"}
        if kind not in messages:
            raise ValueError("invalid approved gift")
        name = _clean(name) if isinstance(name, str) and len(name) <= 4096 else ""
        if "@" in unicodedata.normalize("NFKC", name):
            name = "歌友"
        with self._lock:
            current = self._now()
            self._prune(current)
            self._seq += 1
            event = {"id": uuid.uuid4().hex, "seq": self._seq, "kind": kind,
                     "text": messages[kind], "user": {"name": name[:60] or "歌友"},
                     "createdAtMs": current, "expiresAtMs": current + self.EVENT_TTL_MS}
            self._events.append(event)
            return copy.deepcopy(event)

    def publish_dedication(self, text, name, song=None, singers=None):
        """Publish an internally confirmed song dedication, never a browser action.

        SongControl owns durable playback confirmation and one-time delivery.
        Build a fresh, minimal public event so private account/command fields
        cannot leak through the stored command or song metadata.
        """
        message = _clean(text) if isinstance(text, str) and len(text) <= 4096 else ""
        if not 1 <= len(message) <= 60:
            raise ValueError("invalid confirmed dedication")
        name = _clean(name) if isinstance(name, str) and len(name) <= 4096 else ""
        if "@" in unicodedata.normalize("NFKC", name):
            name = "歌友"
        song = song if isinstance(song, dict) else {}
        public_song = {}
        for field in ("title", "artist"):
            value = song.get(field)
            public_song[field] = _clean(value)[:300] if isinstance(value, str) else ""
        public_singers = []
        if isinstance(singers, list):
            for value in singers[:2]:
                if isinstance(value, str):
                    value = _clean(value)[:32]
                    if value:
                        public_singers.append(value)
        with self._lock:
            current = self._now()
            self._prune(current)
            self._seq += 1
            event = {"id": uuid.uuid4().hex, "seq": self._seq, "kind": "dedication",
                     "text": message, "user": {"name": name[:60] or "歌友"},
                     "song": public_song, "singers": public_singers,
                     "createdAtMs": current, "expiresAtMs": current + self.EVENT_TTL_MS}
            self._events.append(event)
            return copy.deepcopy(event)

    def snapshot(self):
        with self._lock:
            self._prune(self._now())
            return {"sessionId": self.session_id, "latestSeq": self._seq,
                    "events": copy.deepcopy(list(self._events))}
