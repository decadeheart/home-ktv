"""Loopback web service. The phone remains the only audio player/controller."""
import asyncio
import hashlib
import json
import logging
import math
import re
import sqlite3
import time
import uuid
from logging.handlers import RotatingFileHandler
from pathlib import Path

from aiohttp import web, WSMsgType, ClientError

from .adb import AdbReader
from .lyrics import LyricsManager, parse_lyrics
from .matching import ranked_candidates
from .backgrounds import BackgroundManager
from .video_preparation import VideoPreparation
from .relay import RelayReceiver, RelayError
from .song_control import SongControl, ControlError
from .google_login import GoogleLoginError
from .interactions import InteractionHub
from .gift_requests import GiftRequests
from .bar_orders import BarOrders, is_bar_admin, load_menu as load_bar_menu
from .playback_history import PlaybackHistory
from .history_recovery import collect_recovery

APP_CONFIG = web.AppKey("config", dict)
SHARED_ROOT_ASSETS = ("bar-alerts.js", "bar-alerts.css", "fullscreen-cursor.js", "fullscreen-cursor.css")
BAR_DRINK_IMAGES = frozenset(name + ".webp" for name in (
    "gin-tonic", "gin-fizz", "bees-knees", "tommys-margarita", "paloma",
    "tequila-sunrise", "long-island-iced-tea", "mojito", "daiquiri",
    "cuba-libre", "pina-colada", "whisky-highball", "whisky-sour", "old-fashioned",
    "screwdriver", "vodka-tonic", "vodka-soda", "kamikaze",
))

async def limited_json(request, limit):
    if request.content_length and request.content_length > limit:
        raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=request.content_length)
    body = bytearray()
    async for chunk in request.content.iter_chunked(8192):
        body.extend(chunk)
        if len(body) > limit:
            raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=len(body))
    return json.loads(body)

def now_ms():
    return time.monotonic() * 1000


class Store:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "config.json"
        self.values = {"globalOffsetMs": 0, "tracks": {}, "device": None}
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(loaded, dict) or not isinstance(loaded.get("tracks", {}), dict):
                    raise ValueError("invalid config")
                self.values.update(loaded)
            except (ValueError, OSError):
                logging.warning("配置无法读取，使用默认设置；原文件保留为 config.invalid.json")
                self.path.replace(self.directory / "config.invalid.json")

    def track(self, key):
        return self.values["tracks"].get(key, {})

    def update_track(self, key, **values):
        self.values["tracks"].setdefault(key, {}).update(values)
        self.save()

    def save(self):
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.values, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(self.path)


