"""Read-only Android MediaSession sampling with explicit ADB device selection.

All device commands name their serial. No playback, audio, pairing, or routing
commands are issued. Times in the public result are milliseconds; serverTimeMs
belongs to Python's monotonic clock, never the wall clock.
"""

import asyncio
import hashlib
import ipaddress
import math
import re
from time import monotonic as _monotonic
from typing import Any, Dict, List, Optional, Tuple


PACKAGE = "com.netease.cloudmusic"
_BEFORE = "__KTV_UPTIME_BEFORE__"
_AFTER = "__KTV_UPTIME_AFTER__"
_SAMPLE_COMMAND = (
    "printf '" + _BEFORE + "\\n'; cat /proc/uptime; "
    "dumpsys media_session; printf '" + _AFTER + "\\n'; cat /proc/uptime"
)
_STATE_NAMES = {
    0: "NONE", 1: "STOPPED", 2: "PAUSED", 3: "PLAYING",
    4: "FAST_FORWARDING", 5: "REWINDING", 6: "BUFFERING", 7: "ERROR",
    8: "CONNECTING", 9: "SKIPPING_TO_PREVIOUS", 10: "SKIPPING_TO_NEXT",
    11: "SKIPPING_TO_QUEUE_ITEM",
}
_SESSION_HEADER = re.compile(
    r"^(?P<indent>\s*)(?:.+?\s+)?(?P<id>[A-Za-z0-9_.]+/\S+)"
    r"\s+\(userId=\d+\)\s*$"
)


class AdbError(RuntimeError):
    """An actionable connection, device selection, or dump error."""


def _number(value: Optional[str], integer: bool = False) -> Optional[Any]:
    if value is None:
        return None
    try:
        result = int(value.strip()) if integer else float(value.strip())
        return result if math.isfinite(result) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _text(value: Optional[str]) -> Optional[str]:
    if value is None or value.strip().lower() in ("", "null", "none"):
        return None
    return value.strip()


def parse_devices(output: str) -> Dict[str, str]:
    """Preserve unavailable devices so errors can explain authorization/offline."""
    devices = {}
    for line in output.splitlines():
        line = line.strip()
        if not line or line.startswith(("List of devices", "*")):
            continue
        parts = line.split()
        if len(parts) >= 2:
            devices[parts[0]] = parts[1]
    return devices


def _metadata_value(block: str, key: str) -> Optional[str]:
    # Only explicitly named, line-delimited metadata values are trustworthy.
    found = re.search(
        r"^\s*(?:android\.media\.metadata\.)?" + re.escape(key)
        + r"\s*[:=]\s*(.*?)\s*$", block, re.MULTILINE | re.IGNORECASE,
    )
    return _text(found.group(1)) if found else None


def _description_parts(description: str) -> List[str]:
    # A comma inside a version qualifier is not a metadata separator. Plain
    # commas in unquoted titles/artists remain ambiguous and are rejected.
    parts, start, depth = [], 0, 0
    for index, character in enumerate(description):
        if character in "([（【":
            depth += 1
        elif character in ")]）】":
            depth = max(0, depth - 1)
        elif character == "," and depth == 0:
            parts.append(description[start:index].strip())
            start = index + 1
    parts.append(description[start:].strip())
    return parts


