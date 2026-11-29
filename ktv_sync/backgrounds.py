"""Related public embeds, with an offline visual fallback for every song."""
import asyncio
import copy
import html
import json
import os
import re
import socket
from collections import OrderedDict
from pathlib import Path
import aiohttp
from .mv import MVManager
from .scenery import theme_for, scenic_title, NON_VISUAL


def clean_title(value):
    return html.unescape(re.sub(r'<[^>]*>', '', str(value or '')))[:300]


def related(rows, track):
    title = re.sub(r'\s+', '', re.split(r'[（(\[【]', track.get('title', ''), maxsplit=1)[0]).casefold()
    artist = track.get('artist', '').casefold()
    if not title:
        return []
    matches = [row for row in rows if title in re.sub(r'\s+', '', row['title']).casefold()]
    return sorted(matches, key=lambda row: (bool(re.search(r'纯音|音频|hi.?res|无损|黑胶', row['title'], re.I)), artist not in row['title'].casefold()))[:4]


class BackgroundManager(MVManager):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.scenery_cache = OrderedDict()
        self.scenery_jobs = {}
        self.youtube_key = os.environ.get('KTV_YOUTUBE_API_KEY', '').strip()
        key_file = os.environ.get('KTV_YOUTUBE_API_KEY_FILE')
        if key_file:
            try:
                self.youtube_key = Path(key_file).read_text().strip()
            except OSError:
                pass

    async def _external_json(self, url, params):
        # The server API key is restricted to its public IPv4 address.
        family = socket.AF_INET if url.startswith('https://www.googleapis.com/') else socket.AF_UNSPEC
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6),
                connector=aiohttp.TCPConnector(family=family),
                cookie_jar=aiohttp.DummyCookieJar(), trust_env=True,
                headers={'User-Agent': 'Mozilla/5.0', **({'Referer': 'https://www.bilibili.com/'} if 'api.bilibili.com/' in url else {})}) as session:
            async with session.get(url, params=params, allow_redirects=False) as response:
                if response.status != 200:
                    return {}
                body = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    body.extend(chunk)
                    if len(body) > 2_000_000:
                        return {}
                return json.loads(body)

    async def _bilibili(self, track):
        rows = await self._bilibili_search(track, track['title'])
        base_title = re.split(r'[（(\[【]', track['title'], maxsplit=1)[0].strip()
        if not rows and base_title and base_title != track['title']:
            rows = await self._bilibili_search(track, base_title)
        return rows

    async def _bilibili_search(self, track, query_title):
        result = await self._external_json('https://api.bilibili.com/x/web-interface/search/type',
            {'search_type': 'video', 'keyword': query_title + ' ' + track['artist'], 'page': 1})
        if not isinstance(result, dict) or result.get('code') != 0:
            return []
        rows = []
        for item in (result.get('data') or {}).get('result', [])[:20]:
            identifier = item.get('bvid', '')
            if re.fullmatch(r'BV[A-Za-z0-9]{10}', identifier):
                rows.append({'provider': 'bilibili', 'id': identifier,
                    'title': clean_title(item.get('title')), 'match': 'related',
                    'source': 'https://www.bilibili.com/video/' + identifier})
        return related(rows, track)

    async def _youtube(self, track):
        if not self.youtube_key:
            return []
        result = await self._external_json('https://www.googleapis.com/youtube/v3/search',
            {'part': 'snippet', 'type': 'video', 'videoEmbeddable': 'true',
             'videoSyndicated': 'true', 'maxResults': 5, 'safeSearch': 'moderate',
             'q': track['title'] + ' ' + track['artist'], 'key': self.youtube_key})
        rows = []
        for item in result.get('items', [])[:5]:
            identifier = (item.get('id') or {}).get('videoId', '')
            if re.fullmatch(r'[A-Za-z0-9_-]{11}', identifier):
                rows.append({'provider': 'youtube', 'id': identifier,
                    'title': clean_title((item.get('snippet') or {}).get('title')), 'match': 'related',
                    'source': 'https://www.youtube.com/watch?v=' + identifier})
        return related(rows, track)

    async def _resolve(self, track, candidate):
        async def best_effort(call):
            try:
                return await call
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
                return []
        native, bili, youtube = await asyncio.gather(
            best_effort(asyncio.wait_for(super()._resolve(track, candidate), 10)),
            best_effort(self._bilibili(track)), best_effort(self._youtube(track)))
        if not isinstance(native, dict):
            native = {'status': 'not_found'}
        # YouTube exposes a playback clock and seek API; Bili is approximate.
        choices = youtube + bili
        native.update(choices=choices, youtubeConfigured=bool(self.youtube_key))
        if native['status'] != 'ready':
            native.update(status='background', url=None,
                          message='可播放相关视频，或使用动态氛围背景', _ttl=300)
        return native

    async def with_scenery(self, track, result, lyrics=None):
        """Only search scenery when no MV or visual song candidate was found."""
        if result.get('status') == 'ready':
            return result
        choices = [c for c in result.get('choices', [])
                   if c.get('match') != 'scenery' and not NON_VISUAL.search(c.get('title', ''))]
        if choices:
            return dict(result, choices=choices)
        theme = theme_for(track, lyrics)
        rows = await self.scenery(theme)
        return dict(result, status='background', url=None, choices=rows,
                    sceneryTheme=theme[0], message='按歌词意象寻找空镜；无可用视频时保留动态背景')

    async def scenery(self, theme):
        if self._closed:
            return []
        key = theme[0]
        cached = self.scenery_cache.get(key)
        if cached and cached[0] > self._clock():
            self.scenery_cache.move_to_end(key)
            return copy.deepcopy(cached[1])
        self.scenery_cache.pop(key, None)
        if key not in self.scenery_jobs:
            if len(self.scenery_jobs) >= 8:
                return []
            self.scenery_jobs[key] = asyncio.create_task(self._find_scenery(theme))
        return copy.deepcopy(await asyncio.shield(self.scenery_jobs[key]))

    async def _find_scenery(self, theme):
        async def search(provider):
            try:
                if provider == 'youtube':
                    if not self.youtube_key:
                        return []
                    result = await self._external_json('https://www.googleapis.com/youtube/v3/search',
                        {'part': 'snippet', 'type': 'video', 'videoEmbeddable': 'true',
                         'videoSyndicated': 'true', 'maxResults': 5, 'safeSearch': 'strict',
                         'videoDuration': 'long', 'q': theme[2], 'key': self.youtube_key})
                    items = [((item.get('id') or {}).get('videoId', ''), clean_title((item.get('snippet') or {}).get('title')))
                             for item in result.get('items', [])[:5]]
                    pattern = r'[A-Za-z0-9_-]{11}'
                else:
                    result = await self._external_json('https://api.bilibili.com/x/web-interface/search/type',
                        {'search_type': 'video', 'keyword': theme[3], 'duration': 3, 'page': 1})
                    if result.get('code') != 0:
                        return []
                    items = [(item.get('bvid', ''), clean_title(item.get('title')))
                             for item in (result.get('data') or {}).get('result', [])[:20]]
                    pattern = r'BV[A-Za-z0-9]{10}'
                return [{'provider': provider, 'id': identifier, 'title': title,
                         'match': 'scenery', 'sceneLabel': theme[0]}
                        for identifier, title in items if isinstance(identifier, str)
                        and re.fullmatch(pattern, identifier) and scenic_title(title)
                        and (not theme[1] or re.search(theme[1], title, re.I))][:3]
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
                return []
        try:
            youtube, bili = await asyncio.gather(search('youtube'), search('bilibili'))
            rows = youtube + bili
            self.scenery_cache[theme[0]] = (self._clock() + (21600 if rows else 300), rows)
            while len(self.scenery_cache) > 32:
                self.scenery_cache.popitem(last=False)
            return rows
        finally:
            self.scenery_jobs.pop(theme[0], None)

    async def close(self):
        tasks = list(self.scenery_jobs.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.scenery_jobs.clear()
        self.scenery_cache.clear()
        await super().close()
