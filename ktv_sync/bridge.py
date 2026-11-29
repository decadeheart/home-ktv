"""Publish local ADB playback state and dispatch authenticated song requests.

Run with ``python -m ktv_sync.bridge --config path/to/bridge.json``. Tokens
come from a file or KTV_PUBLISH_TOKEN, never a command-line token argument.
"""

import argparse
import asyncio
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import shutil
from time import monotonic
from typing import Any, Dict, Optional
from urllib.parse import urlsplit, urlunsplit
import uuid

import aiohttp

from .adb import AdbReader
from .phone_control import CAPABILITIES, PhoneCommandExecutor, PhoneControlError


LOG = logging.getLogger("ktv.bridge")
_MESSAGES = {
    "auth": "发布凭据被拒绝，请检查 token 文件。",
    "network": "服务器暂时无法连接，稍后自动重试。",
    "clock_stale": "服务器时钟已变化，正在重新校时。",
    "bridge_conflict": "已有另一台电脑正在中继；等待其停止后再连接。",
    "sequence_conflict": "上一个中继会话尚未结束，等待租约释放。",
    "stale_sample": "采样已过期，重新校时并获取最新手机状态。",
    "invalid_payload": "服务器拒绝采样格式，请检查本地与服务器版本。",
    "protocol": "服务器响应格式不兼容，请检查地址与版本。",
    "rate_limit": "服务器暂时限制请求，稍后自动重试。",
    "adb": "暂时无法读取手机，请检查无线 ADB、设备选择和调试授权。",
}


class BridgeError(RuntimeError):
    def __init__(self, code: str):
        self.code = code if isinstance(code, str) and code in _MESSAGES else "protocol"
        super().__init__(_MESSAGES[self.code])


def now_ms() -> float:
    return monotonic() * 1000


def normalize_url(value: str) -> str:
    try:
        parsed = urlsplit(value.strip())
        host = parsed.hostname
        _ = parsed.port
    except (ValueError, AttributeError):
        raise ValueError("服务器地址格式不正确") from None
    if not host or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("服务器地址不能包含凭据、查询参数或片段")
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
        raise ValueError("服务器必须使用 HTTPS；仅本机测试允许 HTTP")
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))


def read_token(token_file: Optional[Path], environ=None) -> str:
    env = os.environ if environ is None else environ
    if token_file is not None:
        try:
            token = Path(token_file).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise ValueError("无法读取 token 文件，请检查路径与权限") from None
    else:
        token = env.get("KTV_PUBLISH_TOKEN", "").strip()
    if not token or any(character.isspace() or ord(character) < 33 for character in token):
        raise ValueError("请通过 --token-file 或 KTV_PUBLISH_TOKEN 提供有效发布凭据")
    return token


def stable_bridge_id(directory: Path, configured: Optional[str] = None) -> str:
    if configured:
        try:
            return str(uuid.UUID(configured))
        except (ValueError, AttributeError):
            raise ValueError("bridgeId 必须是有效 UUID") from None
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "bridge-id"
    try:
        return str(uuid.UUID(path.read_text(encoding="ascii").strip()))
    except FileNotFoundError:
        value = str(uuid.uuid4())
        try:
            descriptor = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="ascii") as handle:
                handle.write(value + "\n")
            return value
        except FileExistsError:
            return str(uuid.UUID(path.read_text(encoding="ascii").strip()))
    except (ValueError, UnicodeError):
        raise ValueError("保存的 bridge-id 无效，请检查本地 data 目录") from None


class HttpTransport:
    def __init__(self, session, base_url: str, token: str):
        self.session = session
        self.base_url = normalize_url(base_url)
        self._headers = {"Authorization": "Bearer " + token}

    async def _request(self, method: str, endpoint: str, payload=None) -> Dict[str, Any]:
        try:
            async with self.session.request(
                method, self.base_url + endpoint, headers=self._headers,
                json=payload, allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=4, connect=2),
            ) as response:
                if response.status in (401, 403):
                    raise BridgeError("auth")
                if response.status == 429:
                    raise BridgeError("rate_limit")
                if 300 <= response.status < 400:
                    # Never forward a publisher token across redirects.
                    raise BridgeError("protocol")
                if response.status >= 500:
                    raise BridgeError("network")
                raw = b""
                while True:
                    chunk = await response.content.read(min(8192, 65537 - len(raw)))
                    if not chunk:
                        break
                    raw += chunk
                    if len(raw) > 65536:
                        raise BridgeError("protocol")
                try:
                    result = json.loads(raw) if raw else {}
                except (ValueError, UnicodeError):
                    raise BridgeError("protocol") from None
                if not isinstance(result, dict):
                    raise BridgeError("protocol")
                if response.status == 409:
                    raise BridgeError(result.get("code", "protocol"))
                if response.status >= 400:
                    raise BridgeError("invalid_payload")
                return result
        except (aiohttp.ClientError, asyncio.TimeoutError):
            # aiohttp exceptions can include URLs and request headers. Never
            # propagate or log their text, response bodies or credentials.
            raise BridgeError("network") from None

    async def clock(self):
        return await self._request("GET", "/api/clock")

    async def publish(self, payload):
        return await self._request("POST", "/api/ingest", payload)


