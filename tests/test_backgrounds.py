import asyncio
import os
import unittest
from unittest.mock import AsyncMock, patch
from ktv_sync.backgrounds import BackgroundManager, clean_title, related
from ktv_sync.mv import MVManager

TRACK = dict(title='少年锦时', artist='赵雷', durationMs=308600)

class BackgroundTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch.dict(os.environ, {'KTV_YOUTUBE_API_KEY': '', 'KTV_YOUTUBE_API_KEY_FILE': ''}):
            self.manager = BackgroundManager()
    async def asyncTearDown(self):
        await self.manager.close()
    async def test_no_key_makes_no_youtube_request(self):
        self.manager._external_json = AsyncMock()
        self.assertEqual(await self.manager._youtube(TRACK), [])
        self.manager._external_json.assert_not_awaited()
    async def test_bili_cleans_title_filters_ids_and_unrelated_results(self):
        self.manager._external_json = AsyncMock(return_value={'code': 0, 'data': {'result': [
            dict(bvid='BV1Fo4y1T7he', title='<em>少年锦时</em> 赵雷 现场'),
            dict(bvid='BV1tM4y1m7FF', title='其他歌'),
            dict(bvid='../../bad', title='少年锦时') ]}})
        result = await self.manager._bilibili(TRACK)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['title'], '少年锦时 赵雷 现场')
        self.assertEqual(result[0]['match'], 'related')
    async def test_youtube_filters_embeddable_and_keeps_key_off_manifest(self):
        self.manager.youtube_key = 'test-private-key'
        self.manager._external_json = AsyncMock(return_value={'items': [
            {'id': {'videoId': 'abcdefghijk'}, 'snippet': {'title': '少年锦时 cover'}},
            {'id': {'videoId': 'bad!'}, 'snippet': {'title': '少年锦时'}}]})
        result = await self.manager._youtube(TRACK)
        self.assertEqual(len(result), 1)
        params = self.manager._external_json.call_args.args[1]
        self.assertEqual(params['videoEmbeddable'], 'true')
        self.assertNotIn('test-private-key', str(result))
    async def test_source_failure_preserves_other_choices(self):
        with patch.object(MVManager, '_resolve', AsyncMock(side_effect=RuntimeError('blocked'))):
            self.manager._bilibili = AsyncMock(return_value=[dict(provider='bilibili', id='BV1Fo4y1T7he')])
            self.manager._youtube = AsyncMock(side_effect=asyncio.TimeoutError())
            result = await self.manager.resolve(TRACK)
        self.assertEqual(result['status'], 'background')
        self.assertEqual(len(result['choices']), 1)
    async def test_all_sources_fail_returns_ambient_without_raising(self):
        with patch.object(MVManager, '_resolve', AsyncMock(side_effect=ValueError())):
            self.manager._bilibili = AsyncMock(side_effect=TypeError())
            self.manager._youtube = AsyncMock(return_value=[])
            result = await self.manager.resolve(TRACK)
        self.assertEqual(result['status'], 'background')
        self.assertEqual(result['choices'], [])
    async def test_ready_native_preserved_and_cache_coalesces(self):
        with patch.object(MVManager, '_resolve', AsyncMock(return_value={'status':'ready','url':'https://test.vod.126.net/a.mp4','_ttl':600})) as native:
            self.manager._bilibili = AsyncMock(return_value=[])
            self.manager._youtube = AsyncMock(return_value=[])
            a, b = await asyncio.gather(self.manager.resolve(TRACK), self.manager.resolve(TRACK))
            a['choices'].append('changed')
            c = await self.manager.resolve(TRACK)
            self.assertEqual(b, c)
            self.assertEqual(c['status'], 'ready')
            self.assertEqual(native.await_count, 1)
    def test_video_ranked_before_audio_only_and_artist_preferred(self):
        rows = [{'title':'少年锦时 HiRes 赵雷'}, {'title':'少年锦时 翻唱'}, {'title':'少年锦时 赵雷 现场'}]
        self.assertEqual(related(rows, TRACK)[0]['title'], '少年锦时 赵雷 现场')
        self.assertEqual(clean_title('<em>歌</em> &amp; MV'), '歌 & MV')
    async def test_version_suffix_retries_base_song_query(self):
        self.manager._external_json = AsyncMock(side_effect=[{'code':0,'data':{'result':[]}},
            {'code':0,'data':{'result':[dict(bvid='BV1Fo4y1T7he', title='少年锦时 赵雷 现场')]}}])
        result = await self.manager._bilibili(dict(TRACK, title='少年锦时 (Live)'))
        self.assertEqual(len(result), 1)
        self.assertEqual(self.manager._external_json.call_args.args[1]['keyword'], '少年锦时 赵雷')
