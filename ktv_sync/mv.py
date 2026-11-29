"""Best-effort anonymous MV metadata; video bytes go directly to the browser.

NetEase's legacy public APIs are not a stable developer API. A missing or
restricted video is a normal result; this module never handles login, proxies
video, or retries around an explicit playback restriction.
"""

import asyncio
import copy
import json
import math
import re
import time
from collections import OrderedDict
from urllib.parse import urlsplit, urlunsplit

import aiohttp

from .matching import ranked_candidates


TOTAL_TIMEOUT = 18.0
_MAX_BODY = 1_000_000
_MAX_CACHE = 128
_BASE = "https://music.163.com"
_ID = re.compile(r"[1-9][0-9]{0,19}\Z")
_CDN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+vod\.126\.net\Z")


def _id(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    value = str(value)
    return value if _ID.fullmatch(value) else None


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if math.isfinite(value) and 0 < value <= 86400000 else None
    except (OverflowError, ValueError):
        return None


def _text(value, limit=300):
    if not isinstance(value, str) or len(value) > limit:
        return ""
    return " ".join(value.split())


def video_url(value):
    """Upgrade only recognized NetEase video URLs, preserving their signature."""
    if (not isinstance(value, str) or len(value) > 4096
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)
            or "\\" in value):
        return None
    try:
        parts = urlsplit(value)
        hostname = parts.hostname or ""
        if (parts.scheme not in ("http", "https") or parts.username is not None
                or parts.password is not None or not _CDN.fullmatch(hostname)
                or parts.port not in (None, 80 if parts.scheme == "http" else 443)
                or parts.fragment or not parts.path.lower().endswith(".mp4")):
            return None
        return urlunsplit(("https", hostname, parts.path, parts.query, ""))
    except ValueError:
        return None


def _record(row, mv=False):
    if not isinstance(row, dict) or not _id(row.get("id")):
        return None
    artists = row.get("artists") if mv else row.get("ar", row.get("artists"))
    if isinstance(artists, list):
        names = [_text(artist.get("name")) for artist in artists[:20] if isinstance(artist, dict)]
        artist = "/".join(name for name in names if name)
    else:
        artist = _text(row.get("artistName")) if mv else ""
    album = row.get("al", row.get("album", {}))
    aliases = row.get("alia", row.get("alias", []))
    if not isinstance(aliases, list):
        aliases = []
    return {"provider": "netease", "id": _id(row["id"]),
            "title": _text(row.get("name")), "artist": artist,
            "album": _text(album.get("name")) if isinstance(album, dict) else "",
            "durationMs": _number(row.get("dt", row.get("duration"))),
            "aliases": [_text(alias) for alias in aliases[:20] if _text(alias)],
            "mvId": _id(row.get("mv", row.get("mvid")))}


def _result(status, message, identifier=None, match=None):
    return {"status": status, "provider": "netease", "id": identifier,
            "url": None, "title": "", "artist": "", "durationMs": None,
            "source": _BASE + "/#/mv?id=" + identifier if identifier else None,
            "message": message, "match": match}