class ClockMapping:
    def __init__(self, offset_ms, rtt_ms, synced_local_ms, server_session_id):
        self.offset_ms = offset_ms
        self.rtt_ms = rtt_ms
        self.synced_local_ms = synced_local_ms
        self.server_session_id = server_session_id


async def synchronize_clock(transport, clock=now_ms) -> ClockMapping:
    samples = []
    last_error = BridgeError("network")
    for _ in range(3):
        before = clock()
        try:
            response = await transport.clock()
        except BridgeError as exc:
            if exc.code == "auth":
                raise
            last_error = exc
            continue
        after = clock()
        server_time = response.get("serverTimeMs")
        session_id = response.get("serverSessionId")
        rtt = after - before
        if (isinstance(server_time, bool) or not isinstance(server_time, (int, float))
                or not math.isfinite(server_time) or server_time < 0
                or not isinstance(session_id, str) or not session_id or len(session_id) > 200
                or not 0 <= rtt <= 2000):
            last_error = BridgeError("clock_stale")
            continue
        samples.append(ClockMapping(server_time - (before + after) / 2, rtt, after, session_id))
    if not samples:
        raise last_error
    # A restart during calibration makes earlier clock samples unusable.
    latest_session = samples[-1].server_session_id
    return min((sample for sample in samples if sample.server_session_id == latest_session), key=lambda sample: sample.rtt_ms)


def make_payload(bridge_id: str, sequence: int, sample: Dict[str, Any], mapping: ClockMapping, current_ms: float):
    captured = sample.get("serverTimeMs")
    if isinstance(captured, bool) or not isinstance(captured, (int, float)) or not math.isfinite(captured):
        raise BridgeError("stale_sample")
    sample_age = current_ms - captured
    clock_age = current_ms - mapping.synced_local_ms
    if not 0 <= sample_age <= 3000:
        raise BridgeError("stale_sample")
    if not 0 <= clock_age <= 45000:
        raise BridgeError("clock_stale")
    public_sample = {key: value for key, value in sample.items()
                     if key not in ("serverTimeMs", "serial", "deviceIdentity", "rawDump")}
    return {
        "schemaVersion": 1, "bridgeId": bridge_id, "sequence": sequence,
        "serverSessionId": mapping.server_session_id,
        "capturedServerTimeMs": captured + mapping.offset_ms,
        "sampleAgeMs": sample_age, "clockRttMs": mapping.rtt_ms,
        "clockAgeMs": clock_age, "sample": public_sample,
    }


def retry_delay(failures: int, code: str) -> float:
    if code == "bridge_conflict":
        return 15.0
    if code == "sequence_conflict":
        return 6.0
    if code in ("protocol", "invalid_payload", "rate_limit"):
        return 30.0
    return float(min(15, 2 ** min(max(0, failures - 1), 4)))


