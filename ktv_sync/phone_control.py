"""At-most-once dispatch of authenticated, short-lived NetEase controls."""

import asyncio
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import time
import uuid

from .adb import PACKAGE, parse_media_sessions


CAPABILITY = "play-song-v1"
PLAYBACK_CAPABILITY = "playback-control-v1"
CAPABILITIES = (CAPABILITY, PLAYBACK_CAPABILITY)
_SESSION = re.compile(r"^com\.netease\.cloudmusic/(?P<tag>[A-Za-z0-9_.:-]{1,128})/[0-9]+$")
_ID = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_SONG_ID = re.compile(r"^[1-9][0-9]{0,19}$")
_MAX_RECORDS = 256
_MAX_TTL_MS = 30000
_UNCERTAIN = "上次控制结果未确认，已停止自动重试，请检查手机后重新操作。"
_LOG = logging.getLogger("ktv.phone_control")


class PhoneControlError(ValueError):
    """Messages contain no raw device identifiers, commands or subprocess output."""


def _finite(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return 0 <= value <= (1 << 53) - 1 and math.isfinite(value)
    except (ValueError, OverflowError):
        return False


class PhoneCommandExecutor:
    def __init__(self, reader, data_dir, clock=None, timeout=8):
        self.reader = reader
        self.clock = clock or (lambda: time.monotonic() * 1000)
        self.timeout = timeout
        self.directory = Path(data_dir) / "phone-commands"
        self.directory.mkdir(parents=True, exist_ok=True)
        self.records = {}
        self.task = None
        self.sample = None
        self.mapping = None
        self.bridge_id = None
        files = list(self.directory.glob("*.json"))
        if len(files) > _MAX_RECORDS:
            raise PhoneControlError("点歌记录过多，已暂停远程点歌；歌词同步不受影响。")
        for path in sorted(files, key=lambda item: item.stat().st_mtime_ns):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                command_id = record.get("id")
                if not isinstance(command_id, str) or not _ID.fullmatch(command_id) or self._path(command_id) != path:
                    continue
                if record.get("status") == "attempted":
                    record.update(status="failed", message=_UNCERTAIN, acknowledged=False)
                    self._write(record)
                if record.get("status") in ("failed", "dispatched"):
                    self.records[command_id] = record
            except (OSError, ValueError, AttributeError):
                # The file's exclusive existence still prevents replay if its
                # command is delivered again, even after a partial disk write.
                continue

    def _path(self, command_id):
        return self.directory / (hashlib.sha256(command_id.encode()).hexdigest() + ".json")

    def _sync_directory(self):
        try:
            descriptor = os.open(str(self.directory), os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        except OSError:
            pass  # Windows does not expose directory fsync through os.open.

    def _write(self, record):
        path = self._path(record["id"])
        temporary = path.with_suffix("." + uuid.uuid4().hex + ".tmp")
        descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(record, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(str(temporary), str(path))
            self._sync_directory()
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass

    def _prune(self, mapping):
        current = self.clock() + mapping.offset_ms
        for command_id, record in list(self.records.items()):
            expired = (record.get("serverSessionId") != mapping.server_session_id
                       or record.get("expiresAtMs", 0) < current)
            if record.get("acknowledged") and expired:
                self._path(command_id).unlink(missing_ok=True)
                self.records.pop(command_id, None)

    @property
    def receipt(self):
        for record in self.records.values():
            if record.get("status") in ("dispatched", "failed") and not record.get("acknowledged"):
                return {key: record[key] for key in ("id", "status", "message")}
        return None

    def acknowledge(self, command_id):
        record = self.records.get(command_id) if isinstance(command_id, str) else None
        if record and record.get("status") in ("dispatched", "failed") and not record.get("acknowledged"):
            updated = dict(record, acknowledged=True)
            self._write(updated)
            self.records[command_id] = updated
            return True
        return False

    def observe(self, sample, *, bridge_id=None, mapping=None):
        self.sample = dict(sample) if isinstance(sample, dict) else None
        if bridge_id is not None:
            self.bridge_id = bridge_id
        if mapping is not None:
            self.mapping = mapping

    def _validate(self, command, bridge_id, mapping):
        action, song_id = command.get("action"), None
        if action == "play" and isinstance(command.get("song"), dict):
            song_id = command["song"].get("id")
            if isinstance(song_id, bool) or not isinstance(song_id, (int, str)) or not _SONG_ID.fullmatch(str(song_id)):
                raise PhoneControlError("歌曲编号无效，未发送点歌请求。")
        elif action in ("pause", "resume"):
            self._playback_track(command, self.sample)
        else:
            raise PhoneControlError("不支持的手机控制命令。")
        if (command.get("bridgeId") != bridge_id or command.get("serverSessionId") != mapping.server_session_id
                or self.bridge_id != bridge_id or self.mapping.server_session_id != mapping.server_session_id):
            raise PhoneControlError("采集端或服务器会话已经变化，请重新点歌。")
        current = self.clock()
        if (not _finite(mapping.rtt_ms) or mapping.rtt_ms > 2000
                or not _finite(current - mapping.synced_local_ms) or current - mapping.synced_local_ms > 45000):
            raise PhoneControlError("点歌时钟校准已过期，请稍后重新点歌。")
        issued, expiry = command.get("issuedAtMs"), command.get("expiresAtMs")
        mapped_now = current + mapping.offset_ms
        if (not _finite(issued) or not _finite(expiry) or not _finite(mapped_now)
                or not 0 < expiry - issued <= _MAX_TTL_MS or issued > mapped_now + 250 or expiry <= mapped_now):
            raise PhoneControlError("点歌命令已过期或时间无效，请重新点歌。")
        return str(song_id) if song_id is not None else None

    @staticmethod
    def _playback_track(command, sample):
        track = command.get("track")
        if not isinstance(track, dict) or not isinstance(sample, dict):
            raise PhoneControlError("缺少当前歌曲或会话，未发送播放控制。")
        for key in ("trackKey", "title", "artist", "sessionId"):
            value = track.get(key)
            if (not isinstance(value, str) or not value.strip() or len(value) > 512
                    or any(ord(character) < 32 for character in value)
                    or value != sample.get(key)):
                raise PhoneControlError("歌曲或播放会话已变化，未发送播放控制。")
        session = _SESSION.fullmatch(track["sessionId"])
        if (not session or sample.get("active") is not True
                or sample.get("state") not in ("PLAYING", "PAUSED")):
            raise PhoneControlError("当前网易云播放会话不可控制，请检查手机。")
        return session.group("tag")

    async def _playback(self, command, bridge_id, mapping, target):
        serial, _ = target
        tag = self._playback_track(command, self.sample)
        # monitor selects by tag, not package. Require one exact tag across
        # every active package before binding a controller to it; never use
        # global media keys, which might control a different app.
        listing = await self.reader._run("-s", serial, "shell", "cmd", "media_session", "list-sessions", "2>&1")
        rows = []
        for line in listing.splitlines():
            if not line.strip() or line.strip() == "Sessions:":
                continue
            found = re.fullmatch(r"\s*tag=(.*), package=([A-Za-z0-9_.]+)\s*", line)
            if not found:
                raise PhoneControlError("手机不支持可靠的会话控制，请检查 Android 系统。")
            rows.append(found.groups())
        if [package for current_tag, package in rows if current_tag == tag] != [PACKAGE]:
            raise PhoneControlError("网易云控制会话缺失或存在重名，未发送播放控制。")
        dump = await self.reader._run("-s", serial, "shell", "dumpsys", "media_session")
        sessions = parse_media_sessions(dump)
        matching = [session for session in sessions if session.get("sessionId") == command["track"]["sessionId"]]
        if len(matching) != 1:
            raise PhoneControlError("网易云播放会话已变化，未发送播放控制。")
        self._playback_track(command, matching[0])
        self._validate(command, bridge_id, mapping)
        if self._target(self.sample) != target or self.reader._selected != serial:
            raise PhoneControlError("手机连接发生变化，未发送播放控制。")
        # Both words and tag are allowlisted, including before shell quoting.
        # Explicit play/pause remain idempotent even after an uncertain result.
        word = "pause" if command["action"] == "pause" else "play"
        shell = "printf '" + word + "\\nq\\n' | cmd media_session monitor '" + tag + "' 2>&1"
        output = await self.reader._run("-s", serial, "shell", shell)
        if (not re.search(r"(?:V2)?Monitoring session " + re.escape(tag) + r"\.\.\.", output)
                or re.search(r"(?im)^\s*(?:\*+)?(?:error\b|failed\b|no session\b|invalid command\b)|exception|not found|onSessionDestroyed", output)):
            raise PhoneControlError("手机未确认会话控制请求，请检查后重新操作。")
        self._complete(command["id"], "dispatched", "已发送播放控制，等待手机实际状态确认。")

    def _target(self, sample):
        if not isinstance(sample, dict):
            raise PhoneControlError("尚未读取到手机，暂时不能点歌。")
        captured = sample.get("serverTimeMs")
        if not _finite(captured) or not 0 <= self.clock() - captured <= 3000:
            raise PhoneControlError("手机状态已过期，请等待重新连接后点歌。")
        serial, identity = sample.get("serial"), sample.get("deviceIdentity")
        if (not isinstance(serial, str) or not serial or len(serial) > 256
                or not isinstance(identity, str) or not identity.strip() or len(identity) > 256
                or identity.strip().lower() in ("unknown", "null", "0123456789abcdef")):
            raise PhoneControlError("当前手机身份未确认，无法点歌；歌词同步不受影响。")
        return serial, identity

    def _reserve(self, command, mapping):
        self._prune(mapping)
        path = self._path(command["id"])
        if len(list(self.directory.glob("*.json"))) >= _MAX_RECORDS and not path.exists():
            raise PhoneControlError("待确认点歌记录已满，暂时不能接收新点歌。")
        record = {"id": command["id"], "status": "attempted", "message": _UNCERTAIN,
                  "acknowledged": False, "serverSessionId": command.get("serverSessionId"),
                  "expiresAtMs": command.get("expiresAtMs") if _finite(command.get("expiresAtMs")) else 0}
        try:
            descriptor = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            if command["id"] not in self.records:
                record.update(status="failed")
                self._write(record)
                self.records[command["id"]] = record
            return False
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(record, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        self._sync_directory()
        self.records[command["id"]] = record
        return True

    def _complete(self, command_id, status, message):
        record = dict(self.records[command_id], status=status, message=message)
        self._write(record)
        self.records[command_id] = record

    def submit(self, command, *, bridge_id, mapping, sample=None):
        if not isinstance(command, dict) or not isinstance(command.get("id"), str) or not _ID.fullmatch(command["id"]):
            raise PhoneControlError("点歌命令编号无效。")
        if command["id"] in self.records:
            return False
        if self.task is not None and not self.task.done():
            return False
        self.observe(sample if sample is not None else self.sample, bridge_id=bridge_id, mapping=mapping)
        try:
            song_id = self._validate(command, bridge_id, mapping)
            target = self._target(self.sample)
            failure = None
        except PhoneControlError as exc:
            song_id, target, failure = None, None, str(exc)
        if not self._reserve(command, mapping):
            return False
        if failure:
            self._complete(command["id"], "failed", failure)
            return False
        self.task = asyncio.create_task(self._execute(dict(command), bridge_id, mapping, target, song_id))
        def completed(task):
            if not task.cancelled() and task.exception() is not None:
                _LOG.warning("无法保存点歌结果；不会自动重试，请检查本机数据目录。")
        self.task.add_done_callback(completed)
        return True

    async def _execute(self, command, bridge_id, mapping, target, song_id):
        serial, identity = target
        try:
            async def verify():
                async with self.reader._lock:
                    if self.reader._selected != serial or (self.reader._pinned_identity is not None and self.reader._pinned_identity != identity):
                        raise PhoneControlError("手机连接发生变化，未发送点歌命令。")
                    fresh_identity = await self.reader._identity(serial)
                    if fresh_identity != identity:
                        raise PhoneControlError("手机身份发生变化，未发送点歌命令。")
            await asyncio.wait_for(verify(), timeout=min(3, self.timeout))
            self._validate(command, bridge_id, mapping)
            if command["action"] in ("pause", "resume"):
                await asyncio.wait_for(self._playback(command, bridge_id, mapping, target), timeout=self.timeout)
                return
            # am start may take seconds; do not hold the reader lock while it
            # runs, so MediaSession samples continue flowing to the browser.
            output = await asyncio.wait_for(self.reader._run(
                "-s", serial, "shell", "am", "start", "-W", "-a", "android.intent.action.VIEW",
                "-d", "orpheus://song/" + song_id, "-p", "com.netease.cloudmusic", "2>&1"), timeout=self.timeout)
            if (not re.search(r"(?im)^\s*Status:\s*ok\s*$", output)
                    or re.search(r"(?im)\berror\b|exception", output)):
                raise PhoneControlError("网易云未确认打开请求，请检查手机后重新点歌。")
            self._complete(command["id"], "dispatched", "已向网易云发送点歌请求，等待手机实际播放确认。")
        except asyncio.CancelledError:
            self._complete(command["id"], "failed", _UNCERTAIN)
            raise
        except PhoneControlError as exc:
            self._complete(command["id"], "failed", str(exc))
        except Exception:
            self._complete(command["id"], "failed", "手机控制发送失败，请检查手机连接及网易云音乐。")

    async def close(self):
        if self.task is not None:
            if not self.task.done():
                self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
