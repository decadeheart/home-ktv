"""Timed lyrics and anonymous metadata providers; never handles audio or login.

LRCLIB: https://lrclib.net/docs
YRC: https://amll.dev/en/guides/lyric/formats (word times are absolute).
NetEase's public legacy endpoints are not a promised stable API; failures are
reported and local imports remain available. No private tokens are requested.
"""

import asyncio
import json
import math
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import aiohttp


_LRC_TIME = re.compile(r"\[(\d+):([0-5]\d)(?:[.:](\d{1,3}))?\]")
_TAG = re.compile(r"^\[([a-zA-Z]+):([^\]]*)\]\s*$")
_YRC_LINE = re.compile(r"^\[(\d+),(\d+)\](.*)$")
_YRC_WORD = re.compile(r"\((\d+),(\d+),(\d+)\)")
_MAX_TEXT = 2_000_000


class LyricsError(RuntimeError):
    """A provider failed, has no lyrics, or returned an unsupported response."""


def _time_ms(match: re.Match) -> int:
    return ((int(match[1]) * 60 + int(match[2])) * 1000
            + int((match[3] or "0").ljust(3, "0")))


def _finish_lrc(lines: List[dict]) -> List[dict]:
    """Keep simultaneous translation/duet rows together instead of dropping one."""
    merged = []
    for line in sorted(lines, key=lambda x: x["startMs"]):
        if merged and merged[-1]["startMs"] == line["startMs"]:
            if line["text"] and line["text"] not in merged[-1]["text"].split("\n"):
                merged[-1]["text"] = "\n".join(filter(None, [merged[-1]["text"], line["text"]]))
        else:
            merged.append(line)
    for index, line in enumerate(merged):
        line["endMs"] = (merged[index + 1]["startMs"] if index + 1 < len(merged)
                         else line["startMs"] + 8000)
    return merged


def parse_lyrics(text: str, filename: str = "lyrics.lrc") -> Dict[str, Any]:
    """Parse LRC, real NetEase YRC, or untimed text into browser-ready records.

    LRC [offset:+500] moves the file's timestamps 500 ms earlier. It is applied
    here exactly once; fileOffsetMs is informational, not a second UI offset.
    Plain text has null times; callers must not fabricate synchronized playback.
    """
    if not isinstance(text, str) or len(text) > _MAX_TEXT:
        raise ValueError("歌词必须是小于 2 MB 的文本")
    raw_lines = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    metadata = {}
    warnings = []
    for raw in raw_lines:
        tag = _TAG.fullmatch(raw.strip())
        if tag:
            metadata[tag[1].lower()] = tag[2].strip()
    try:
        offset = int(metadata.get("offset", "0"))
    except ValueError:
        offset = 0
        warnings.append("文件 offset 无效，已按 0 处理")

    result = {"format": "plain", "lines": [], "source": Path(filename).name,
              "provider": "local", "metadata": metadata, "fileOffsetMs": offset,
              "warnings": warnings}
    is_yrc = any(_YRC_LINE.match(raw.strip()) for raw in raw_lines)
    if is_yrc:
        for raw in raw_lines:
            match = _YRC_LINE.match(raw.strip())
            if not match:
                continue  # Includes NetEase's optional JSON credits headers.
            start, duration, body = int(match[1]), int(match[2]), match[3]
            end = start + duration
            tokens = list(_YRC_WORD.finditer(body))
            words = []
            valid = bool(tokens) and not body[:tokens[0].start()].strip()
            previous = start
            for index, token in enumerate(tokens):
                word_start, word_duration = int(token[1]), int(token[2])
                word_end = word_start + word_duration
                word_text = body[token.end():tokens[index + 1].start() if index + 1 < len(tokens) else len(body)]
                if word_start < previous or word_start < start or word_end > end or int(token[3]) != 0:
                    valid = False
                previous = word_start
                words.append({"startMs": max(0, word_start - offset),
                              "endMs": max(0, word_end - offset), "text": word_text})
            line = {"startMs": max(0, start - offset), "endMs": max(0, end - offset),
                    "text": _YRC_WORD.sub("", body).strip()}
            if valid:
                line["words"] = words
            elif tokens:
                warnings.append("YRC 逐字时间不在该行范围内或格式不支持，已降级为逐行显示")
            result["lines"].append(line)
        result["lines"].sort(key=lambda line: line["startMs"])
        result["format"] = "yrc"
    else:
        for raw in raw_lines:
            raw = raw.strip()
            cursor = 0
            stamps = []
            while True:
                match = _LRC_TIME.match(raw, cursor)
                if not match:
                    break
                stamps.append(_time_ms(match))
                cursor = match.end()
            for stamp in stamps:
                result["lines"].append({"startMs": max(0, stamp - offset), "text": raw[cursor:].strip()})
        if result["lines"]:
            result["lines"] = _finish_lrc(result["lines"])
            result["format"] = "lrc"
        else:
            result["lines"] = [{"startMs": None, "endMs": None, "text": raw.strip()}
                               for raw in raw_lines if raw.strip() and not _TAG.fullmatch(raw.strip())]
            if result["lines"]:
                warnings.append("未找到有效时间戳；只能显示文本，无法自动同步")
    # Repeated malformed rows should not flood the interface.
    result["warnings"] = list(dict.fromkeys(warnings))
    return result