def _parse_block(session_id: str, block: str) -> Dict[str, Any]:
    active_match = re.search(r"^\s*active=(true|false)\s*$", block, re.MULTILINE)
    active = active_match.group(1) == "true" if active_match else None
    state_match = re.search(r"^\s*state=PlaybackState\s*\{(.*)$", block, re.MULTILINE)
    fields = state_match.group(1).split("custom actions=", 1)[0] if state_match else ""

    def field(name: str) -> Optional[str]:
        match = re.search(r"(?:^|,\s*)" + re.escape(name) + r"=([^,}]+)", fields)
        return match.group(1).strip() if match else None

    state_value = field("state")
    state = "UNKNOWN"
    if state_value:
        named = re.fullmatch(r"([A-Z_]+)(?:\(\d+\))?", state_value)
        numeric = _number(state_value, integer=True)
        state = named.group(1) if named else _STATE_NAMES.get(numeric, "UNKNOWN")
    title = _metadata_value(block, "TITLE")
    artist = _metadata_value(block, "ARTIST")
    album = _metadata_value(block, "ALBUM")
    media_id = _metadata_value(block, "MEDIA_ID")
    metadata_error = None
    description = re.search(r"^\s*metadata:.*?\bdescription=(.*?)\s*$", block, re.MULTILINE)
    if description and (title is None or artist is None):
        parts = _description_parts(description.group(1))
        if len(parts) in (2, 3):
            title = title or _text(parts[0])
            artist = artist or _text(parts[1])
            # MediaDescription.description is not necessarily an album.
        elif _text(description.group(1)) is not None:
            metadata_error = "歌曲 description 无法无歧义拆分；请保留原始 dump 供诊断。"
    duration = _number(_metadata_value(block, "DURATION"), integer=True)
    duration = duration if duration is not None and duration > 0 else None
    if media_id:
        track_key = PACKAGE + ":id:" + media_id
    elif title:
        digest = hashlib.sha256((title + "\0" + (artist or "")).encode("utf-8")).hexdigest()[:24]
        track_key = PACKAGE + ":meta:" + digest
    else:
        track_key = None
    result = {
        "sessionId": session_id, "trackKey": track_key,
        "title": title, "artist": artist, "album": album,
        "durationMs": duration, "state": state, "active": active,
        "rawPositionMs": _number(field("position"), integer=True),
        "rawUpdatedMs": _number(field("updated"), integer=True),
        "speed": _number(field("speed")),
    }
    if media_id:
        result["mediaId"] = media_id
    if metadata_error:
        result["metadataError"] = metadata_error
    return result


def parse_media_sessions(output: str, package: str = PACKAGE) -> List[Dict[str, Any]]:
    """Parse complete, indentation-bounded sessions, not a fixed line window."""
    lines = output.splitlines()
    sessions = {}
    for index, line in enumerate(lines):
        header = _SESSION_HEADER.match(line)
        if not header:
            continue
        indent = len(header.group("indent"))
        end = index + 1
        while end < len(lines):
            following = lines[end]
            if following.strip() and len(following) - len(following.lstrip()) <= indent:
                break
            end += 1
        block = "\n".join(lines[index + 1:end])
        if re.search(r"^\s*package=" + re.escape(package) + r"\s*$", block, re.MULTILINE):
            # Global-priority summaries can wrap the same actual session.
            # Keep its innermost block rather than treating it as two sessions.
            sessions[header.group("id")] = _parse_block(header.group("id"), block)
    return list(sessions.values())