class Controller:
    def __init__(self, reader, manager, store, poll_interval=0.5, auto_next_default=False, gift_admin_email=None):
        self.reader = reader
        self.manager = manager
        self.store = store
        self.poll_interval = poll_interval
        self.sample = None
        self.last_success = None
        self.error = None
        self.track = None
        self.generation = 0
        self.seq = 0
        self.session_id = uuid.uuid4().hex
        self.background = None
        self.background_revision = 0
        self.interactions = InteractionHub(self.session_id, clock=now_ms)
        self.gift_admin_email = gift_admin_email
        self.gift_requests = None
        self._gift_retry_at = 0
        self._open_gift_requests()
        self.bar_orders = None
        self._bar_retry_at = 0
        self.song_control = SongControl(store, self.session_id, clock=now_ms,
                                        auto_next_default=auto_next_default)
        self.phone_executor = None
        self.video_preparation = None
        self.lyrics_version = 0
        self.lyrics = {"status": "empty", "lines": [], "message": "等待手机播放歌曲"}
        self.lyric_request = 0
        self.lyric_task = None
        self.match_candidates = None
        self.match_track = None
        self.poll_task = None
        self.clients = set()
        self._client_sequences = {}
        self._broadcast_task = None
        self._broadcast_pending = None
        self._broadcast_closed = False
        self.wake = asyncio.Event()
        self.log = logging.getLogger("ktv.playback")
        self.playback_history = None
        self._history_summary = {"revision": 0, "total": 0}
        self._history_failed = False
        self._history_retry_at = 0
        self._open_playback_history()

    def _open_gift_requests(self):
        if self.gift_requests is not None or time.monotonic() < self._gift_retry_at:
            return
        try:
            self.gift_requests = GiftRequests(self.store.directory, self.gift_admin_email)
        except (OSError, sqlite3.Error):
            self._gift_retry_at = time.monotonic() + 10
            logging.getLogger(__name__).warning("礼物申请暂时不可用；继续同步歌词。", exc_info=True)

    def gifts(self):
        self._open_gift_requests()
        if self.gift_requests is None:
            raise ControlError(503, "gifts_unavailable", "礼物申请暂时不可用，请稍后再试")
        return self.gift_requests

    def bar(self):
        # A broken or full bar database must not interrupt lyrics or phone control.
        if self.bar_orders is None and time.monotonic() >= self._bar_retry_at:
            try:
                self.bar_orders = BarOrders(self.store.directory)
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
                self._bar_retry_at = time.monotonic() + 10
                logging.getLogger(__name__).warning("深夜 Bar 订单暂时不可用；继续同步歌词。")
        if self.bar_orders is None:
            raise ControlError(503, "bar_unavailable", "点单暂时不可用，请稍后再试")
        return self.bar_orders

    def _history_failure(self):
        # Disk trouble in the archive must never stop live lyrics/phone control.
        if not self._history_failed:
            logging.getLogger(__name__).warning("播放历史暂时无法保存或读取；继续同步歌词。", exc_info=True)
        self._history_failed = True
        self._history_retry_at = time.monotonic() + 10

    def _open_playback_history(self):
        if self.playback_history is not None or time.monotonic() < self._history_retry_at:
            return
        history = None
        try:
            history = PlaybackHistory(self.store.directory)
            history.import_records(collect_recovery(self.store.directory, self.store.values))
            self._history_summary = history.summary()
            self.playback_history = history
            self._history_failed = False
        except (OSError, sqlite3.Error):
            if history is not None:
                history.close()
            self._history_failure()

    def record_playback(self, sample):
        if time.monotonic() < self._history_retry_at:
            return
        self._open_playback_history()
        if self.playback_history is None:
            return
        try:
            changed = self.playback_history.observe(sample, self.control_duration_hint(sample))
            if changed or self._history_failed:
                self._history_summary = self.playback_history.summary()
            self._history_failed = False
        except (OSError, sqlite3.Error):
            self._history_failure()

    def position(self, current):
        if self.sample is None:
            return None
        position = self.sample.get("estimatedPositionMs")
        if position is None or not math.isfinite(position):
            return None
        if self.sample["state"] == "PLAYING":
            # Bound extrapolation even before the next failed poll completes.
            elapsed = max(0, min(current - self.sample["serverTimeMs"], 3000))
            position += elapsed * self.sample.get("speed", 0)
        duration = self.sample.get("durationMs")
        return max(0, min(position, duration) if duration else position)

    def shared_background(self):
        track = self.track or {}
        identity = [self.session_id, self.generation] + [track.get(k) for k in ("key", "title", "artist", "album")]
        binding = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
        if self.background is None or self.background["binding"] != binding:
            self.background_revision += 1
            self.background = {"binding": binding, "revision": self.background_revision,
                               "selection": "auto", "choices": []}
        return dict(self.background, choices=[dict(c) for c in self.background["choices"]])

    def remember_backgrounds(self, result):
        self.shared_background()
        choices = {c["provider"] + ":" + c["id"]: c for c in self.background["choices"]}
        for item in result.get("choices", [])[:16]:
            provider, identifier = item.get("provider"), item.get("id")
            pattern = {"youtube": r"[A-Za-z0-9_-]{11}", "bilibili": r"BV[A-Za-z0-9]{10}"}.get(provider)
            if pattern and isinstance(identifier, str) and re.fullmatch(pattern, identifier):
                key = provider + ":" + identifier
                if key in choices or len(choices) < 32:
                    choices[key] = {"provider": provider, "id": identifier, "title": str(item.get("title", ""))[:300]}
                    if item.get("match") == "scenery":
                        choices[key].update(match="scenery", sceneLabel=str(item.get("sceneLabel", "自然风景"))[:30])
        self.background["choices"] = list(choices.values())

    def select_background(self, values):
        current = self.shared_background()
        if not self.track or values.get("binding") != current["binding"]:
            raise ControlError(409, "stale_background", "歌曲已切换，请为当前歌曲重新选择背景")
        selection = values.get("selection")
        allowed = {"auto", "ambient"} | {c["provider"] + ":" + c["id"] for c in current["choices"]}
        if not isinstance(selection, str) or selection not in allowed:
            raise ValueError("请选择当前歌曲候选列表中的背景")
        self.background_revision += 1
        self.background.update(selection=selection, revision=self.background_revision)

    def snapshot(self):
        current = now_ms()
        if self.poll_task and self.poll_task.done() and not self.poll_task.cancelled():
            failure = self.poll_task.exception()
            if failure:
                self.error = "采样任务异常，请重启服务；详细原因已记录在本地日志中。"
        age = max(0, current - self.last_success) if self.last_success is not None else None
        stale = age is None or age >= 3000
        status = "starting" if self.last_success is None and not self.error else "connected"
        if self.error:
            status = "disconnected" if stale else "reconnecting"
        sample = self.sample or {}
        key = self.track["key"] if self.track else ""
        display_track = dict(self.track) if self.track else None
        if display_track and not display_track.get("durationMs") and self.lyrics.get("status") == "ready":
            display_track["durationMs"] = self.lyrics.get("durationMs")
        return {
            "type": "state", "schemaVersion": 1, "serverSessionId": self.session_id,
            "seq": self.seq, "trackGeneration": self.generation,
            "track": display_track,
            "playback": {
                "state": sample.get("state", "UNKNOWN"),
                "positionMs": self.position(current), "speed": sample.get("speed", 0),
                "durationMs": self.song_control.playback_duration(sample, self.control_duration_hint(sample)),
                "syncStatus": "stale" if stale and self.sample else sample.get("syncStatus", "unavailable"),
                "rawPositionMs": sample.get("rawPositionMs"), "rawUpdatedMs": sample.get("rawUpdatedMs"),
                "sampleRttMs": sample.get("sampleRttMs"),
            },
            "connection": {
                "status": status, "device": sample.get("serial"),
                "message": self.error or sample.get("metadataError") or sample.get("error") or ("无线 ADB 已连接" if self.sample else "正在连接手机"),
                "lastSampleAgeMs": age,
            },
            "songControl": self.song_control.snapshot(),
            "interactions": self.interactions.snapshot(),
            "backgroundSelection": self.shared_background(),
            "playbackHistory": dict(self._history_summary, available=not self._history_failed),
            "lyricsVersion": self.lyrics_version, "lyrics": self.lyrics,
            "settings": {"globalOffsetMs": self.store.values.get("globalOffsetMs", 0),
                         "trackOffsetMs": self.store.track(key).get("offsetMs", 0)},
            "serverTimeMs": current,
        }

    async def publish(self, *, wait_for_clients=True):
        if self._broadcast_closed:
            return
        self.prepare_videos()
        self.seq += 1
        await self._publish_snapshot(self.snapshot(), wait_for_clients=wait_for_clients)

    async def _publish_snapshot(self, snapshot, *, wait_for_clients=True):
        if self._broadcast_closed or not self.clients:
            return
        # One worker preserves sequence order; one pending snapshot bounds the
        # backlog even when a viewer is slow. Waiting callers share the pending
        # batch's completion, so they still wait for this state or a newer one.
        completed = (self._broadcast_pending[1] if self._broadcast_pending else
                     asyncio.get_running_loop().create_future())
        self._broadcast_pending = (snapshot, completed)
        if self._broadcast_task is None:
            self._broadcast_task = asyncio.create_task(self._broadcast())
        if wait_for_clients:
            await asyncio.shield(completed)

    async def _broadcast(self):
        completed = None
        try:
            while self._broadcast_pending is not None:
                snapshot, completed = self._broadcast_pending
                self._broadcast_pending = None

                async def send(client):
                    if client not in self.clients or self._client_sequences.get(client, -1) >= snapshot['seq']:
                        return
                    try:
                        await asyncio.wait_for(client.send_json(snapshot), timeout=1)
                        if client in self.clients:
                            self._client_sequences[client] = snapshot['seq']
                    except Exception:
                        self.clients.discard(client)
                        self._client_sequences.pop(client, None)
                        try:
                            await asyncio.wait_for(client.close(), timeout=1)
                        except Exception:
                            pass

                await asyncio.gather(*(send(client) for client in list(self.clients)))
                completed.set_result(None)
                completed = None
        finally:
            if completed is not None and not completed.done():
                completed.cancel()
            if self._broadcast_pending is not None:
                self._broadcast_pending[1].cancel()
                self._broadcast_pending = None
            self._broadcast_task = None

    def prepare_videos(self):
        if self.video_preparation:
            control = self.song_control
            active = control.command if (control.command and control.command['status'] in ('pending', 'sent')
                                         and control.command.get('action', 'play') == 'play') else None
            self.video_preparation.ensure(([active['song']] if active else []) + control.queue[:1])

    def song_delivery(self, bridge_id):
        control = self.song_control
        control.tick()
        # Video preparation is background work. The phone must receive the
        # selected song immediately, even while MV/background sources are slow.
        self.prepare_videos()
        return control.delivery(bridge_id)

    def publish_dedications(self):
        # Both cloud ingestion and local polling confirm playback before
        # apply_sample. Queueing, dispatch and old PLAYING samples never add
        # entries here; SongControl emits only after a durable success commit.
        for item in self.song_control.drain_dedications():
            performance = item["performance"]
            owner = item.get("requestedBy") or {}
            self.interactions.publish_dedication(
                performance["dedication"], owner.get("name"),
                song=item.get("song"), singers=performance["singers"])

    async def apply_sample(self, sample, *, wait_for_clients=True):
        self.sample = sample
        self.last_success = sample["serverTimeMs"]
        self.error = None
        key = sample.get("trackKey")
        oldkey = self.track.get("key") if self.track else None
        self.track = {"key": key, "title": sample.get("title") or "未知歌曲",
                      "artist": sample.get("artist") or "", "album": sample.get("album"),
                      "durationMs": sample.get("durationMs")} if key else None
        changed = key != oldkey
        saved = self.store.track(key).get("lyrics") if key else None
        manual = saved and (saved.get("localFile") or saved.get("selectionMode") != "auto")
        matched = self.match_track or {}
        metadata_changed = False
        if key and not changed and not manual:
            metadata_changed = any(self.track.get(field) and self.track[field] != matched.get(field)
                                   for field in ("title", "artist", "album"))
            duration = self.track.get("durationMs")
            previous_duration = matched.get("durationMs")
            if duration and (not previous_duration or abs(duration - previous_duration) >= 1000):
                metadata_changed = True
        if changed or metadata_changed:
            if changed:
                self.generation += 1
            if changed or any(self.track.get(field) != matched.get(field) for field in ("title", "artist")):
                self.match_candidates = None
            self.match_track = dict(self.track) if self.track else None
            self.lyric_request += 1
            if self.lyric_task:
                self.lyric_task.cancel()
            if changed or self.lyrics.get("status") != "ready":
                self.set_lyrics({"status": "loading" if key else "empty", "lines": [],
                                 "message": "正在自动匹配歌词" if key else "等待网易云播放歌曲"})
            if key:
                self.lyric_task = asyncio.create_task(self.resolve_lyrics(self.generation, self.lyric_request))
        self.log.info(json.dumps(sample, ensure_ascii=False))
        self.record_playback(sample)
        self.publish_dedications()
        await self.publish(wait_for_clients=wait_for_clients)

    def set_lyrics(self, lyrics):
        self.lyrics = lyrics
        self.lyrics_version += 1

    def is_current(self, generation, request):
        return generation == self.generation and request == self.lyric_request

    async def resolve_lyrics(self, generation, request):
        track = dict(self.track)
        previous_lyrics = self.lyrics if self.lyrics.get("status") == "ready" else None
        saved = self.store.track(track["key"]).get("lyrics")
        chosen_candidate = None
        try:
            if saved and saved.get("localFile"):
                filename = Path(saved["localFile"]).name
                result = parse_lyrics((self.store.directory / "imports" / filename).read_text(encoding="utf-8"), filename=filename)
                result["source"] = "本地歌词"
            elif saved and saved.get("candidate") and saved.get("selectionMode") != "auto":
                result = await self.manager.fetch(saved["candidate"])
            else:
                candidates = self.match_candidates
                if candidates is None:
                    try:
                        candidates = await self.manager.search(track["title"], track["artist"], track.get("album"), track.get("durationMs"))
                    except Exception:
                        if not saved or not saved.get("candidate"):
                            raise
                        candidates = [saved["candidate"]]
                if not self.is_current(generation, request):
                    return
                self.match_candidates = candidates
                matches = ranked_candidates(candidates, track)
                ordered = matches + [candidate for candidate in candidates if candidate not in matches]
                result = None
                deadline = time.monotonic() + 15
                # Try other releases of the same recording if the best source has
                # no lyrics. Prefer real timed lyrics over an untimed fallback.
                for candidate in matches[:5]:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        fetched = await asyncio.wait_for(self.manager.fetch(candidate), timeout=min(5, remaining))
                    except Exception:
                        if not self.is_current(generation, request):
                            return
                        continue
                    if not self.is_current(generation, request):
                        return
                    if not fetched.get("lines"):
                        continue
                    if result is None or fetched.get("format") in ("lrc", "yrc"):
                        chosen_candidate, result = candidate, fetched
                    if fetched.get("format") in ("lrc", "yrc"):
                        break
                if result is None:
                    if previous_lyrics:
                        return
                    self.set_lyrics({"status": "not_found", "lines": [], "candidates": ordered,
                                     "message": "暂未找到可用歌词，可搜索其他版本或导入本地歌词"})
                    await self.publish()
                    return
                result = dict(result, candidates=ordered, selectionMode="auto")
            if self.is_current(generation, request):
                if chosen_candidate and result.get("lines"):
                    self.store.update_track(track["key"], lyrics={"candidate": chosen_candidate, "selectionMode": "auto"})
                self.set_lyrics(dict(result, status="ready" if result.get("lines") else "not_found"))
                await self.publish()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self.is_current(generation, request):
                if previous_lyrics:
                    return
                self.set_lyrics({"status": "error", "lines": [], "message": "歌词获取失败：%s。可导入本地歌词。" % exc})
                await self.publish()

    def control_duration_hint(self, sample):
        """A catalog duration belongs to this track, never a lyric end/offset.

        The phone often omits DURATION in karaoke mode. SongControl checks the
        title/artist match again and prefers phone or confirmed-command timing.
        Local lyric files and unmatched/fallback providers cannot arm a boundary.
        """
        key = sample.get("trackKey")
        saved = self.store.track(key).get("lyrics", {}) if key else {}
        candidate = saved.get("candidate") if isinstance(saved, dict) else None
        if isinstance(candidate, dict) and candidate.get("provider") == "netease":
            return dict(candidate)
        return None

    async def poll(self):
        while True:
            started = time.monotonic()
            try:
                sample = await self.reader.read()
                if self.phone_executor:
                    from .bridge import ClockMapping
                    from .phone_control import CAPABILITIES, PhoneControlError
                    try:
                        ack = self.song_control.observe(sample, "local", list(CAPABILITIES), self.phone_executor.receipt,
                                                        duration_hint=self.control_duration_hint(sample))
                        if ack:
                            self.phone_executor.acknowledge(ack)
                        command = self.song_delivery("local")
                        if command:
                            self.phone_executor.submit(command, bridge_id="local",
                                                       mapping=ClockMapping(0, 0, now_ms(), self.session_id), sample=sample)
                    except (OSError, PhoneControlError):
                        self.log.warning("点歌控制暂时不可用；继续读取手机播放状态。")
                await self.apply_sample(sample)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.error = str(exc)
                self.log.warning(json.dumps({"error": str(exc), "serverTimeMs": now_ms()}, ensure_ascii=False))
                await self.publish()
            delay = max(0.05, self.poll_interval - (time.monotonic() - started))
            if self.error:
                delay = max(delay, 1.0)
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            self.wake.clear()

    async def close(self):
        self._broadcast_closed = True
        if self._broadcast_pending is not None:
            self._broadcast_pending[1].cancel()
            self._broadcast_pending = None
        tasks = [task for task in (self.poll_task, self.lyric_task, self._broadcast_task) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._broadcast_task = None
        if self.video_preparation:
            await self.video_preparation.close()
        if self.phone_executor:
            await self.phone_executor.close()
        await asyncio.gather(*(asyncio.wait_for(client.close(), timeout=1)
                               for client in list(self.clients)), return_exceptions=True)
        self.clients.clear()
        self._client_sequences.clear()
        if self.playback_history is not None:
            self.playback_history.close()
        if self.gift_requests is not None:
            self.gift_requests.close()
        if self.bar_orders is not None:
            self.bar_orders.close()


@web.middleware
async def local_only(request, handler):
    config = request.app[APP_CONFIG]
    port, auth, base_path = config["port"], config.get("auth"), config["basePath"]
    hosts = (auth.host,) if auth else ("127.0.0.1:%s" % port, "localhost:%s" % port)
    if request.host not in hosts:
        raise web.HTTPForbidden(text="访问地址不匹配")
    origin = request.headers.get("Origin")
    allowed = (auth.origin,) if auth else ("http://127.0.0.1:%s" % port, "http://localhost:%s" % port)
    if origin and origin not in allowed:
        raise web.HTTPForbidden(text="不允许跨站请求")
    path = request.path[len(base_path):] if request.path.startswith(base_path) else request.path
    if auth:
        public = path in (("", "/", "/index.html", "/app.js", "/mv-player.js", "/backgrounds.js", "/style.css", "/api/info", "/api/health", "/api/login", "/privacy.html")
                          + tuple("/" + asset for asset in SHARED_ROOT_ASSETS))
        publisher_route = path in ("/api/clock", "/api/ingest") and auth.publisher(request)
        if path == "/api/ingest" and not publisher_route:
            return web.json_response({"error": "需要采集端密钥", "code": "unauthorized"}, status=401)
        if not public and not publisher_route and not auth.authenticated(request):
            return web.json_response({"error": "请输入访问码", "code": "unauthorized"}, status=401,
                                     headers={"Cache-Control": "no-store"})
    google_login = config.get("googleLogin")
    protected = path in ("/api/songs/search", "/api/queue/add", "/api/queue/remove", "/api/queue/move", "/api/interactions", "/api/control/play", "/api/control/next", "/api/control/pause", "/api/control/resume", "/api/control/auto-next",
                         "/api/lyrics/search", "/api/lyrics/select", "/api/lyrics/import", "/api/settings", "/api/reconnect",
                         "/api/account/history", "/api/gifts") or path.startswith("/api/gifts/")
    bar_private = path == "/api/bar/orders" or path.startswith("/api/bar/orders/") or path.startswith("/api/bar/admin/")
    try:
        if bar_private and google_login is None:
            raise ControlError(401, "login_required", "请先使用 Google 账号登录再点单")
        if google_login and (protected or bar_private):
            user = google_login.user(request)
            if user is None:
                return web.json_response({"error": "请先使用 Google 账号登录再点单" if bar_private else "请先使用 Google 账号登录再点歌", "code": "login_required"}, status=401,
                                         headers={"Cache-Control": "no-store"})
            if request.method not in ("GET", "HEAD", "OPTIONS"):
                google_login.validate_csrf(request, request.headers.get("X-KTV-CSRF", ""))
            request["ktvAccount"] = user
        response = await handler(request)
    except GoogleLoginError as exc:
        return web.json_response({"error": str(exc), "code": exc.code}, status=exc.status,
                                 headers={"Cache-Control": "no-store"})
    except web.HTTPException:
        raise
    except ControlError as exc:
        return web.json_response({"error": str(exc), "message": str(exc), "code": exc.code}, status=exc.status,
                                 headers={"Cache-Control": "no-store"})
    except (ValueError, KeyError, TypeError, UnicodeError) as exc:
        return web.json_response({"error": str(exc)}, status=400)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = ("public, max-age=31536000, immutable"
                                         if request.get("barImageCache") and not (auth and auth.requires_viewer)
                                         else "no-store")
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin" if google_login else "no-referrer"
    if google_login:
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin-allow-popups"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Permissions-Policy"] = "picture-in-picture=()"
    return response