class LyricsManager:
    """Search NetEase, then LRCLIB on failure/empty results; select elsewhere."""

    def __init__(self, data_dir: Path):
        self.cache_dir = Path(data_dir) / "lyrics-cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.last_errors: List[str] = []
        self._lock = asyncio.Lock()
        self._next_request = 0.0
        self._blocked_until: Dict[str, float] = {}

    async def _request(self, provider: str, path: str, params: Optional[dict] = None):
        base = {"netease": "https://music.163.com", "lrclib": "https://lrclib.net"}[provider]
        headers = {"User-Agent": "KTVLyricsSync/0.1 (personal local lyrics display)",
                   "Accept": "application/json"}
        if provider == "netease":
            headers["Referer"] = "https://music.163.com/"
        async with self._lock:
            blocked = self._blocked_until.get(provider, 0) - time.monotonic()
            if blocked > 0:
                raise LyricsError(f"{provider} 请求过于频繁，请在 {math.ceil(blocked)} 秒后重试")
            await asyncio.sleep(max(0.0, self._next_request - time.monotonic()))
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12),
                                                 headers=headers, trust_env=True) as session:
                    async with session.get(base + path, params=params) as response:
                        if response.status == 429:
                            try:
                                retry = max(1, float(response.headers.get("Retry-After", "60")))
                            except ValueError:
                                retry = 60
                            self._blocked_until[provider] = time.monotonic() + retry
                        if response.status != 200:
                            raise LyricsError(f"{provider} 返回 HTTP {response.status}，可稍后重试或导入本地歌词")
                        body = bytearray()
                        async for chunk in response.content.iter_chunked(65536):
                            body.extend(chunk)
                            if len(body) > _MAX_TEXT:
                                raise LyricsError(f"{provider} 响应过大")
                        return json.loads(body)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                raise LyricsError(f"{provider} 网络请求失败：{type(exc).__name__}") from exc
            finally:
                self._next_request = time.monotonic() + 0.3

    async def search_songs(self, query: str) -> List[dict]:
        """Search playable NetEase IDs only; lyric fallback IDs are not songs."""
        query = query.strip()
        if not query:
            return []
        response = await self._request("netease", "/api/cloudsearch/pc", {
            "s": query, "type": 1, "offset": 0, "limit": 20})
        if (not isinstance(response, dict) or response.get("code") != 200
                or not isinstance(response.get("result", {}), dict)):
            raise LyricsError("网易云搜索暂时不可用，请稍后重试")
        rows = response.get("result", {}).get("songs", [])
        if not isinstance(rows, list):
            raise LyricsError("网易云搜索结果格式异常")
        candidates = []
        for row in rows:
            if not isinstance(row, dict) or not re.fullmatch(r"[1-9][0-9]{0,19}", str(row.get("id", ""))):
                continue
            artists = row.get("ar", row.get("artists", []))
            record_album = row.get("al", row.get("album", {}))
            if not isinstance(artists, list) or not isinstance(record_album, dict):
                continue
            name = row.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            candidates.append({"provider": "netease", "id": str(row["id"]),
                               "title": name,
                               "artist": "/".join(a["name"] for a in artists
                                                  if isinstance(a, dict) and isinstance(a.get("name"), str)),
                               "album": record_album.get("name", ""),
                               "durationMs": row.get("dt", row.get("duration")),
                               "aliases": row.get("alia", row.get("alias", [])),
                               "hasSyncedLyrics": None,
                               "source": "https://music.163.com/#/song?id=" + str(row["id"])})
        return candidates

    async def search(self, title: str, artist: str, album: Optional[str] = None,
                     duration_ms: Optional[int] = None) -> List[dict]:
        title, artist = title.strip(), artist.strip()
        if not title:
            return []
        self.last_errors = []
        try:
            candidates = await self.search_songs(" ".join(filter(None, [title, artist])))
            if candidates:
                return candidates
        except LyricsError as exc:
            self.last_errors.append(str(exc))
        try:
            params = {"track_name": title}
            if artist:
                params["artist_name"] = artist
            # Album/duration are retained for caller-side ranking. Restricting the
            # search by album can hide the same recording on a compilation.
            response = await self._request("lrclib", "/api/search", params)
            if not isinstance(response, list):
                raise LyricsError("LRCLIB 返回了无法识别的搜索结果")
            candidates = []
            for row in response:
                if not isinstance(row, dict) or not str(row.get("id", "")).isdigit():
                    continue
                seconds = row.get("duration")
                candidates.append({"provider": "lrclib", "id": str(row["id"]),
                                   "title": row.get("trackName", ""), "artist": row.get("artistName", ""),
                                   "album": row.get("albumName", ""),
                                   "durationMs": round(seconds * 1000) if isinstance(seconds, (int, float)) and math.isfinite(seconds) else None,
                                   "hasSyncedLyrics": bool(row.get("syncedLyrics")),
                                   "instrumental": bool(row.get("instrumental")),
                                   "source": "https://lrclib.net/api/get/" + str(row["id"])})
            return candidates
        except LyricsError as exc:
            self.last_errors.append(str(exc))
        raise LyricsError("；".join(self.last_errors))

    async def fetch(self, candidate: dict) -> dict:
        provider, record_id = candidate.get("provider"), str(candidate.get("id", ""))
        if provider not in ("netease", "lrclib") or not record_id.isdigit():
            raise ValueError("无效的歌词来源或歌曲 ID")
        cache_path = self.cache_dir / (provider + "-" + record_id + ".json")
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if cached.get("cacheVersion") == 1 and isinstance(cached.get("lines"), list):
                return cached
        except (OSError, ValueError, AttributeError):
            pass
        instrumental = False
        if provider == "netease":
            response = await self._request("netease", "/api/song/lyric", {
                "id": record_id, "lv": -1, "kv": -1, "tv": -1})
            if not isinstance(response, dict) or response.get("code") != 200:
                raise LyricsError("网易云未返回可用歌词")
            yrc = response.get("yrc") or {}
            lrc = response.get("lrc") or {}
            text = (yrc.get("lyric") if isinstance(yrc, dict) else None) or (lrc.get("lyric") if isinstance(lrc, dict) else None)
            instrumental = bool(response.get("nolyric"))
        else:
            response = await self._request("lrclib", "/api/get/" + record_id)
            if not isinstance(response, dict):
                raise LyricsError("LRCLIB 未返回可用歌词")
            text = response.get("syncedLyrics") or response.get("plainLyrics")
            instrumental = bool(response.get("instrumental"))
        if not text and not instrumental:
            raise LyricsError("这首歌曲的来源暂无歌词，可选择其他版本或导入本地 LRC / YRC")
        parsed = parse_lyrics(text or "")
        parsed.update({"provider": provider, "id": record_id,
                       "source": candidate.get("source", provider), "title": candidate.get("title", ""),
                       "artist": candidate.get("artist", ""), "album": candidate.get("album", ""),
                       "durationMs": candidate.get("durationMs"), "instrumental": instrumental,
                       "cacheVersion": 1})
        duration = candidate.get("durationMs")
        if parsed["format"] == "lrc" and parsed["lines"] and isinstance(duration, (int, float)):
            last = parsed["lines"][-1]
            if duration > last["startMs"]:
                last["endMs"] = duration
        temp = cache_path.with_suffix(".tmp")
        temp.write_text(json.dumps(parsed, ensure_ascii=False), encoding="utf-8")
        temp.replace(cache_path)
        return parsed
