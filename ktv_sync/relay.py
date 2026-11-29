"""Validate the private Mac-to-server playback relay, without reading devices.

The HTTP layer authenticates the publisher before calling ``accept``. Bridge
monotonic clocks are unrelated to the server's clock: only the explicitly
mapped capturedServerTimeMs anchor is used. Neither audio nor ADB addresses
are accepted into the public playback state.
"""

import math
import re
from typing import Any, Dict, Optional


MAX_SAMPLE_AGE_MS = 3000
MAX_FUTURE_MS = 250
MAX_CLOCK_AGE_MS = 45000
MAX_CLOCK_RTT_MS = 2000
LEASE_MS = 5000
_MAX_SAFE_NUMBER = (1 << 53) - 1
_MAX_TRACK_MS = 24 * 60 * 60 * 1000
_BRIDGE_ID = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_STATES = frozenset({
    "NONE", "STOPPED", "PAUSED", "PLAYING", "FAST_FORWARDING", "REWINDING",
    "BUFFERING", "ERROR", "CONNECTING", "SKIPPING_TO_PREVIOUS",
    "SKIPPING_TO_NEXT", "SKIPPING_TO_QUEUE_ITEM", "UNKNOWN",
})


class RelayError(ValueError):
    def __init__(self, status: int, message: str, code: str = "invalid_payload"):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


def _number(value: Any, name: str, minimum: float, maximum: float,
            nullable: bool = False) -> Optional[float]:
    if nullable and value is None:
        return None
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not minimum <= value <= maximum or not math.isfinite(value)):
        raise RelayError(400, name + " 必须是有效范围内的有限数值")
    return value


def _text(value: Any, name: str, maximum: int = 512) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > maximum or "\x00" in value:
        raise RelayError(400, name + " 必须是长度受限的文本")
    return value.strip() or None


def _normalize_sample(sample: Any, captured_ms: float) -> Dict[str, Any]:
    if not isinstance(sample, dict):
        raise RelayError(400, "sample 必须是播放状态对象")
    state = sample.get("state")
    if not isinstance(state, str) or state not in _STATES:
        raise RelayError(400, "不支持的播放状态")
    sync_status = sample.get("syncStatus")
    if not isinstance(sync_status, str) or sync_status not in ("estimated", "unavailable"):
        raise RelayError(400, "不支持的同步状态")
    active = sample.get("active")
    if active is not None and not isinstance(active, bool):
        raise RelayError(400, "active 必须是布尔值或 null")
    speed = _number(sample.get("speed"), "speed", -16, 16, nullable=True)
    duration = _number(sample.get("durationMs"), "durationMs", 1, _MAX_TRACK_MS, nullable=True)
    position = _number(sample.get("estimatedPositionMs"), "estimatedPositionMs", 0,
                       _MAX_TRACK_MS, nullable=True)
    raw_position = _number(sample.get("rawPositionMs"), "rawPositionMs", -1,
                           _MAX_TRACK_MS, nullable=True)
    raw_updated = _number(sample.get("rawUpdatedMs"), "rawUpdatedMs", -1,
                          _MAX_SAFE_NUMBER, nullable=True)
    sample_rtt = _number(sample.get("sampleRttMs"), "sampleRttMs", 0, 60000, nullable=True)
    if sync_status == "estimated":
        if position is None or active is False or state not in ("PLAYING", "PAUSED", "STOPPED", "BUFFERING"):
            raise RelayError(400, "同步状态与播放位置不一致")
        if state == "PLAYING" and (speed is None or speed <= 0):
            raise RelayError(400, "播放中的同步样本必须有有效的正播放速度")
        if sample_rtt is not None and sample_rtt > 2000:
            raise RelayError(400, "ADB 采样耗时过长，不能作为同步样本")
        if duration is not None and position > duration:
            raise RelayError(400, "播放位置超出歌曲时长")
    else:
        # Never promote a failed phone-clock estimate into an active anchor.
        position = None
    result = {
        "serverTimeMs": captured_ms,
        "serial": "本地采集端",
        "state": state, "active": active, "speed": speed if speed is not None else 0,
        "syncStatus": sync_status, "durationMs": duration,
        "estimatedPositionMs": position, "rawPositionMs": raw_position,
        "rawUpdatedMs": raw_updated, "sampleRttMs": sample_rtt,
    }
    for key in ("trackKey", "title", "artist", "album", "sessionId"):
        result[key] = _text(sample.get(key), key)
    for key in ("error", "metadataError"):
        text = _text(sample.get(key), key, maximum=1000)
        if text:
            result[key] = text
    return result