def make_app(controller, port=8765, start_poller=True, base_path="", cloud_auth=None, google_login=None, mv_manager=None):
    if base_path and (not re.fullmatch(r"/[A-Za-z0-9_-]+", base_path)):
        raise ValueError("base-path 需类似 /ktv 且不带结尾斜杠")
    app = web.Application(middlewares=[local_only], client_max_size=2 * 1024 * 1024)
    app[APP_CONFIG] = {"port": port, "auth": cloud_auth, "basePath": base_path, "googleLogin": google_login}
    static = Path(__file__).parent / "static"
    # Pictures are optional presentation assets; an absent file must not make
    # the menu or ordering unavailable. Each release pins its content versions.
    bar_image_versions = {}
    for filename in BAR_DRINK_IMAGES:
        try:
            bar_image_versions[filename] = hashlib.sha256((static / "drinks" / filename).read_bytes()).hexdigest()[:16]
        except OSError:
            pass
    # Content versions prevent an older mobile stylesheet being mixed with new JS.
    index_html = (static / "index.html").read_text(encoding="utf-8")
    for asset in ("style.css", "mv-player.js", "backgrounds.js", "app.js") + SHARED_ROOT_ASSETS:
        if '"' + asset + '"' not in index_html:
            continue
        version = hashlib.sha256((static / asset).read_bytes()).hexdigest()[:16]
        index_html = index_html.replace('"' + asset + '"', '"' + asset + '?v=' + version + '"')
    relay = RelayReceiver() if cloud_auth else None
    song_search_lock = asyncio.Lock()
    song_search_cache = {}
    # MV lookups are lazy and independent of phone polling and lyric requests.
    videos = mv_manager if mv_manager is not None else BackgroundManager()
    controller.video_preparation = VideoPreparation(videos)

    async def close_private_socket(socket):
        controller.clients.discard(socket)
        controller._client_sequences.pop(socket, None)
        if cloud_auth:
            cloud_auth.socket_sessions.pop(socket, None)
        try:
            await asyncio.wait_for(socket.close(code=1008), timeout=1)
        except (asyncio.TimeoutError, ConnectionError):
            pass

    async def info(request):
        return web.json_response({"mode": "cloud" if cloud_auth else "local", "authRequired": bool(cloud_auth and cloud_auth.requires_viewer),
                                  "authenticated": cloud_auth.authenticated(request) if cloud_auth else True,
                                  "basePath": base_path})

    def private_account(user):
        return {key: user[key] for key in ("id", "name", "email")} if user else None

    def is_gift_admin(user):
        controller._open_gift_requests()
        return bool(controller.gift_requests and controller.gift_requests.is_admin(user))

    async def account(request):
        user = google_login.user(request) if google_login else None
        return web.json_response({"required": google_login is not None,
                                  "configured": bool(google_login and google_login.configured),
                                  "user": private_account(user),
                                  "isAdmin": is_gift_admin(user),
                                  "isBarAdmin": is_bar_admin(user),
                                  "csrfToken": user.get("csrfToken") if user else None,
                                  "clientId": google_login.client_id if google_login and google_login.configured else None})

    def check_google_enabled():
        if google_login is None:
            raise web.HTTPNotFound()

    async def google_challenge(request):
        check_google_enabled()
        challenge, cookie = google_login.begin(request)
        response = web.json_response(challenge)
        google_login.set_challenge_cookie(response, cookie)
        return response

    async def google_signin(request):
        check_google_enabled()
        values = await limited_json(request, 16384)
        if not isinstance(values, dict):
            raise ValueError("登录请求格式不正确")
        cookie, user = await google_login.login(request, values.get("credential"), values.get("csrfToken"))
        response = web.json_response({"ok": True, "user": private_account(user), "csrfToken": user.get("csrfToken"),
                                      "isAdmin": is_gift_admin(user), "isBarAdmin": is_bar_admin(user)})
        google_login.set_cookie(response, cookie)
        return response

    async def google_signout(request):
        check_google_enabled()
        google_login.logout(request, request.headers.get("X-KTV-CSRF", ""))
        response = web.json_response({"ok": True})
        google_login.clear_cookie(response)
        return response

    async def account_history(request):
        if google_login is None:
            return web.json_response({"items": []})
        return web.json_response({"items": controller.song_control.history(request["ktvAccount"]["id"])})

    async def health(request):
        return web.json_response({"ok": True, "service": "ktv-lyrics-sync"})

    async def login(request):
        if not cloud_auth or not cloud_auth.requires_viewer:
            return web.json_response({"ok": True})
        values = await limited_json(request, 4096)
        if not isinstance(values, dict):
            raise ValueError("请输入有效访问码")
        # The service listens only on loopback; nginx overwrites X-Real-IP.
        address = request.headers.get("X-Real-IP", request.remote or "unknown")[:100]
        cookie, status = cloud_auth.login(values.get("token"), address)
        if status != 200:
            return web.json_response({"error": "尝试过于频繁，请一分钟后重试" if status == 429 else "访问码不正确"}, status=status)
        response = web.json_response({"ok": True})
        cloud_auth.set_cookie(response, cookie)
        return response

    async def logout(request):
        response = web.json_response({"ok": True})
        if cloud_auth:
            token = request.cookies.get(cloud_auth.cookie_name, "")
            cloud_auth.logout(token)
            cloud_auth.clear_cookie(response)
            await asyncio.gather(*(close_private_socket(socket) for socket, session in list(cloud_auth.socket_sessions.items()) if session == token), return_exceptions=True)
        return response

    async def state(request):
        return web.json_response(controller.snapshot())

    async def music_video(request):
        allowed = {"trackKey", "trackGeneration", "serverSessionId"}
        if set(request.query) != allowed or any(len(request.query.getall(key)) != 1 for key in allowed):
            raise ValueError("MV 请求需要当前歌曲与会话标识")

        def identity():
            return {"trackKey": (controller.track or {}).get("key", ""),
                    "trackGeneration": controller.generation,
                    "serverSessionId": controller.session_id}

        binding = identity()
        if any(request.query[key] != str(binding[key]) for key in allowed):
            return web.json_response(dict(binding, status="stale", message="歌曲已切换"), status=409)
        if not controller.track:
            return web.json_response(dict(binding, status="empty", message="等待手机播放歌曲"))
        track = dict(controller.track)
        candidate = controller.control_duration_hint(controller.sample or {})
        try:
            result = controller.video_preparation.for_track(track, candidate)
            if result is None:
                result = await asyncio.wait_for(videos.resolve(track, candidate), timeout=20)
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.getLogger(__name__).warning("MV 查询暂时不可用；继续显示歌词。")
            result = {"status": "unavailable", "message": "MV 暂时不可用，继续显示歌词"}
        # Neither a late upstream response nor metadata correction can attach
        # an old video to a newer song. This route never sends phone commands.
        if identity() != binding or controller.track != track:
            return web.json_response(dict(identity(), status="stale", message="歌曲信息已更新"), status=409)
        if hasattr(videos, "with_scenery"):
            try:
                result = await asyncio.wait_for(videos.with_scenery(track, result, controller.lyrics), 7)
            except (asyncio.TimeoutError, ClientError, ValueError, TypeError, RuntimeError):
                pass
            if identity() != binding or controller.track != track:
                return web.json_response(dict(identity(), status="stale", message="歌曲信息已更新"), status=409)
        controller.remember_backgrounds(result)
        return web.json_response(dict(result, **binding))

    async def select_background(request):
        # All viewers may choose a background. JSON + same-origin middleware
        # prevents cross-site form writes; no arbitrary URL or phone command.
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        values = await limited_json(request, 2048)
        if not isinstance(values, dict) or set(values) != {"binding", "selection"}:
            raise ValueError("背景选择请求格式不正确")
        controller.select_background(values)
        await controller.publish()
        return web.json_response(controller.snapshot())

    async def clock(request):
        return web.json_response({"serverTimeMs": now_ms(), "serverSessionId": controller.session_id})

    async def ingest(request):
        try:
            payload = await limited_json(request, 65536)
            sample = relay.accept(payload, now_ms(), controller.session_id)
        except RelayError as exc:
            return web.json_response({"error": str(exc), "code": exc.code}, status=exc.status)
        bridge_id = relay.active_bridge_id
        ack = controller.song_control.observe(sample, bridge_id, payload.get("controlCapabilities", []), payload.get("controlReceipt"),
                                              duration_hint=controller.control_duration_hint(sample))
        command = controller.song_delivery(bridge_id)
        # Ready phone commands must not wait for a slow viewer's WebSocket.
        await controller.apply_sample(sample, wait_for_clients=False)
        return web.json_response({"ok": True, "serverSessionId": controller.session_id,
                                  "serverTimeMs": now_ms(), "command": command, "receiptAck": ack})

    async def websocket(request):
        client = web.WebSocketResponse(heartbeat=15, max_msg_size=4096)
        await client.prepare(request)
        controller.clients.add(client)
        if cloud_auth and cloud_auth.requires_viewer:
            cloud_auth.socket_sessions[client] = request.cookies.get(cloud_auth.cookie_name, "")
        try:
            # Initial state uses the ordered broadcaster without adding a new
            # sequence or a duplicate frame for already up-to-date viewers.
            await controller._publish_snapshot(controller.snapshot())
            async for message in client:
                if message.type == WSMsgType.ERROR:
                    break
        finally:
            controller.clients.discard(client)
            controller._client_sequences.pop(client, None)
            if cloud_auth:
                cloud_auth.socket_sessions.pop(client, None)
        return client

    async def settings(request):
        values = await request.json()
        if "trackOffsetMs" in values and "trackGeneration" in values:
            if values["trackGeneration"] != controller.generation:
                raise web.HTTPConflict(text="歌曲已切换，请重新调整歌词偏移")
        for field in ("globalOffsetMs", "trackOffsetMs"):
            if field in values:
                value = values[field]
                if isinstance(value, bool) or not isinstance(value, (int, float)) or abs(value) > 60000 or not math.isfinite(value):
                    raise ValueError("偏移必须是 -60000 到 60000 之间的毫秒数")
                if field == "globalOffsetMs":
                    controller.store.values[field] = round(value)
                else:
                    if not controller.track:
                        raise ValueError("请先在手机上播放歌曲")
                    controller.store.update_track(controller.track["key"], offsetMs=round(value))
        controller.store.save()
        await controller.publish()
        return web.json_response(controller.snapshot())

    def check_track(values):
        if not controller.track:
            raise ValueError("请先在手机上播放歌曲")
        if int(values.get("trackGeneration", -1)) != controller.generation:
            raise web.HTTPConflict(text="歌曲已切换，请重新选择歌词")

    async def search(request):
        values = await request.json()
        if not controller.track:
            raise ValueError("请先在手机上播放歌曲")
        track = dict(controller.track)
        generation = controller.generation
        query = (values.get("query") or "").strip()
        if len(query) > 200:
            raise ValueError("搜索词过长")
        try:
            candidates = await controller.manager.search(query or track["title"], "" if query else track["artist"], None if query else track.get("album"), None if query else track.get("durationMs"))
        except Exception as exc:
            return web.json_response({"error": "搜索暂时不可用：%s" % exc}, status=502)
        ranked = ranked_candidates(candidates, track)
        return web.json_response({"candidates": ranked + [c for c in candidates if c not in ranked], "trackGeneration": generation})

    async def song_values(request):
        values = await limited_json(request, 4096)
        if not isinstance(values, dict):
            raise ValueError("点歌请求格式不正确")
        return values

    async def song_search(request):
        values = await song_values(request)
        query = values.get("query", "")
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= 200:
            raise ValueError("请输入 1 到 200 字的歌名或歌手")
        query = query.strip()
        cached = song_search_cache.get(query)
        if cached and now_ms() - cached[0] < 30000:
            results = cached[1]
        else:
            if song_search_lock.locked():
                return web.json_response({"error": "正在搜索，请稍后再试"}, status=429)
            async with song_search_lock:
                try:
                    results = await asyncio.wait_for(controller.manager.search_songs(query), 15)
                except Exception:
                    return web.json_response({"error": "网易云搜索暂时不可用，请稍后重试"}, status=502)
                if len(song_search_cache) >= 64:
                    song_search_cache.pop(next(iter(song_search_cache)))
                song_search_cache[query] = (now_ms(), results)
        songs = controller.song_control.register_songs(results)
        return web.json_response({"results": songs})

    async def song_action(request):
        values = await song_values(request)
        action = request.match_info["action"]
        control = controller.song_control
        actor = private_account(request.get("ktvAccount"))
        if action == "add":
            control.add(values.get("songId"), values.get("requestId"), actor=actor,
                        performance=values.get("performance"))
        elif action == "remove":
            control.remove(values.get("entryId"), actor=actor)
        elif action == "move":
            control.move(values.get("entryId"), values.get("direction"), values.get("requestId"), actor=actor)
        elif action == "play":
            control.play(values.get("songId"), values.get("requestId"), values.get("entryId"), actor=actor,
                         performance=values.get("performance"))
        elif action == "next":
            control.next(values.get("requestId"), actor=actor)
        elif action in ("pause", "resume"):
            control.playback(action, values.get("requestId"), actor=actor)
        else:
            raise web.HTTPNotFound()
        await controller.publish()
        return web.json_response({"ok": True, "songControl": control.snapshot()})

    async def playback_history(request):
        # This archive is public like the lyrics. Replaying/queueing a song
        # continues through the existing Google + CSRF protected endpoints.
        limit_text = request.query.get("limit", "40")
        if not re.fullmatch(r"[0-9]{1,3}", limit_text):
            raise ValueError("每页歌曲数量应为 1 到 100")
        controller._open_playback_history()
        if controller.playback_history is None:
            return web.json_response({"error": "播放历史暂时不可用，请稍后刷新"}, status=503)
        try:
            result = controller.playback_history.page(
                limit=int(limit_text), before=request.query.get("before"), query=request.query.get("query", ""))
        except (OSError, sqlite3.Error):
            controller._history_failure()
            return web.json_response({"error": "播放历史暂时不可用，请稍后刷新"}, status=503)
        controller.song_control.register_songs([
            dict(item, id=item["songId"], provider="netease")
            for item in result["items"] if item.get("songId")
        ])
        return web.json_response(result, headers={"Cache-Control": "no-store"})

    async def random_playback_song(request):
        # Choosing a suggestion never queues or plays it. The existing action
        # routes still require the viewer's explicit action and Google + CSRF.
        if len(request.query.getall("exclude", [])) > 1:
            raise ValueError("只能指定一首上次抽选的歌曲")
        controller._open_playback_history()
        if controller.playback_history is None:
            return web.json_response({"error": "播放历史暂时不可用，请稍后刷新"}, status=503)
        try:
            result = controller.playback_history.random_song(exclude=request.query.get("exclude"))
        except (OSError, sqlite3.Error):
            controller._history_failure()
            return web.json_response({"error": "播放历史暂时不可用，请稍后刷新"}, status=503)
        item = result["item"]
        if item and item.get("songId"):
            controller.song_control.register_songs([dict(item, id=item["songId"], provider="netease")])
        return web.json_response(result, headers={"Cache-Control": "no-store"})

    async def auto_next(request):
        values = await song_values(request)
        controller.song_control.set_auto_next(values.get("enabled"),
                                             actor=private_account(request.get("ktvAccount")))
        await controller.publish()
        return web.json_response({"ok": True, "songControl": controller.song_control.snapshot()})

    async def interaction(request):
        # Sending always needs a verified Google actor, even on an unconfigured
        # local/legacy service. Public viewers receive only the display name.
        actor = private_account(request.get("ktvAccount"))
        if actor is None:
            raise ControlError(401, "login_required", "请先使用 Google 账号登录，再送花或发送祝福")
        values = await song_values(request)
        event = controller.interactions.send(values.get("kind"), values.get("text"),
                                             values.get("requestId"), actor)
        await controller.publish()
        return web.json_response({"ok": True, "event": event,
                                  "interactions": controller.interactions.snapshot(),
                                  "serverTimeMs": now_ms()})

    def gift_actor(request):
        actor = private_account(request.get("ktvAccount"))
        if actor is None:
            raise ControlError(401, "login_required", "请先使用 Google 账号登录，再申请或审核礼物")
        return actor

    def gift_list(actor):
        gifts = controller.gifts()
        return dict(gifts.list_for(actor, limit=100), configured=gifts.configured)

    def gift_storage_error():
        logging.getLogger(__name__).warning("礼物申请保存或读取失败。", exc_info=True)
        # A failed rollback may deliberately close the SQLite connection.
        # Discard it so a later request can reopen the persistent records.
        failed, controller.gift_requests = controller.gift_requests, None
        controller._gift_retry_at = time.monotonic() + 10
        if failed is not None:
            try:
                failed.close()
            except (OSError, sqlite3.Error):
                pass
        return ControlError(503, "gifts_unavailable", "礼物申请暂时不可用，请稍后再试")

    async def gifts_list(request):
        actor = gift_actor(request)
        try:
            return web.json_response(gift_list(actor))
        except (OSError, sqlite3.Error):
            raise gift_storage_error()

    async def gifts_request(request):
        actor = gift_actor(request)
        values = await song_values(request)
        try:
            row = controller.gifts().submit(values.get("kind"), values.get("requestId"), actor)
            result = gift_list(actor)
        except (OSError, sqlite3.Error):
            raise gift_storage_error()
        return web.json_response({"ok": True, "gift": row, "gifts": result})

    async def gifts_decision(request):
        actor = gift_actor(request)
        values = await song_values(request)
        try:
            row, changed = controller.gifts().decide(request.match_info["gift_id"], values.get("decision"), actor)
        except (OSError, sqlite3.Error):
            raise gift_storage_error()
        # The durable decision is committed first. A retry or a process restart
        # cannot replay an old celebration. In the rare crash window it is lost.
        event = None
        if changed and row["status"] == "approved":
            event = controller.interactions.publish_approved_gift(row["kind"], row["user"]["name"])
            await controller.publish()
        try:
            result = gift_list(actor)
        except (OSError, sqlite3.Error):
            raise gift_storage_error()
        return web.json_response({"ok": True, "gift": row, "changed": changed, "gifts": result,
                                  "event": event, "interactions": controller.interactions.snapshot(),
                                  "serverTimeMs": now_ms()})

    def bar_actor(request):
        actor = private_account(request.get("ktvAccount"))
        if actor is None:
            raise ControlError(401, "login_required", "请先使用 Google 账号登录再点单")
        return actor

    def bar_storage_error():
        logging.getLogger(__name__).warning("深夜 Bar 订单保存或读取失败；继续同步歌词。")
        failed, controller.bar_orders = controller.bar_orders, None
        controller._bar_retry_at = time.monotonic() + 10
        if failed is not None:
            try:
                failed.close()
            except (OSError, sqlite3.Error):
                pass
        return ControlError(503, "bar_unavailable", "点单暂时不可用，请稍后再试")

    def bar_page(request):
        try:
            return {"limit": int(request.query.get("limit", "100")), "offset": int(request.query.get("offset", "0"))}
        except (ValueError, TypeError):
            raise ControlError(400, "invalid_page", "分页参数无效")

    async def bar_menu(request):
        try:
            menu = load_bar_menu()
            for drink in menu["drinks"]:
                version = bar_image_versions.get(drink["id"] + ".webp")
                if version:
                    drink["imageVersion"] = version
            return web.json_response(menu)
        except (OSError, ValueError, KeyError, TypeError):
            raise ControlError(503, "bar_menu_unavailable", "酒单暂时不可用，请稍后再试")

    async def bar_list(request):
        actor = bar_actor(request)
        try:
            return web.json_response(controller.bar().list_for(actor, **bar_page(request)))
        except (OSError, sqlite3.Error):
            raise bar_storage_error()

    async def bar_admin_list(request):
        actor = bar_actor(request)
        # Authorize before any storage initialization or query.
        if not is_bar_admin(actor):
            raise ControlError(403, "bar_admin_required", "此页面仅限深夜 Bar 管理员")
        try:
            return web.json_response(controller.bar().list_admin(actor, request.query.get("status", "active"), **bar_page(request)))
        except (OSError, sqlite3.Error):
            raise bar_storage_error()

    async def bar_notifications(request):
        actor = bar_actor(request)
        if not is_bar_admin(actor):
            raise ControlError(403, "bar_admin_required", "此信息仅限深夜 Bar 管理员")
        try:
            return web.json_response(controller.bar().notifications(actor))
        except (OSError, sqlite3.Error):
            raise bar_storage_error()

    async def bar_submit(request):
        actor = bar_actor(request)
        values = await limited_json(request, 8192)
        if not isinstance(values, dict):
            raise ControlError(400, "invalid_order", "点单格式无效，请重试")
        try:
            order, changed = controller.bar().submit(values.get("items"), values.get("note", ""), values.get("requestId"), actor)
        except (OSError, sqlite3.Error):
            raise bar_storage_error()
        return web.json_response({"ok": True, "order": order, "changed": changed})

    async def bar_cancel(request):
        actor = bar_actor(request)
        values = await limited_json(request, 4096)
        if not isinstance(values, dict):
            raise ControlError(400, "invalid_order", "点单格式无效，请重试")
        try:
            order, changed = controller.bar().cancel(request.match_info["order_id"], values.get("expectedVersion"), actor)
        except (OSError, sqlite3.Error):
            raise bar_storage_error()
        return web.json_response({"ok": True, "order": order, "changed": changed})

    async def bar_status(request):
        actor = bar_actor(request)
        if not is_bar_admin(actor):
            raise ControlError(403, "bar_admin_required", "此操作仅限深夜 Bar 管理员")
        values = await limited_json(request, 4096)
        if not isinstance(values, dict):
            raise ControlError(400, "invalid_order", "点单格式无效，请重试")
        try:
            order, changed = controller.bar().update(request.match_info["order_id"], values.get("status"), values.get("expectedVersion"), actor)
        except (OSError, sqlite3.Error):
            raise bar_storage_error()
        return web.json_response({"ok": True, "order": order, "changed": changed})

    async def select(request):
        values = await request.json()
        check_track(values)
        candidate = values["candidate"]
        if not isinstance(candidate, dict) or not candidate.get("id") or not candidate.get("provider"):
            raise ValueError("请选择有效的歌词候选")
        generation = controller.generation
        trackkey = controller.track["key"]
        controller.lyric_request += 1
        request_id = controller.lyric_request
        if controller.lyric_task:
            controller.lyric_task.cancel()
        try:
            result = await controller.manager.fetch(candidate)
        except Exception as exc:
            return web.json_response({"error": "歌词获取失败：%s" % exc}, status=502)
        if not controller.is_current(generation, request_id):
            raise web.HTTPConflict(text="歌曲或歌词选择已变化，请重试")
        controller.store.update_track(trackkey, lyrics={"candidate": candidate, "selectionMode": "manual"})
        controller.set_lyrics(dict(result, status="ready" if result.get("lines") else "not_found"))
        await controller.publish()
        return web.json_response(controller.snapshot())

    async def import_lyrics(request):
        values = await request.post()
        check_track(values)
        upload = values.get("file")
        if not isinstance(upload, web.FileField):
            raise ValueError("请选择 LRC 或 YRC 文件")
        data = upload.file.read(2 * 1024 * 1024 + 1)
        if len(data) > 2 * 1024 * 1024:
            raise ValueError("歌词文件请小于 2 MB")
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("gb18030")
        result = parse_lyrics(text, filename=upload.filename)
        if not result.get("lines"):
            raise ValueError("文件没有可用歌词")
        controller.lyric_request += 1
        if controller.lyric_task:
            controller.lyric_task.cancel()
        suffix = ".yrc" if result.get("format") == "yrc" else ".lrc"
        filename = hashlib.sha256((controller.track["key"] + text).encode()).hexdigest() + suffix
        directory = controller.store.directory / "imports"
        directory.mkdir(exist_ok=True)
        (directory / filename).write_text(text, encoding="utf-8")
        controller.store.update_track(controller.track["key"], lyrics={"localFile": filename, "selectionMode": "local"})
        controller.set_lyrics(dict(result, status="ready", source="本地歌词 · " + Path(upload.filename).name))
        await controller.publish()
        return web.json_response(controller.snapshot())

    async def reconnect(request):
        controller.wake.set()
        return web.json_response({"ok": True})

    async def file_response(request):
        filename = request.match_info.get("filename", "index.html")
        if filename not in ("index.html", "app.js", "mv-player.js", "backgrounds.js", "style.css", "privacy.html") + SHARED_ROOT_ASSETS:
            raise web.HTTPNotFound()
        if filename == "index.html":
            return web.Response(text=index_html, content_type="text/html")
        return web.FileResponse(static / filename)

    async def bar_html(request):
        filename = "bar-admin.html" if request.path.rstrip("/").endswith("/bar/admin") else "bar.html"
        try:
            rendered = (static / filename).read_text(encoding="utf-8").replace("__KTV_BASE_PATH__", base_path)
            for asset in ("bar.css", "bar.js"):
                version = hashlib.sha256((static / asset).read_bytes()).hexdigest()[:16]
                rendered = rendered.replace('/bar/' + asset + '"', '/bar/' + asset + '?v=' + version + '"')
            for asset in SHARED_ROOT_ASSETS:
                reference = base_path + "/" + asset + '"'
                if reference in rendered:
                    version = hashlib.sha256((static / asset).read_bytes()).hexdigest()[:16]
                    rendered = rendered.replace(reference, base_path + "/" + asset + '?v=' + version + '"')
        except OSError:
            raise web.HTTPServiceUnavailable(text="点单页面暂时不可用，请稍后再试")
        return web.Response(text=rendered, content_type="text/html")

    async def bar_asset(request):
        return web.FileResponse(static / request.match_info["bar_asset"])

    async def bar_image(request):
        filename = request.match_info["drink_image"]
        if filename not in BAR_DRINK_IMAGES or filename not in bar_image_versions:
            raise web.HTTPNotFound()
        # Only the exact content-version URL can be cached indefinitely.
        request["barImageCache"] = request.query.get("v") == bar_image_versions[filename]
        return web.FileResponse(static / "drinks" / filename, headers={"Content-Type": "image/webp"})

    async def bar_redirect(request):
        raise web.HTTPFound(location=base_path + "/bar/")

    async def start(app):
        if cloud_auth:
            async def watchdog():
                while True:
                    if controller.last_success is None:
                        controller.error = "等待本地采集端连接，请在手机附近的电脑上启动云端同步。"
                    elif now_ms() - controller.last_success >= 3000:
                        controller.error = "本地采集端已离线，请检查手机附近的电脑及网络。"
                    await asyncio.gather(*(close_private_socket(socket) for socket, token in list(cloud_auth.socket_sessions.items())
                                           if not cloud_auth.valid_session(token)), return_exceptions=True)
                    await controller.publish()
                    await asyncio.sleep(0.5)
            controller.poll_task = asyncio.create_task(watchdog())
        elif start_poller:
            if isinstance(controller.reader, AdbReader):
                from .phone_control import PhoneCommandExecutor, PhoneControlError
                try:
                    controller.phone_executor = PhoneCommandExecutor(controller.reader, controller.store.directory / "local-control")
                except (OSError, PhoneControlError):
                    controller.log.warning("点歌控制初始化失败；继续同步播放状态。")
            controller.poll_task = asyncio.create_task(controller.poll())
        if controller.poll_task:
            def report_failure(task):
                if not task.cancelled() and task.exception():
                    error = task.exception()
                    controller.log.error("采样任务退出", exc_info=(type(error), error, error.__traceback__))
            controller.poll_task.add_done_callback(report_failure)

    async def stop(app):
        await controller.close()
        await videos.close()
        if google_login:
            await google_login.close()

    app.router.add_get(base_path + "/bar", bar_redirect)
    app.router.add_get(base_path + "/bar/", bar_html)
    app.router.add_get(base_path + "/bar/admin", bar_html)
    app.router.add_get(base_path + "/bar/admin/", bar_html)
    app.router.add_get(base_path + "/bar/{bar_asset:bar\\.js|bar\\.css}", bar_asset)
    app.router.add_get(base_path + "/bar/drinks/{drink_image:[a-z0-9-]+\\.webp}", bar_image)
    app.router.add_get(base_path + "/api/bar/menu", bar_menu)
    app.router.add_get(base_path + "/api/bar/orders", bar_list)
    app.router.add_post(base_path + "/api/bar/orders", bar_submit)
    app.router.add_post(base_path + "/api/bar/orders/{order_id}/cancel", bar_cancel)
    app.router.add_get(base_path + "/api/bar/admin/orders", bar_admin_list)
    app.router.add_get(base_path + "/api/bar/admin/notifications", bar_notifications)
    app.router.add_post(base_path + "/api/bar/admin/orders/{order_id}/status", bar_status)
    for path, handler in (("/api/state", state), ("/api/clock", clock), ("/ws", websocket),
                          ("/api/info", info), ("/api/health", health), ("/", file_response), ("/{filename}", file_response)):
        app.router.add_get(base_path + path, handler)
    for path, handler in (("/api/settings", settings), ("/api/lyrics/search", search),
                          ("/api/lyrics/select", select), ("/api/lyrics/import", import_lyrics),
                          ("/api/reconnect", reconnect), ("/api/login", login), ("/api/logout", logout)):
        app.router.add_post(base_path + path, handler)
    app.router.add_get(base_path + "/api/account", account)
    app.router.add_get(base_path + "/api/mv", music_video)
    app.router.add_post(base_path + "/api/background", select_background)
    app.router.add_get(base_path + "/api/account/history", account_history)
    app.router.add_get(base_path + "/api/playback-history", playback_history)
    app.router.add_get(base_path + "/api/playback-history/random", random_playback_song)
    app.router.add_post(base_path + "/api/auth/google/challenge", google_challenge)
    app.router.add_post(base_path + "/api/auth/google", google_signin)
    app.router.add_post(base_path + "/api/auth/google/logout", google_signout)
    app.router.add_post(base_path + "/api/songs/search", song_search)
    app.router.add_post(base_path + "/api/queue/{action:add|remove|move}", song_action)
    app.router.add_post(base_path + "/api/control/{action:play|next|pause|resume}", song_action)
    app.router.add_post(base_path + "/api/control/auto-next", auto_next)
    app.router.add_post(base_path + "/api/interactions", interaction)
    app.router.add_get(base_path + "/api/gifts", gifts_list)
    app.router.add_post(base_path + "/api/gifts/request", gifts_request)
    app.router.add_post(base_path + "/api/gifts/{gift_id}/decision", gifts_decision)
    if cloud_auth:
        app.router.add_post(base_path + "/api/ingest", ingest)
    if base_path:
        async def redirect(request):
            raise web.HTTPPermanentRedirect(location=base_path + "/")
        app.router.add_get(base_path, redirect)
    app.on_startup.append(start)
    app.on_cleanup.append(stop)
    return app


def setup_logging(directory):
    logger = logging.getLogger("ktv.playback")
    logger.setLevel(logging.INFO)
    handler = RotatingFileHandler(Path(directory) / "playback.jsonl", maxBytes=5 * 1024 * 1024, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    logger.propagate = False