def choose_session(sessions: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not sessions:
        raise AdbError("未找到网易云音乐 MediaSession；请在手机上打开网易云并开始播放。")

    def rank(session: Dict[str, Any]) -> Tuple[int, int, int]:
        return (
            int(session["active"] is True),
            int(session["state"] == "PLAYING"),
            session["rawUpdatedMs"] if session["rawUpdatedMs"] is not None else -1,
        )

    ordered = sorted(sessions, key=rank, reverse=True)
    if len(ordered) > 1 and rank(ordered[0]) == rank(ordered[1]):
        raise AdbError("存在多个同等优先的网易云会话，无法可靠确定当前播放会话。")
    return dict(ordered[0])


def estimate_position(session: Dict[str, Any], device_time_ms: float) -> Tuple[Optional[float], str, Optional[str]]:
    """Extrapolate only valid anchors in the phone's elapsed-realtime domain."""
    position, updated, speed = (session.get(key) for key in ("rawPositionMs", "rawUpdatedMs", "speed"))
    state, duration = session.get("state"), session.get("durationMs")
    if session.get("active") is False:
        return None, "unavailable", "网易云 MediaSession 当前未激活。"
    if position is None or not math.isfinite(position) or position < 0:
        return None, "unavailable", "MediaSession 未提供有效的播放位置。"
    if duration is not None and position > duration + 3000:
        return None, "unavailable", "上报位置超出歌曲时长，等待新的有效锚点。"
    if state in ("PAUSED", "STOPPED", "BUFFERING"):
        # A pause can legitimately retain an old update time and speed=1.
        return float(min(position, duration) if duration else position), "estimated", None
    if state != "PLAYING":
        return None, "unavailable", "当前播放状态不能用于自动推进歌词：" + str(state)
    if updated is None or updated <= 0 or not math.isfinite(device_time_ms):
        return None, "unavailable", "缺少有效的手机播放时间锚点。"
    if speed is None or not math.isfinite(speed) or not 0 < speed <= 16:
        return None, "unavailable", "播放速度不可用，不能推算当前进度。"
    age = device_time_ms - updated
    if age < -250:
        return None, "unavailable", "播放锚点晚于手机时钟，可能发生了重启或时钟域不一致。"
    if age > 6 * 60 * 60 * 1000:
        return None, "unavailable", "播放锚点已超过 6 小时，停止无限外推。"
    estimated = position + max(0.0, age) * speed
    if duration is not None:
        if estimated > duration + 3000:
            return None, "unavailable", "推算进度已超出歌曲时长，等待应用更新播放锚点。"
        estimated = min(estimated, float(duration))
    return float(estimated), "estimated", None


def parse_clock_sample(output: str, start_ms: float, end_ms: float) -> Tuple[str, float]:
    """Map the device-clock midpoint to the host RTT midpoint, then to receipt."""
    try:
        _, body = output.split(_BEFORE + "\n", 1)
        before_line, body = body.split("\n", 1)
        dump, after = body.rsplit(_AFTER + "\n", 1)
        before = float(before_line.split()[0]) * 1000
        after_time = float(after.strip().split()[0]) * 1000
    except (ValueError, IndexError) as exc:
        raise AdbError("无法读取 /proc/uptime；不能建立手机和 Mac 的单调时钟映射。") from exc
    rtt = end_ms - start_ms
    if not all(math.isfinite(value) for value in (before, after_time, start_ms, end_ms)):
        raise AdbError("手机时钟样本包含无效数值。")
    if before < 0 or after_time < before or rtt < 0:
        raise AdbError("手机时钟倒退或重启；丢弃本次样本并重新采样。")
    if after_time - before > rtt + 100:
        raise AdbError("手机时钟跨度与采样耗时不一致；重新采样。")
    device_mid = (before + after_time) / 2
    device_at_receipt = device_mid + rtt / 2
    return dump, device_at_receipt


class AdbReader:
    def __init__(self, adb_path: str = "/opt/homebrew/bin/adb", device: Optional[str] = None, timeout: float = 4):
        self.adb_path = adb_path
        self.device = device
        self.timeout = timeout
        self._lock = asyncio.Lock()
        self._identities = {}  # type: Dict[str, Optional[str]]
        self._candidate_signature = None  # type: Optional[Tuple[str, ...]]
        self._selected = None  # type: Optional[str]
        self._pinned_identity = None  # type: Optional[str]
        self._reconnect_attempts = {}  # type: Dict[str, float]

    async def _reconnect_known(self, serial: Optional[str]) -> bool:
        """Reconnect only an exact known IP endpoint; never scan, pair or guess."""
        if not serial or ":" not in serial:
            return False
        host, port = serial.rsplit(":", 1)
        try:
            ipaddress.ip_address(host.strip("[]"))
            if not 0 < int(port) <= 65535:
                return False
        except ValueError:
            # USB and mDNS entries remain enumeration-only: support for adb
            # connect service names varies, so do not invent an IP fallback.
            return False
        now = _monotonic()
        if now - self._reconnect_attempts.get(serial, -math.inf) < 5:
            return False
        self._reconnect_attempts[serial] = now
        self._candidate_signature = None
        try:
            await self._run("connect", serial)
        except AdbError:
            # Re-enumeration below is authoritative and produces the familiar
            # offline/unauthorized/no-device message if reconnection failed.
            pass
        return True

    async def _run(self, *args: str) -> str:
        try:
            process = await asyncio.create_subprocess_exec(
                self.adb_path, *args, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise AdbError("找不到 ADB，请检查 --adb 路径：" + self.adb_path) from exc
        except OSError as exc:
            raise AdbError("无法启动 ADB：" + str(exc)) from exc
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=self.timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.communicate()
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise AdbError("ADB 读取超时；请检查手机无线调试和 Wi-Fi 连接。") from exc
        if process.returncode:
            detail = stderr.decode("utf-8", "replace").strip() or stdout.decode("utf-8", "replace").strip()
            raise AdbError("ADB 命令失败：" + detail[:500])
        return stdout.decode("utf-8", "replace").replace("\r\n", "\n")

    async def _identity(self, serial: str) -> Optional[str]:
        identity = (await self._run("-s", serial, "shell", "getprop", "ro.serialno")).strip()
        return None if identity.lower() in ("", "unknown", "null", "0123456789abcdef") else identity

    async def _select_device(self) -> Tuple[str, Optional[str]]:
        devices = parse_devices(await self._run("devices", "-l"))
        known_target = self.device or self._selected
        if known_target and devices.get(known_target) in (None, "offline"):
            if await self._reconnect_known(known_target):
                devices = parse_devices(await self._run("devices", "-l"))
        if self.device:
            status = devices.get(self.device)
            if status != "device":
                raise AdbError("指定设备 " + self.device + " 不可用（" + (status or "未连接") + "）；不会自动切换手机。")
            candidates = [self.device]
        else:
            candidates = sorted(serial for serial, status in devices.items() if status == "device")
            if not candidates:
                detail = ", ".join(serial + "=" + status for serial, status in devices.items()) or "无设备"
                raise AdbError("没有可读取的 Android 设备（" + detail + "）。请连接无线 ADB，并在手机确认调试授权。")
        signature = tuple(candidates)
        if signature != self._candidate_signature:
            identities = await asyncio.gather(*(self._identity(serial) for serial in candidates))
            self._identities = dict(zip(candidates, identities))
            self._candidate_signature = signature
        if self._selected and not self.device and (
            self._pinned_identity is not None or self._selected not in candidates
        ):
            # An automatic initial choice pins the physical phone too. Losing
            # it must not make a different currently-online phone the target.
            same_phone = [serial for serial in candidates
                          if self._pinned_identity is not None
                          and self._identities[serial] == self._pinned_identity]
            if not same_phone:
                raise AdbError("先前选定的手机 " + self._selected + " 已断开；不会自动切换到其他手机。请重新连接原设备。")
            candidates = same_phone
        if len(candidates) > 1:
            identities = [self._identities[serial] for serial in candidates]
            if any(identity is None for identity in identities) or len(set(identities)) != 1:
                choices = ", ".join(candidates)
                raise AdbError("检测到多部手机或无法确认重复入口：" + choices + "。请用 --device <serial> 明确指定。")
        if self._selected not in candidates:
            # Once identities prove duplicates, prefer the IP/USB entry over
            # mDNS and keep that entry stable across subsequent polls.
            self._selected = min(candidates, key=lambda serial: ("_adb-tls-connect" in serial, serial))
        identity = self._identities.get(self._selected)
        if self._pinned_identity is not None and identity != self._pinned_identity:
            raise AdbError("设备入口的硬件身份发生变化；不会自动切换手机，请检查目标设备后重新启动。")
        if identity is not None:
            self._pinned_identity = identity
        return self._selected, identity

    async def read(self) -> Dict[str, Any]:
        async with self._lock:
            try:
                serial, identity = await self._select_device()
                start_ms = _monotonic() * 1000
                output = await self._run("-s", serial, "shell", _SAMPLE_COMMAND)
                end_ms = _monotonic() * 1000
                dump, device_time = parse_clock_sample(output, start_ms, end_ms)
                session = choose_session(parse_media_sessions(dump))
                estimated, status, error = estimate_position(session, device_time)
                if end_ms - start_ms > 2000:
                    estimated, status, error = None, "unavailable", "ADB 往返耗时超过 2 秒，暂不使用此样本同步。"
                session.update({
                    "serial": serial, "deviceIdentity": identity,
                    "estimatedPositionMs": estimated, "serverTimeMs": end_ms,
                    "deviceTimeMs": device_time, "sampleRttMs": end_ms - start_ms,
                    "syncStatus": status,
                })
                if error:
                    session["error"] = error
                return session
            except AdbError:
                # Recheck identities after reconnects, reboot, and failed reads.
                self._candidate_signature = None
                raise