class MVManager:
    """Resolve one current song, with bounded in-memory TTL cache and coalescing.

    ``requester(path, params)`` and the monotonic ``clock`` are test seams.
    ``data_dir`` is accepted for application consistency; nothing is saved there.
    """

    def __init__(self, data_dir=None, *, requester=None, clock=time.monotonic):
        self._requester = requester
        self._clock = clock
        self._cache = OrderedDict()
        self._inflight = {}
        self._session = None
        self._lock = asyncio.Lock()
        self._next_request = 0.0
        self._blocked_until = 0.0
        self._closed = False

    async def close(self):
        self._closed = True
        tasks = list(self._inflight.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._session is not None:
            await self._session.close()
            self._session = None
        self._cache.clear()

    async def _request(self, path, params):
        if self._requester is not None:
            return await self._requester(path, params)
        async with self._lock:
            if self._closed or self._clock() < self._blocked_until:
                raise RuntimeError("MV provider temporarily unavailable")
            await asyncio.sleep(max(0.0, self._next_request - self._clock()))
            if self._session is None:
                self._session = aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=6), trust_env=True,
                    cookie_jar=aiohttp.DummyCookieJar(),
                    headers={"User-Agent": "KTVLyricsSync/0.1 (personal MV display)",
                             "Referer": _BASE + "/", "Accept": "application/json"})
            try:
                async with self._session.get(_BASE + path, params=params, allow_redirects=False) as response:
                    if response.status == 429:
                        self._blocked_until = self._clock() + 60
                    if response.status != 200:
                        raise RuntimeError("MV metadata request failed")
                    body = bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        body.extend(chunk)
                        if len(body) > _MAX_BODY:
                            raise ValueError("MV metadata response too large")
                    result = json.loads(body)
                    if not isinstance(result, dict) or result.get("code") != 200:
                        raise ValueError("MV metadata unavailable")
                    return result
            finally:
                self._next_request = self._clock() + .3

    async def resolve(self, track, candidate=None):
        if self._closed:
            return _result("unavailable", "MV 服务暂时不可用")
        if not isinstance(track, dict):
            return _result("not_found", "等待歌曲信息")
        clean = {"title": _text(track.get("title")), "artist": _text(track.get("artist")),
                 "album": _text(track.get("album")), "durationMs": _number(track.get("durationMs"))}
        if not clean["title"] or not clean["artist"]:
            return _result("not_found", "等待歌曲信息")
        safe_candidate = None
        if (isinstance(candidate, dict) and candidate.get("provider") == "netease"
                and _id(candidate.get("id")) and ranked_candidates([candidate], clean)):
            safe_candidate = {"id": _id(candidate["id"])}
        key = json.dumps([clean, safe_candidate], ensure_ascii=False, sort_keys=True)
        now = self._clock()
        cached = self._cache.get(key)
        if cached is not None and cached[0] > now:
            self._cache.move_to_end(key)
            return copy.deepcopy(cached[1])
        self._cache.pop(key, None)
        if key not in self._inflight:
            if len(self._inflight) >= 16:
                return _result("unavailable", "MV 查询繁忙，请稍后重试")
            self._inflight[key] = asyncio.create_task(self._resolve_cached(key, clean, safe_candidate))
        return copy.deepcopy(await asyncio.shield(self._inflight[key]))

    async def _resolve_cached(self, key, track, candidate):
        try:
            try:
                result = await asyncio.wait_for(self._resolve(track, candidate), TOTAL_TIMEOUT)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, TypeError, KeyError, RuntimeError):
                result = _result("unavailable", "MV 暂时不可用，继续显示歌词")
            ttl = result.pop("_ttl", 90 if result["status"] == "not_found" else 20)
            self._cache[key] = (self._clock() + ttl, copy.deepcopy(result))
            self._cache.move_to_end(key)
            while len(self._cache) > _MAX_CACHE:
                self._cache.popitem(last=False)
            return result
        finally:
            self._inflight.pop(key, None)

    async def _json(self, path, params):
        result = await self._request(path, params)
        if not isinstance(result, dict) or result.get("code") != 200:
            raise ValueError("MV metadata unavailable")
        return result

    async def _resolve(self, track, candidate):
        visited = set()
        if candidate:
            response = await self._json("/api/song/detail", {
                "id": candidate["id"], "ids": json.dumps([int(candidate["id"])])})
            songs = response.get("songs")
            if not isinstance(songs, list):
                raise ValueError("Invalid song detail")
            for raw in songs[:20]:
                song = _record(raw)
                if (song and song["id"] == candidate["id"]
                        and ranked_candidates([song], track) and song["mvId"]):
                    visited.add(song["mvId"])
                    video = await self._video(song["mvId"], track, "linked")
                    if video["status"] != "not_found":
                        return video
        query = track["title"] + " " + track["artist"]
        response = await self._json("/api/cloudsearch/pc", {"s": query, "type": 1, "offset": 0, "limit": 20})
        result = response.get("result", {})
        if not isinstance(result, dict) or not isinstance(result.get("songs", []), list):
            raise ValueError("Invalid song search")
        songs = [_record(row) for row in result.get("songs", [])[:20]]
        for song in ranked_candidates([row for row in songs if row], track)[:4]:
            if song["mvId"] and song["mvId"] not in visited:
                visited.add(song["mvId"])
                video = await self._video(song["mvId"], track, "search")
                if video["status"] != "not_found":
                    return video
        # MV search may provide a matching official video even when song.mv=0.
        # A known restricted association above returns unavailable immediately.
        response = await self._json("/api/cloudsearch/pc", {"s": query, "type": 1004, "offset": 0, "limit": 20})
        result = response.get("result", {})
        if not isinstance(result, dict) or not isinstance(result.get("mvs", []), list):
            raise ValueError("Invalid MV search")
        videos = [_record(row, mv=True) for row in result.get("mvs", [])[:20]]
        for video in ranked_candidates([row for row in videos if row], track)[:3]:
            if video["id"] not in visited:
                visited.add(video["id"])
                resolved = await self._video(video["id"], track, "search")
                if resolved["status"] != "not_found":
                    return resolved
        return _result("not_found", "暂无匹配 MV")

    async def _video(self, identifier, track, match):
        response = await self._json("/api/mv/detail", {"id": identifier, "type": "mp4"})
        raw = response.get("data")
        video = _record(raw, mv=True)
        # The linked ID is strong evidence, but still reject wrong artist/title
        # or explicit live/remix versions. Do not reject MV intro/outro length.
        if (video is None or video["id"] != identifier
                or not ranked_candidates([video], dict(track, durationMs=None))):
            return _result("not_found", "暂无匹配 MV")
        response = await self._json("/api/song/enhance/play/mv/url", {"id": identifier, "r": 720})
        data = response.get("data")
        if not isinstance(data, dict):
            raise ValueError("Invalid MV URL response")
        url = video_url(data.get("url"))
        if (_id(data.get("id")) != identifier or data.get("code") != 200 or not url
                or data.get("st", 0) != 0 or data.get("fee", 0) != 0 or data.get("mvFee", 0) != 0):
            return _result("unavailable", "该 MV 当前不可播放", identifier, match)
        expires = _number(data.get("expi"))
        if expires is None:
            return _result("unavailable", "MV 地址暂时不可用", identifier, match)
        result = _result("ready", "静音 MV", identifier, match)
        result.update(url=url, title=video["title"], artist=video["artist"],
                      durationMs=video["durationMs"], resolution=data.get("r"),
                      _ttl=min(600, max(1, expires * .8)))
        return result
