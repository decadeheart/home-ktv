"""Bounded video search before phone dispatch; polling never waits on the network."""
import asyncio
import copy
import json
import time
from collections import OrderedDict


class VideoPreparation:
    def __init__(self, videos, timeout=12, clock=time.monotonic):
        self.videos, self.timeout, self.clock = videos, timeout, clock
        self.jobs = {}
        self.results = OrderedDict()
        self.closed = False

    @staticmethod
    def key(song):
        return json.dumps([song.get(k) for k in ('id', 'title', 'artist', 'album', 'durationMs')], ensure_ascii=False)

    def cached(self, song):
        key = self.key(song)
        row = self.results.get(key)
        if row and row[0] > self.clock():
            return copy.deepcopy(row[2])
        self.results.pop(key, None)
        return None

    def ensure(self, songs):
        if self.closed:
            return
        wanted = {self.key(song): dict(song) for song in songs if song}
        for key, task in list(self.jobs.items()):
            if key not in wanted:
                task.cancel()
                self.jobs.pop(key, None)
        for key, song in wanted.items():
            if key not in self.jobs and self.cached(song) is None:
                self.jobs[key] = asyncio.create_task(self._search(key, song))

    async def _search(self, key, song):
        async def resolve():
            result = await self.videos.resolve(song, dict(song, provider='netease'))
            if hasattr(self.videos, 'with_scenery'):
                result = await self.videos.with_scenery(song, result)
            return result
        try:
            try:
                result = await asyncio.wait_for(resolve(), self.timeout)
            except asyncio.CancelledError:
                raise
            except Exception:
                result = {'status': 'background', 'choices': [], 'message': '视频搜索超时或不可用，使用动态背景'}
            self.results[key] = (self.clock() + 30, song, result)
            self.results.move_to_end(key)
            while len(self.results) > 16:
                self.results.popitem(last=False)
        finally:
            if self.jobs.get(key) is asyncio.current_task():
                self.jobs.pop(key, None)

    def for_track(self, track, candidate=None):
        # Reuse only the intended song/version; phone metadata has no catalog ID.
        for expiry, song, result in reversed(list(self.results.values())):
            if expiry <= self.clock():
                continue
            if any((track.get(k) or '').strip().casefold() != (song.get(k) or '').strip().casefold() for k in ('title', 'artist')):
                continue
            if candidate and str(candidate.get('id')) != str(song.get('id')):
                continue
            if track.get('durationMs') and song.get('durationMs') and abs(track['durationMs'] - song['durationMs']) > 2000:
                continue
            if track.get('album') and song.get('album') and track['album'] != song['album']:
                continue
            return copy.deepcopy(result)
        return None

    async def close(self):
        self.closed = True
        tasks = list(self.jobs.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.jobs.clear()
        self.results.clear()