class RelayReceiver:
    """Single live source, with an atomic synchronous validation/lease update.

    Sequence numbers increase within a live lease. After five seconds without
    an accepted sample, a restarted bridge may start its sequence from one;
    timestamps must still be fresh, so old captured requests cannot renew it.
    Callers must not await between ``accept`` and applying its returned sample.
    """

    def __init__(self):
        self.active_bridge_id: Optional[str] = None
        self.last_received_ms: Optional[float] = None
        self.last_sequence: Optional[int] = None
        self.last_captured_ms: Optional[float] = None
        self._server_session_id: Optional[str] = None

    def accept(self, payload: Any, now_ms: float, server_session_id: str) -> Dict[str, Any]:
        _number(now_ms, "server now", 0, _MAX_SAFE_NUMBER)
        if not isinstance(payload, dict):
            raise RelayError(400, "请求必须是 JSON 对象")
        version = payload.get("schemaVersion")
        if type(version) is not int or version != 1:
            raise RelayError(400, "不支持的中继协议版本")
        bridge_id = payload.get("bridgeId")
        if not isinstance(bridge_id, str) or not _BRIDGE_ID.fullmatch(bridge_id):
            raise RelayError(400, "bridgeId 必须是 8–128 位字母、数字、连字符或下划线")
        sequence = payload.get("sequence")
        if type(sequence) is not int or not 1 <= sequence <= _MAX_SAFE_NUMBER:
            raise RelayError(400, "sequence 必须是有效的正整数")
        supplied_session = payload.get("serverSessionId")
        if not isinstance(supplied_session, str) or len(supplied_session) > 128:
            raise RelayError(400, "serverSessionId 必须是有效的时钟会话标识")
        if not server_session_id or supplied_session != server_session_id:
            raise RelayError(409, "服务已重启或时钟会话变化，请重新校准时钟", "clock_stale")
        captured = _number(payload.get("capturedServerTimeMs"), "capturedServerTimeMs", 0, _MAX_SAFE_NUMBER)
        local_age = _number(payload.get("sampleAgeMs"), "sampleAgeMs", 0, _MAX_SAFE_NUMBER)
        clock_age = _number(payload.get("clockAgeMs"), "clockAgeMs", 0, _MAX_SAFE_NUMBER)
        clock_rtt = _number(payload.get("clockRttMs"), "clockRttMs", 0, _MAX_SAFE_NUMBER)
        if clock_age > MAX_CLOCK_AGE_MS or clock_rtt > MAX_CLOCK_RTT_MS:
            raise RelayError(409, "时钟校准过期或延迟过高，请重新校准", "clock_stale")
        server_age = now_ms - captured
        if local_age > MAX_SAMPLE_AGE_MS or server_age > MAX_SAMPLE_AGE_MS or server_age < -MAX_FUTURE_MS:
            raise RelayError(409, "播放样本过旧或时钟超前，请重新采样", "stale_sample")

        # Validate the full sample before changing ownership or watermarks.
        sample = _normalize_sample(payload.get("sample"), captured)
        same_server = self._server_session_id == server_session_id
        lease_live = (same_server and self.last_received_ms is not None
                      and 0 <= now_ms - self.last_received_ms < LEASE_MS)
        if lease_live:
            if bridge_id != self.active_bridge_id:
                raise RelayError(409, "已有另一台 Mac 正在发送播放状态，请先停止原中继", "bridge_conflict")
            if sequence <= self.last_sequence:
                raise RelayError(409, "重复或乱序的播放样本已被拒绝", "sequence_conflict")
            if captured < self.last_captured_ms:
                raise RelayError(409, "播放样本时间倒退，请重新采样", "stale_sample")

        self._server_session_id = server_session_id
        self.active_bridge_id = bridge_id
        self.last_received_ms = now_ms
        self.last_sequence = sequence
        self.last_captured_ms = captured
        return sample