class BridgeRunner:
    def __init__(self, reader, transport, bridge_id: str, interval=0.5, clock=now_ms, sleep=asyncio.sleep, logger=LOG, executor=None):
        self.reader, self.transport, self.bridge_id = reader, transport, bridge_id
        self.interval, self.clock, self.sleep, self.logger = interval, clock, sleep, logger
        self.mapping = None
        self.sequence = 0
        self.last_status = None
        self.executor = executor

    async def step(self):
        if self.mapping is None or self.clock() - self.mapping.synced_local_ms >= 30000:
            self.mapping = await synchronize_clock(self.transport, self.clock)
        try:
            sample = await self.reader.read()
        except asyncio.CancelledError:
            raise
        except Exception:
            raise BridgeError("adb") from None
        self.sequence += 1  # Never reuse a sequence after a lost HTTP response.
        payload = make_payload(self.bridge_id, self.sequence, sample, self.mapping, self.clock())
        if self.executor:
            self.executor.observe(sample, bridge_id=self.bridge_id, mapping=self.mapping)
            payload["controlCapabilities"] = list(CAPABILITIES)
            payload["controlReceipt"] = self.executor.receipt
        response = await self.transport.publish(payload)
        if self.executor:
            try:
                self.executor.acknowledge(response.get("receiptAck"))
                if response.get("command") is not None:
                    self.executor.submit(response["command"], bridge_id=self.bridge_id, mapping=self.mapping, sample=sample)
            except (PhoneControlError, OSError):
                self.logger.warning("点歌控制暂时不可用；播放状态同步继续运行。")
        return payload

    async def close(self):
        if self.executor:
            await self.executor.close()

    async def run(self):
        failures = 0
        while True:
            started = self.clock()
            try:
                await self.step()
                failures = 0
                if self.last_status != "connected":
                    self.logger.info("中继已连接；手机继续独立播放伴奏。")
                self.last_status = "connected"
                delay = max(0.05, self.interval - (self.clock() - started) / 1000)
            except asyncio.CancelledError:
                raise
            except BridgeError as exc:
                if exc.code == "auth":
                    raise
                failures += 1
                if exc.code in ("clock_stale", "stale_sample"):
                    self.mapping = None
                if self.last_status != exc.code:
                    self.logger.warning("%s", _MESSAGES[exc.code])
                self.last_status = exc.code
                delay = retry_delay(failures, exc.code)
            except Exception:
                failures += 1
                if self.last_status != "network":
                    self.logger.warning("%s", _MESSAGES["network"])
                self.last_status = "network"
                delay = retry_delay(failures, "network")
            await self.sleep(delay)


def main(argv=None):
    parser = argparse.ArgumentParser(description="同步本机无线 ADB 歌词状态并接收服务器点歌请求")
    parser.add_argument("--config", type=Path, help="本机 JSON 配置文件")
    parser.add_argument("--url", help="服务器根地址，例如 https://example.com/ktv")
    parser.add_argument("--token-file", type=Path, help="保存发布 token 的本机文件；也可设置 KTV_PUBLISH_TOKEN")
    parser.add_argument("--device", help="目标 ADB serial")
    parser.add_argument("--adb", help="ADB 路径；默认搜索 PATH")
    parser.add_argument("--data-dir", type=Path, help="本机中继身份保存目录")
    parser.add_argument("--poll-interval", type=float, default=0.5)
    args = parser.parse_args(argv)
    try:
        config = {}
        if args.config:
            try:
                config = json.loads(args.config.read_text(encoding="utf-8"))
            except (OSError, ValueError, UnicodeError):
                raise ValueError("无法读取 JSON 配置文件") from None
            if not isinstance(config, dict):
                raise ValueError("配置文件必须是 JSON 对象")
        base_url = normalize_url(args.url or config.get("url", ""))
        token_path = args.token_file or config.get("tokenFilePath") or config.get("tokenFile")
        if token_path:
            token_path = Path(token_path).expanduser()
            if args.config and not args.token_file and not token_path.is_absolute():
                token_path = args.config.resolve().parent / token_path
        token = read_token(token_path)
        directory = args.data_dir or config.get("dataDir") or Path(__file__).resolve().parent.parent / "data"
        directory = Path(directory).expanduser()
        if args.config and config.get("dataDir") and not args.data_dir and not directory.is_absolute():
            directory = args.config.resolve().parent / directory
        bridge_id = stable_bridge_id(directory, config.get("bridgeId"))
        adb_path = args.adb or config.get("adb") or shutil.which("adb") or "/opt/homebrew/bin/adb"
        device = args.device or config.get("device")
        if not math.isfinite(args.poll_interval) or args.poll_interval < 0.25:
            raise ValueError("采样间隔至少为 0.25 秒")
    except (ValueError, OSError, TypeError):
        # Do not interpolate configuration content into errors: malformed
        # input can itself contain a token or credentials.
        parser.error("配置无效；请检查 HTTPS 地址、token 文件、设备参数及本机数据目录")
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    async def run():
        # Python 3.9 binds async primitives to their construction loop.
        reader = AdbReader(adb_path=adb_path, device=device)
        try:
            executor = PhoneCommandExecutor(reader, directory)
        except (PhoneControlError, OSError):
            LOG.warning("点歌控制初始化失败；继续同步播放状态。")
            executor = None
        async with aiohttp.ClientSession(trust_env=False) as session:
            transport = HttpTransport(session, base_url, token)
            runner = BridgeRunner(reader, transport, bridge_id, args.poll_interval, executor=executor)
            try:
                await runner.run()
            finally:
                await runner.close()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        LOG.info("中继已停止。")
    except BridgeError as exc:
        LOG.error("%s", _MESSAGES[exc.code])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
