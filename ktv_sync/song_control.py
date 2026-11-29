"""Durable shared song queue and conservative phone-command confirmation.

Song requests use catalog entries; transport requests bind to the current track. Executable commands live in memory;
request IDs survive restarts so an HTTP retry cannot start playback again.
"""

import copy
import hashlib
import json
import math
import re
import time
import unicodedata
import uuid
from collections import deque

from .matching import ranked_candidates


def now_ms():
    return time.monotonic() * 1000


class ControlError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


_KEEP = object()
_ACTIVE = ("pending", "sent")
_IDENTIFIER = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_NUMERIC_ID = re.compile(r"^[0-9]{1,16}$")
_SCOPED_REQUEST = re.compile(r"^user/[0-9a-f]{64}$")
_HISTORY_STATUSES = ("queued", "sent", "succeeded", "failed", "removed")
_PLAYBACK_SESSION = re.compile(r"^com\.netease\.cloudmusic/[A-Za-z0-9_.:-]{1,128}/[0-9]+$")


def _identifier(value):
    return isinstance(value, str) and bool(_IDENTIFIER.fullmatch(value))


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except (ValueError, OverflowError):
        return None


def _song_id(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    text = str(value)
    if not _NUMERIC_ID.fullmatch(text):
        return None
    number = int(text)
    return str(number) if 0 < number <= 9007199254740991 else None


def _text(value, limit):
    if not isinstance(value, str):
        return ""
    value = "".join(" " if ch.isspace() else ch for ch in value
                    if ch.isspace() or not unicodedata.category(ch).startswith("C"))
    return " ".join(value.split())[:limit].strip()


def _song(value):
    if not isinstance(value, dict) or value.get("provider", "netease") != "netease":
        return None
    identifier = _song_id(value.get("id"))
    title, artist = _text(value.get("title"), 200), _text(value.get("artist"), 300)
    if not identifier or not title or not artist:
        return None
    duration = _number(value.get("durationMs"))
    if duration is None or not 0 < duration <= 86400000:
        duration = None
    return {"id": identifier, "title": title, "artist": artist,
            "album": _text(value.get("album"), 300) or None,
            "durationMs": duration}


def _actor(value, strict=False):
    """Public identity from the server's verified actor, never a browser body.

    The account database owns the full email. Its stable account ID is the
    private linkage; queue/history snapshots only carry a masked address.
    """
    if value is None:
        return None
    if not isinstance(value, dict) or not _identifier(value.get("id")):
        if strict:
            raise ControlError(400, "invalid_actor", "账号信息无效，请重新登录")
        return None
    email = _text(value.get("email"), 320)
    masked = None
    if email.count("@") == 1:
        local, domain = email.rsplit("@", 1)
        if local and domain and not any(ch.isspace() for ch in email):
            masked = local[:2] + "***@" + domain.lower()
    if masked is None:
        saved = _text(value.get("maskedEmail"), 324)
        if re.fullmatch(r"[^@\s]{1,2}\*\*\*@[^@\s]+", saved):
            masked = saved
    name = _text(value.get("name"), 100)
    if email and name.casefold() == email.casefold():
        name = masked or "已登录用户"
    return {"id": value["id"], "name": name or "已登录用户", "maskedEmail": masked}


def _performance(value, strict=False):
    """Display-only attribution, never an account/permission assertion."""
    empty = {"singers": [], "dedication": ""}

    def invalid():
        if strict:
            raise ControlError(400, "invalid_performance", "演唱者最多 2 位，每位 1–32 字；随歌祝福最多 60 字")
        return empty

    def clean(text):
        if not isinstance(text, str) or len(text) > 4096:
            return None
        text = unicodedata.normalize("NFC", text)
        text = "".join(" " if char.isspace() else char for char in text
                       if char.isspace() or not unicodedata.category(char).startswith("C"))
        return " ".join(text.split())

    if value is None:
        return empty
    if not isinstance(value, dict) or set(value) - {"singers", "dedication"}:
        return invalid()
    singers, dedication = value.get("singers", []), value.get("dedication", "")
    if not isinstance(singers, list) or len(singers) > 2:
        return invalid()
    names = [clean(name) for name in singers]
    message = clean(dedication)
    if any(name is None or not 1 <= len(name) <= 32 for name in names) or message is None or len(message) > 60:
        return invalid()
    return {"singers": names, "dedication": message}


def _performance_request(value):
    # Keep pre-feature request fingerprints identical for the default value.
    # Hash nonempty display metadata so Unicode cannot exceed the persisted
    # request fingerprint's existing 1000-character compatibility boundary.
    if not value["singers"] and not value["dedication"]:
        return {}
    payload = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return {"performanceHash": hashlib.sha256(payload.encode("utf-8")).hexdigest()}


def _track(value):
    """Exact relay metadata binding; no fuzzy match for transport commands."""
    if not isinstance(value, dict):
        return None
    result = {}
    for key in ("trackKey", "title", "artist", "sessionId"):
        text = value.get(key)
        if (not isinstance(text, str) or not text.strip() or len(text) > 512
                or any(ord(character) < 32 for character in text)):
            return None
        result[key] = text
    return result if _PLAYBACK_SESSION.fullmatch(result["sessionId"]) else None


def _transport(command):
    return bool(command and command.get("action") in ("pause", "resume"))


def _public_command(command):
    if command is None:
        return None
    result = {key: copy.deepcopy(command.get(key)) for key in ("id", "status", "song", "message")}
    result["action"] = command.get("action", "play")
    if _transport(command):
        result["track"] = copy.deepcopy(command["track"])
    result.update(requestedBy=_actor(command.get("requestedBy")),
                  operatedBy=_actor(command.get("operatedBy")),
                  performance=_performance(command.get("performance")),
                  trigger=command.get("trigger", "manual"))
    return result


def _stored_command(command):
    result = _public_command(command)
    if result is not None and _identifier(command.get("historyId")):
        result["historyId"] = command["historyId"]
    if result is not None and _transport(command) and _song(command.get("playbackSong")):
        result["playbackSong"] = copy.deepcopy(command["playbackSong"])
    return result


class SongControl:
    MAX_QUEUE = 100
    MAX_REQUESTS = 256
    MAX_CATALOG = 1000
    MAX_HISTORY = 1000
    MAX_DEDICATIONS = 64
    FRESH_MS = 3000
    TIMEOUT_MS = 20000
    CAPABILITY = "play-song-v1"
    PLAYBACK_CAPABILITY = "playback-control-v1"
    AUTO_WATCH_MS = 8000
    AUTO_PROGRESS_TOLERANCE_MS = 1000
    # Catalog duration and Android's transition anchors can differ slightly.
    # Allow a late observed end without widening the early-skip/progress checks.
    AUTO_END_OVERRUN_MS = 3000

    def __init__(self, store, session_id, clock=now_ms, auto_next_default=False):
        self.store, self.session_id, self.clock = store, session_id, clock
        if type(auto_next_default) is not bool:
            raise ValueError("自动接唱默认设置必须为布尔值")
        enabled = store.values.get("autoNextEnabled", auto_next_default)
        self.auto_next_enabled = enabled if type(enabled) is bool else False
        self._auto_blocked = store.values.get("autoNextBlocked") is True
        self._auto_storage_blocked = False
        self._auto_trajectory = None
        self._auto_last_capture = None
        self._auto_bridge = None
        self._auto_status_cache = None
        self.catalog = {}
        self.queue = []
        self.requests = {}
        self._history = []
        self._dedications = deque(maxlen=self.MAX_DEDICATIONS)
        self.command = None
        self.bridge_id = None
        self.sample = None
        self.seen_at = None
        self.capable = False
        self.playback_capable = False
        self._playback_status_cache = None
        self.available = False
        self.message = "请在手机附近的电脑启动采集端，并启用点歌控制"
        revision = store.values.get("songControlRevision", 0)
        self.revision = revision if isinstance(revision, int) and not isinstance(revision, bool) and revision >= 0 else 0
        rows = store.values.get("songQueue", [])
        seen = set()
        for row in rows[:self.MAX_QUEUE] if isinstance(rows, list) else []:
            song = _song(row)
            entry_id = row.get("entryId") if isinstance(row, dict) else None
            if song and _identifier(entry_id) and entry_id not in seen:
                seen.add(entry_id)
                self.queue.append(dict(song, entryId=entry_id, requestedBy=_actor(row.get("requestedBy")),
                                       performance=_performance(row.get("performance"))))
                self.catalog[song["id"]] = song
        history = store.values.get("songControlHistory", [])
        history_ids = set()
        for row in history[-self.MAX_HISTORY:] if isinstance(history, list) else []:
            if not isinstance(row, dict) or not _identifier(row.get("id")) or row["id"] in history_ids:
                continue
            song, owner = _song(row.get("song")), _actor(row.get("requestedBy"))
            created, updated = _number(row.get("createdAtMs")), _number(row.get("updatedAtMs"))
            if (song is None or row.get("status") not in _HISTORY_STATUSES
                    or created is None or updated is None or not 0 <= created <= updated):
                continue
            history_ids.add(row["id"])
            self._history.append({"id": row["id"], "song": song,
                                  "userId": owner["id"] if owner else None,
                                  "requestedBy": owner, "operatedBy": _actor(row.get("operatedBy")),
                                  "performance": _performance(row.get("performance")),
                                  "status": row["status"], "createdAtMs": created, "updatedAtMs": updated})
        requests = store.values.get("songControlRequests", {})
        if isinstance(requests, dict):
            for key, fingerprint in list(requests.items())[-self.MAX_REQUESTS:]:
                if ((_identifier(key) or (isinstance(key, str) and _SCOPED_REQUEST.fullmatch(key)))
                        and isinstance(fingerprint, str) and len(fingerprint) <= 1000):
                    self.requests[key] = fingerprint
        saved = store.values.get("songControlCommand")
        if isinstance(saved, dict):
            song = _song(saved.get("song"))
            track = _track(saved.get("track")) if _transport(saved) else None
            if (song or track) and _identifier(saved.get("id")) and saved.get("status") in _ACTIVE + ("succeeded", "failed"):
                self.command = {"id": saved["id"], "song": song, "status": saved["status"],
                                "action": saved.get("action", "play"),
                                "message": _text(saved.get("message"), 300),
                                "requestedBy": _actor(saved.get("requestedBy")),
                                "operatedBy": _actor(saved.get("operatedBy")),
                                "performance": _performance(saved.get("performance")),
                                "trigger": "auto" if saved.get("trigger") == "auto" else "manual"}
                if track:
                    self.command["track"] = track
                    self.command["playbackSong"] = _song(saved.get("playbackSong"))
                if song and not _transport(saved) and _identifier(saved.get("historyId")):
                    self.command["historyId"] = saved["historyId"]
                if self.command["status"] in _ACTIVE:
                    # No bridge target or executable payload is restored.
                    self.command.update(status="failed", message=("服务已重启，原播放控制请求已取消，请重新操作"
                                                                if _transport(self.command) else "服务已重启，原切歌请求已取消，请重新点歌"))
                    self._commit(command=self.command, auto_blocked=self.command["trigger"] == "auto" or self._auto_blocked)

    def _history_update(self, rows, identifier, song, owner, operator, status, performance=None):
        old = next((row for row in rows if row["id"] == identifier), None)
        timestamp = time.time() * 1000
        created = old["createdAtMs"] if old else timestamp
        # An existing order's ownership never changes when someone else plays
        # or removes it. Clock correction must not reverse its audit timestamps.
        if old:
            owner = old["requestedBy"]
            performance = old.get("performance")
            timestamp = max(timestamp, old["updatedAtMs"])
        row = {"id": identifier, "song": copy.deepcopy(song),
               "userId": owner["id"] if owner else None,
               "requestedBy": copy.deepcopy(owner), "operatedBy": copy.deepcopy(operator),
               "performance": _performance(performance),
               "status": status, "createdAtMs": created, "updatedAtMs": max(created, timestamp)}
        return [item for item in rows if item["id"] != identifier] + [row]

    def _commit(self, queue=_KEEP, command=_KEEP, requests=_KEEP, history=_KEEP,
                auto_enabled=_KEEP, auto_blocked=_KEEP):
        """Publish state only after atomic Store.save succeeds."""
        next_queue = self.queue if queue is _KEEP else queue
        next_command = self.command if command is _KEEP else command
        next_requests = self.requests if requests is _KEEP else requests
        next_history = self._history if history is _KEEP else history
        next_auto_enabled = self.auto_next_enabled if auto_enabled is _KEEP else auto_enabled
        next_auto_blocked = self._auto_blocked if auto_blocked is _KEEP else auto_blocked
        confirmed = (command is not _KEEP and self.command and next_command and not _transport(next_command)
                     and self.command["id"] == next_command["id"]
                     and self.command["status"] == "sent" and next_command["status"] == "succeeded")
        if command is not _KEEP and next_command and not _transport(next_command) and _identifier(next_command.get("historyId")):
            next_history = self._history_update(
                next_history, next_command["historyId"], next_command["song"],
                next_command.get("requestedBy"), next_command.get("operatedBy"),
                "queued" if next_command["status"] == "pending" else next_command["status"],
                next_command.get("performance"))
        protected = {row["entryId"] for row in next_queue}
        if next_command and next_command["status"] in _ACTIVE:
            protected.add(next_command.get("historyId"))
        next_history = list(next_history)
        while len(next_history) > self.MAX_HISTORY:
            index = next((index for index, row in enumerate(next_history) if row["id"] not in protected), None)
            if index is None:
                break
            del next_history[index]
        revision = self.revision + 1
        previous = dict(self.store.values)
        self.store.values.update({"songQueue": copy.deepcopy(next_queue),
                                  "songControlRequests": dict(next_requests),
                                  "songControlCommand": _stored_command(next_command),
                                  "songControlHistory": copy.deepcopy(next_history),
                                  "autoNextEnabled": next_auto_enabled,
                                  "autoNextBlocked": next_auto_blocked,
                                  "songControlRevision": revision})
        try:
            self.store.save()
        except Exception as exc:
            self.store.values.clear()
            self.store.values.update(previous)
            raise ControlError(503, "storage_error", "点歌状态暂时无法保存，请稍后重试") from exc
        self.queue, self.command, self.requests = next_queue, next_command, next_requests
        self._history = next_history
        self.auto_next_enabled, self._auto_blocked = next_auto_enabled, next_auto_blocked
        self.revision = revision
        if confirmed:
            performance = _performance(next_command.get("performance"))
            if performance["dedication"]:
                self._dedications.append({"commandId": next_command["id"],
                                          "song": copy.deepcopy(next_command["song"]),
                                          "requestedBy": copy.deepcopy(next_command.get("requestedBy")),
                                          "performance": performance})

    def drain_dedications(self):
        """Claim transient, already-persisted playback confirmations once.

        The server may publish these as room events. Nothing is placed in the
        bridge protocol or replayed from saved successful commands on restart.
        """
        result = copy.deepcopy(list(self._dedications))
        self._dedications.clear()
        return result

    def set_auto_next(self, enabled, actor=None):
        _actor(actor, strict=True)
        if type(enabled) is not bool:
            raise ControlError(400, "invalid_auto_next", "自动接唱设置必须为开或关")
        # Explicitly enabling again is also the recovery action after a failure.
        # Already dispatched commands still finish their ordinary confirmation.
        self._commit(auto_enabled=enabled, auto_blocked=False)
        self._auto_storage_blocked = False
        self._auto_trajectory = None
        return self.snapshot()

    def _request(self, request_id, action, actor=None, **values):
        if not _identifier(request_id):
            raise ControlError(400, "invalid_request_id", "请提供有效的请求编号")
        fingerprint = json.dumps(dict(values, action=action), sort_keys=True, ensure_ascii=True, separators=(",", ":"))
        key = request_id
        if actor is not None:
            encoded = json.dumps([actor["id"], request_id], ensure_ascii=True, separators=(",", ":"))
            key = "user/" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        previous = self.requests.get(key)
        if previous is not None:
            if previous != fingerprint:
                raise ControlError(409, "idempotency_conflict", "这个请求编号已用于其他操作，请重新操作")
            return None
        updated = dict(self.requests)
        updated[key] = fingerprint
        while len(updated) > self.MAX_REQUESTS:
            del updated[next(iter(updated))]
        return updated

    def _lookup(self, song_id):
        identifier = _song_id(song_id)
        if identifier is None:
            raise ControlError(400, "invalid_song", "请选择有效的网易云歌曲")
        song = self.catalog.get(identifier)
        if song is None:
            raise ControlError(404, "song_not_found", "请先搜索并选择歌曲")
        return song

    def register_songs(self, songs):
        result, seen = [], set()
        for value in songs[:self.MAX_CATALOG] if isinstance(songs, (list, tuple)) else []:
            song = _song(value)
            if song is None or song["id"] in seen:
                continue
            seen.add(song["id"])
            self.catalog.pop(song["id"], None)
            self.catalog[song["id"]] = song
            result.append(copy.deepcopy(song))
        protected = {row["id"] for row in self.queue}
        for identifier in list(self.catalog):
            if len(self.catalog) <= self.MAX_CATALOG:
                break
            if identifier not in protected:
                del self.catalog[identifier]
        return result

    def add(self, song_id, request_id, actor=None, performance=None):
        actor = _actor(actor, strict=True)
        performance = _performance(performance, strict=True)
        identifier = _song_id(song_id)
        if identifier is None:
            raise ControlError(400, "invalid_song", "请选择有效的网易云歌曲")
        requests = self._request(request_id, "add", actor=actor, songId=identifier,
                                 **_performance_request(performance))
        if requests is None:
            return self.snapshot()
        song = self._lookup(identifier)
        if len(self.queue) >= self.MAX_QUEUE:
            raise ControlError(409, "queue_full", "待唱列表最多保留 100 首，请先移除一些歌曲")
        entry_id = uuid.uuid4().hex
        queue = self.queue + [dict(copy.deepcopy(song), entryId=entry_id, requestedBy=actor,
                                  performance=performance)]
        history = self._history_update(self._history, entry_id, song, actor, actor, "queued", performance)
        self._commit(queue=queue, requests=requests, history=history)
        return self.snapshot()

    def remove(self, entry_id, actor=None):
        actor = _actor(actor, strict=True)
        if not _identifier(entry_id):
            raise ControlError(400, "invalid_entry", "请提供有效的待唱条目")
        self.tick()
        if self.command and self.command["status"] in _ACTIVE and self.command.get("entryId") == entry_id:
            raise ControlError(409, "command_in_progress", "正在切换这首歌，请等待结果后再移除")
        queue = [row for row in self.queue if row["entryId"] != entry_id]
        if len(queue) != len(self.queue):
            entry = next(row for row in self.queue if row["entryId"] == entry_id)
            history = self._history_update(self._history, entry_id, _song(entry),
                                           entry.get("requestedBy"), actor, "removed", entry.get("performance"))
            self._commit(queue=queue, history=history, auto_blocked=False)
            self._auto_storage_blocked = False
            self._auto_trajectory = None
        return self.snapshot()

    def move(self, entry_id, direction, request_id, actor=None):
        """Reorder one queue entry against the current server order, atomically."""
        actor = _actor(actor, strict=True)
        if not _identifier(entry_id):
            raise ControlError(400, "invalid_entry", "请提供有效的待唱条目")
        if not isinstance(direction, str) or direction not in ("up", "down", "top"):
            raise ControlError(400, "invalid_direction", "请选择上移、下移或置顶")
        requests = self._request(request_id, "move", actor=actor, entryId=entry_id, direction=direction)
        if requests is None:
            return self.snapshot()
        self.tick()
        if self.command and self.command["status"] in _ACTIVE:
            raise ControlError(409, "command_in_progress", "正在切歌，请等待手机确认后再调整顺序")
        index = next((index for index, row in enumerate(self.queue) if row["entryId"] == entry_id), None)
        if index is None:
            raise ControlError(404, "entry_not_found", "这首歌已不在待唱列表中")
        target = 0 if direction == "top" else max(0, index - 1) if direction == "up" else min(len(self.queue) - 1, index + 1)
        queue = list(self.queue)
        entry = queue.pop(index)
        queue.insert(target, entry)
        # Even a boundary no-op records the request, so a retry after another
        # user's edit cannot unexpectedly move the entry a second time.
        self._commit(queue=queue, requests=requests)
        return self.snapshot()

    def play(self, song_id, request_id, entry_id=None, actor=None, performance=None):
        actor = _actor(actor, strict=True)
        performance = _performance(performance, strict=True)
        identifier = _song_id(song_id)
        if identifier is None:
            raise ControlError(400, "invalid_song", "请选择有效的网易云歌曲")
        if entry_id is not None and not _identifier(entry_id):
            raise ControlError(400, "invalid_entry", "请提供有效的待唱条目")
        requests = self._request(request_id, "play", actor=actor, songId=identifier, entryId=entry_id,
                                 **_performance_request(performance))
        if requests is None:
            return self.snapshot()
        song = self._lookup(identifier)
        entry = next((row for row in self.queue if row["entryId"] == entry_id and row["id"] == identifier), None)
        if entry_id is not None and entry is None:
            raise ControlError(404, "entry_not_found", "这首歌已不在待唱列表中")
        return self._start(_song(entry) if entry else song, requests, entry, actor, performance=performance)

    def next(self, request_id, actor=None):
        actor = _actor(actor, strict=True)
        requests = self._request(request_id, "next", actor=actor)
        if requests is None:
            return self.snapshot()
        if not self.queue:
            raise ControlError(409, "queue_empty", "待唱列表为空，请先添加歌曲")
        entry = self.queue[0]
        return self._start(_song(entry), requests, entry, actor)

    def playback(self, action, request_id, actor=None):
        """Request a desired phone state, never a toggle or browser-only pause."""
        actor = _actor(actor, strict=True)
        if action not in ("pause", "resume"):
            raise ControlError(400, "invalid_playback_action", "不支持的播放控制操作")
        requests = self._request(request_id, action, actor=actor)
        if requests is None:
            return self.snapshot()
        self.tick()
        if self.command and self.command["status"] in _ACTIVE:
            raise ControlError(409, "command_in_progress", "正在控制手机，请等待手机确认结果")
        available, message = self._playback_availability(self.clock())
        if not available:
            raise ControlError(409, "control_unavailable", message)
        expected = "PLAYING" if action == "pause" else "PAUSED"
        if self.sample.get("state") != expected:
            raise ControlError(409, "playback_state_changed", "手机播放状态已变化，请刷新后重新操作")
        now = self.clock()
        command = {"id": uuid.uuid4().hex, "action": action, "status": "pending", "song": None,
                   "track": _track(self.sample), "trigger": "manual",
                   "message": "正在请求暂停手机播放" if action == "pause" else "正在请求继续手机播放",
                   "requestedBy": copy.deepcopy(actor), "operatedBy": copy.deepcopy(actor),
                   "bridgeId": self.bridge_id, "serverSessionId": self.session_id,
                   "issuedAtMs": now, "expiresAtMs": now + self.TIMEOUT_MS,
                   "baseline": copy.deepcopy(self.sample), "receiptAtMs": None}
        previous = self.command or {}
        playing_song = previous.get("playbackSong") if _transport(previous) else (
            previous.get("song") if previous.get("status") == "succeeded" else None)
        if playing_song and self._matches(self.sample, playing_song):
            command["playbackSong"] = copy.deepcopy(playing_song)
        self._commit(command=command, requests=requests)
        # A pause/resume boundary must not look like the song's natural end.
        self._auto_trajectory = None
        return self.snapshot()

    def _start(self, song, requests, entry, actor, trigger="manual", performance=None):
        self.tick()
        if self.command and self.command["status"] in _ACTIVE:
            raise ControlError(409, "command_in_progress", "正在切歌，请等待手机确认结果")
        if not self.available:
            raise ControlError(409, "control_unavailable", self.message)
        now = self.clock()
        entry_id = entry["entryId"] if entry is not None else None
        owner = entry.get("requestedBy") if entry is not None else actor
        performance = _performance(entry.get("performance") if entry is not None else performance)
        command = {"id": uuid.uuid4().hex, "action": "play", "status": "pending", "song": copy.deepcopy(song),
                   "trigger": trigger,
                   "message": "正在请求手机播放", "entryId": entry_id,
                   "requestedBy": copy.deepcopy(owner), "operatedBy": copy.deepcopy(actor),
                   "performance": performance,
                   "bridgeId": self.bridge_id, "serverSessionId": self.session_id,
                   "issuedAtMs": now, "expiresAtMs": now + self.TIMEOUT_MS,
                   "baseline": copy.deepcopy(self.sample), "receiptAtMs": None}
        command["historyId"] = entry_id or command["id"]
        self._commit(command=command, requests=requests, auto_blocked=False if trigger == "manual" else _KEEP)
        self._auto_trajectory = None
        if trigger == "manual":
            self._auto_storage_blocked = False
        return self.snapshot()

    def history(self, actor_id):
        """Return only this account's orders, newest activity first."""
        self.tick()
        if not _identifier(actor_id):
            return []
        return copy.deepcopy([row for row in reversed(self._history) if row["userId"] == actor_id])

    def _connection_availability(self, now):
        if self.bridge_id is None or self.seen_at is None or now - self.seen_at > self.FRESH_MS:
            return False, "采集端未连接或已离线，请检查手机附近的电脑"
        captured = _number((self.sample or {}).get("serverTimeMs"))
        if captured is None or not -250 <= now - captured <= self.FRESH_MS:
            return False, "手机状态已过期，请等待采集端重新连接"
        return True, "手机已连接"

    def _availability(self, now):
        available, message = self._connection_availability(now)
        if not available:
            return available, message
        if not self.capable:
            return False, "采集端尚未启用点歌控制，请更新并重新启动采集端"
        return True, "手机已连接，可以点歌"

    def _playback_availability(self, now):
        available, message = self._connection_availability(now)
        if not available:
            return available, message
        if not self.playback_capable:
            return False, "采集端不支持暂停/继续，请更新并重新启动采集端"
        if (not _track(self.sample) or self.sample.get("active") is not True
                or self.sample.get("state") not in ("PLAYING", "PAUSED")):
            return False, "手机当前没有可控制的播放状态，请在网易云音乐中打开歌曲"
        return True, "手机播放中，可以暂停" if self.sample["state"] == "PLAYING" else "手机已暂停，可以继续播放"

    def _fail(self, message):
        command = dict(self.command, status="failed", message=message)
        self._commit(command=command, auto_blocked=True if command.get("trigger") == "auto" else _KEEP)
        self._auto_trajectory = None

    def tick(self):
        before = self.revision
        now = self.clock()
        available, message = self._availability(now)
        if not available:
            self._auto_trajectory = None
        if self.command and self.command["status"] in _ACTIVE:
            transport = _transport(self.command)
            executable = self._playback_availability(now)[0] if transport else available
            if now >= self.command["expiresAtMs"]:
                self._fail("手机未在 20 秒内确认播放状态，请检查后重新操作" if transport else
                           "手机未在 20 秒内确认开始播放；待唱歌曲已保留，请检查后重试")
            elif self.command["bridgeId"] != self.bridge_id:
                self._fail("采集端已切换，原控制请求已取消，请重新操作")
            elif not executable:
                self._fail("采集端已离线或控制不可用，原控制请求已取消，请重新操作")
            elif transport and _track(self.sample) != self.command["track"]:
                self._fail("手机歌曲已切换，原播放控制请求已取消，请重新操作")
        if (available, message) != (self.available, self.message):
            self.available, self.message = available, message
            self.revision += 1
        return self.revision != before

    def snapshot(self):
        self.tick()
        automatic = self._auto_snapshot()
        state = (automatic["enabled"], automatic["status"], automatic["message"])
        if self._auto_status_cache is not None and self._auto_status_cache != state:
            self.revision += 1
        self._auto_status_cache = state
        playback_available, playback_message = self._playback_availability(self.clock())
        playback_state = self.sample.get("state") if playback_available else None
        playback_status = (playback_available, playback_message, playback_state)
        if self._playback_status_cache is not None and self._playback_status_cache != playback_status:
            self.revision += 1
        self._playback_status_cache = playback_status
        return {"available": self.available, "message": self.message,
                "queue": copy.deepcopy(self.queue), "command": _public_command(self.command),
                "playbackControl": {"available": playback_available, "message": playback_message,
                                    "state": playback_state},
                "autoNext": automatic, "revision": self.revision}

    def _auto_snapshot(self):
        if not self.auto_next_enabled:
            status, message = "off", "自动接唱已关闭"
        elif self._auto_blocked or self._auto_storage_blocked:
            status, message = "blocked", "上次自动接唱未完成，待唱歌曲已保留；请手动点歌或重新开启自动接唱"
        elif self.command and self.command["status"] in _ACTIVE and self.command.get("trigger") == "auto":
            status, message = "pending", "正在自动接唱，等待手机确认播放"
        elif not self.queue:
            status, message = "waiting", "待唱列表为空，添加歌曲后将在本曲结束时接唱"
        elif not self.available:
            status, message = "waiting", "等待采集端连接后确认播放状态"
        elif self.command and self.command["status"] in _ACTIVE:
            status, message = "waiting", "等待当前切歌确认后继续自动接唱"
        elif not self._auto_trajectory:
            status, message = "waiting", "等待可靠歌曲时长与连续播放；也可手动下一首"
        else:
            status = "watching"
            message = "本曲自然结束后自动接唱待唱列表" if self._auto_armed(self._auto_trajectory) else "正在确认连续播放，确认后自动接唱"
        return {"enabled": self.auto_next_enabled, "status": status, "message": message}

    def playback_duration(self, sample, hint=None):
        """Current-song timing for read-only UI reminders, never lyric offsets.

        Share the same checked duration sources as automatic queue advance.
        This accessor does not seed a trajectory or change playback state.
        """
        duration, _ = self._auto_duration(sample, hint)
        return duration

    def _auto_duration(self, sample, hint):
        duration = _number(sample.get("durationMs"))
        if duration is not None and 0 < duration <= 86400000:
            return duration, ("phone", duration)
        command = self.command
        song = (command.get("playbackSong") if _transport(command) else
                command.get("song") if command and command["status"] == "succeeded" else None)
        if song and self._matches(sample, song):
            duration = _number(song.get("durationMs"))
            if duration is not None and 0 < duration <= 86400000:
                return duration, ("command", song["id"], duration)
        if isinstance(hint, dict) and hint.get("provider") == "netease":
            song = _song(hint)
            if song and song["durationMs"] and self._matches(sample, hint):
                return song["durationMs"], ("catalog", song["id"], song["durationMs"], song["title"], song["artist"])
        return None, None

    def _auto_seed(self, sample, captured, position, speed, duration, source):
        if duration is None or position > duration + self.AUTO_END_OVERRUN_MS:
            self._auto_trajectory = None
            return
        self._auto_trajectory = {"cycle": uuid.uuid4().hex, "track": sample["trackKey"],
                                 "duration": duration, "source": source, "speed": speed,
                                 "started": captured, "startPosition": position,
                                 "lastAt": captured, "position": position,
                                 "updated": _number(sample.get("rawUpdatedMs")),
                                 "buffered": False, "bufferedAt": None}

    def _auto_armed(self, trajectory):
        # Both elapsed time and real forward progress are required. Repeated
        # stationary PLAYING positions cannot gradually arm the detector.
        return (trajectory["lastAt"] - trajectory["started"] >= self.AUTO_WATCH_MS
                and (trajectory["position"] - trajectory["startPosition"]) / trajectory["speed"]
                >= self.AUTO_WATCH_MS - self.AUTO_PROGRESS_TOLERANCE_MS)

    def _observe_auto(self, sample, bridge_id, duration_hint, reset=False):
        captured, now = _number(sample.get("serverTimeMs")), self.clock()
        if self._auto_bridge != bridge_id:
            self._auto_bridge, self._auto_last_capture = bridge_id, None
            self._auto_trajectory = None
        if captured is None or not -250 <= now - captured <= self.FRESH_MS or not self.available:
            self._auto_trajectory = None
            return
        if self._auto_last_capture is not None and captured <= self._auto_last_capture:
            return
        self._auto_last_capture = captured
        if (not self.auto_next_enabled or self._auto_blocked or self._auto_storage_blocked
                or self.command and self.command["status"] in _ACTIVE):
            self._auto_trajectory = None
            return
        if reset:
            self._auto_trajectory = None
        previous = self._auto_trajectory
        if sample.get("state") == "BUFFERING" and sample.get("active") is not False:
            if previous and captured - previous["lastAt"] <= self.FRESH_MS:
                previous["buffered"] = True
                if previous["bufferedAt"] is None:
                    previous["bufferedAt"] = captured
            else:
                self._auto_trajectory = None
            return
        position, speed = _number(sample.get("estimatedPositionMs")), _number(sample.get("speed"))
        updated = _number(sample.get("rawUpdatedMs"))
        if (sample.get("state") != "PLAYING" or sample.get("active") is False
                or sample.get("syncStatus") != "estimated" or not isinstance(sample.get("trackKey"), str)
                or not sample["trackKey"] or position is None or position < 0
                or speed is None or not 0 < speed <= 16 or updated is None or updated <= 0):
            self._auto_trajectory = None
            return
        duration, source = self._auto_duration(sample, duration_hint)
        if previous:
            gap = captured - previous["lastAt"]
            fresh = 0 < gap <= self.FRESH_MS
            same_speed = speed == previous["speed"]
            # A phone restart / stale Android anchor must never resemble repeat.
            forward_anchor = previous["updated"] is not None and updated >= previous["updated"]
            changed = sample["trackKey"] != previous["track"]
            restarted = (not changed and updated > previous["updated"]
                         and previous["position"] - position >= 5000)
            if fresh and same_speed and forward_anchor and (changed or restarted):
                # The old song ended before the new opening or the first
                # BUFFERING sample. Waiting for the next song to load must not
                # count as continued playback of the old song.
                opening_ms = position / speed
                ended_at = captured - opening_ms
                if previous["bufferedAt"] is not None:
                    ended_at = min(ended_at, previous["bufferedAt"])
                projected_end = previous["position"] + max(0, ended_at - previous["lastAt"]) * speed
                natural_end = (self._auto_armed(previous) and position <= 5000
                               and updated > previous["updated"]
                               and opening_ms <= gap + 250
                               and -self.AUTO_PROGRESS_TOLERANCE_MS
                               <= projected_end - previous["duration"] <= self.AUTO_END_OVERRUN_MS)
                if natural_end and self.queue:
                    entry = self.queue[0]
                    request_id = "auto-" + previous["cycle"] + "-" + entry["entryId"]
                    self._auto_trajectory = None  # Consume this boundary once.
                    try:
                        requests = self._request(request_id, "auto-next", entryId=entry["entryId"])
                        if requests is not None:
                            self._start(_song(entry), requests, entry, None, trigger="auto")
                    except ControlError:
                        # A failed durable write cannot dispatch a command. Keep
                        # the queue untouched and require explicit recovery.
                        self._auto_storage_blocked = True
                    return
            if (fresh and same_speed and forward_anchor and not changed and not restarted
                    and not previous["buffered"] and source == previous["source"]):
                expected = previous["startPosition"] + (captured - previous["started"]) * speed
                if source and source[0] == "phone":
                    expected = min(expected, duration)
                if (abs(position - expected) <= self.AUTO_PROGRESS_TOLERANCE_MS
                        and position >= previous["position"] - 250
                        and position <= duration + self.AUTO_END_OVERRUN_MS):
                    previous.update(lastAt=captured, position=position, updated=updated)
                    return
        self._auto_seed(sample, captured, position, speed, duration, source)

    def video_prepared(self):
        command = self.command
        if command and not _transport(command) and command['status'] == 'pending' and not command.get('videoPrepared'):
            now = self.clock()
            self._commit(command=dict(command, videoPrepared=True,
                                      issuedAtMs=now, expiresAtMs=now + self.TIMEOUT_MS,
                                      baseline=copy.deepcopy(self.sample),
                                      message='视频搜索完成，等待手机播放'))

    def delivery(self, bridge_id):
        self.tick()
        command = self.command
        available = self._playback_availability(self.clock())[0] if _transport(command) else self.available
        if (not available or not command or command["status"] not in _ACTIVE
                or bridge_id != command["bridgeId"] or command.get("receiptAtMs") is not None):
            return None
        if command["status"] == "pending":
            command = dict(command, status="sent", message=("已发送到采集端，等待手机确认播放状态"
                                                           if _transport(command) else "已发送到采集端，等待手机开始播放"))
            self._commit(command=command)
        # Re-send only the same ID until a receipt; the bridge journals IDs.
        result = {"id": command["id"], "action": command.get("action", "play"),
                  "bridgeId": command["bridgeId"], "serverSessionId": command["serverSessionId"],
                  "issuedAtMs": command["issuedAtMs"], "expiresAtMs": command["expiresAtMs"]}
        key = "track" if _transport(command) else "song"
        result[key] = copy.deepcopy(command[key])
        return result

    @staticmethod
    def _matches(sample, song):
        if not isinstance(sample, dict):
            return False
        track = {"title": sample.get("title"), "artist": sample.get("artist")}
        return bool(ranked_candidates([dict(song, provider="netease")], track))

    def _confirmed(self, sample):
        command = self.command
        barrier = command.get("receiptAtMs")
        captured = _number(sample.get("serverTimeMs"))
        if _transport(command):
            desired = "PAUSED" if command["action"] == "pause" else "PLAYING"
            return (barrier is not None and captured is not None and captured > barrier
                    and sample.get("active") is True and sample.get("state") == desired
                    and _track(sample) == command["track"])
        if (barrier is None or captured is None or captured <= barrier
                or sample.get("state") != "PLAYING" or sample.get("active") is False
                or not self._matches(sample, command["song"])):
            return False
        baseline = command.get("baseline") or {}
        updated, old_updated = _number(sample.get("rawUpdatedMs")), _number(baseline.get("rawUpdatedMs"))
        anchor_changed = updated is not None and updated >= 0 and updated != old_updated
        track = sample.get("trackKey")
        track_changed = isinstance(track, str) and bool(track) and track != baseline.get("trackKey")
        if not (anchor_changed or track_changed):
            return False
        if self._matches(baseline, command["song"]):
            # Same-song requests cannot be confirmed by an unchanged playing
            # session or a normal position update far into the old recording.
            position = _number(sample.get("rawPositionMs"))
            estimated = _number(sample.get("estimatedPositionMs"))
            start_window = max(5000, captured - command["issuedAtMs"] + 3000)
            # Some NetEase modes keep rawPositionMs at zero for minutes. The
            # derived position must also indicate a plausible new beginning.
            if (not anchor_changed or position is None or not 0 <= position <= 5000
                    or estimated is None or not 0 <= estimated <= start_window):
                return False
        return True

    def observe(self, sample, bridge_id, capabilities, receipt=None, duration_hint=None):
        # A resumed connection after a stale gap must not revive an old command.
        self.tick()
        now = self.clock()
        if not isinstance(sample, dict) or not _identifier(bridge_id):
            return None
        had_active_command = bool(self.command and self.command["status"] in _ACTIVE)
        if self.command and self.command["status"] in _ACTIVE and self.command["bridgeId"] != bridge_id:
            self._fail("采集端已切换，原切歌请求已取消，请重新点歌")
        self.bridge_id, self.sample, self.seen_at = bridge_id, copy.deepcopy(sample), now
        self.capable = isinstance(capabilities, (list, tuple)) and self.CAPABILITY in capabilities
        self.playback_capable = isinstance(capabilities, (list, tuple)) and self.PLAYBACK_CAPABILITY in capabilities
        self.tick()
        ack = None
        if (isinstance(receipt, dict) and _identifier(receipt.get("id"))
                and receipt.get("status") in ("dispatched", "failed")):
            # Unknown/old receipts must drain from a bridge's durable journal.
            ack = receipt["id"]
            command = self.command
            if (command and command["id"] == ack and command.get("bridgeId") == bridge_id
                    and command["status"] == "sent"):
                if receipt["status"] == "failed":
                    reason = _text(receipt.get("message"), 200)
                    self._fail(reason or "采集端未能发送切歌请求，请检查手机后重试")
                elif command.get("receiptAtMs") is None:
                    # Clock exchange allows a small future capture time. The
                    # receipt-bearing sample is never sufficient by itself.
                    barrier = max(now, _number(sample.get("serverTimeMs")) or now)
                    self._commit(command=dict(command, receiptAtMs=barrier,
                                              message="手机已收到请求，正在确认歌曲和播放状态"))
        if (self.command and self.command["status"] == "sent" and self._confirmed(sample)):
            if _transport(self.command):
                message = "手机已暂停播放" if self.command["action"] == "pause" else "手机已继续播放"
                self._commit(command=dict(self.command, status="succeeded", message=message))
            elif self.available:
                entry_id = self.command.get("entryId")
                queue = [row for row in self.queue if row["entryId"] != entry_id]
                self._commit(queue=queue, command=dict(self.command, status="succeeded", message="手机已开始播放"))
        self._observe_auto(sample, bridge_id, duration_hint, reset=had_active_command)
        return ack
