import asyncio
import os
import unittest
from unittest.mock import AsyncMock, patch

from ktv_sync.backgrounds import BackgroundManager
from ktv_sync.scenery import theme_for, scenic_title

TRACK = {'title': '无名的歌', 'artist': '歌手'}
LYRICS = {'lines': [{'text': '海风吹过沙滩'}, {'text': '望着海浪'}]}


class SceneryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch.dict(os.environ, {'KTV_YOUTUBE_API_KEY': 'test-key', 'KTV_YOUTUBE_API_KEY_FILE': ''}):
            self.manager = BackgroundManager()

    async def asyncTearDown(self):
        await self.manager.close()

    def test_themes_use_lyrics_before_title_and_ignore_credits(self):
        self.assertEqual(theme_for(dict(TRACK, title='城市'), LYRICS)[0], '海边')
        self.assertEqual(theme_for(dict(TRACK, title='雨夜'))[0], '雨夜')
        self.assertEqual(theme_for(TRACK, {'lines': [{'text': '作词：海风'}]})[0], '自然风景')
        self.assertTrue(scenic_title('Ocean waves cinematic scenery 4K'))
        for title in ('Ocean tutorial', '雨夜 纯音乐', '城市 游戏 解说', '歌词视频 风景'):
            self.assertFalse(scenic_title(title))

    async def test_mv_and_visual_song_candidates_do_not_trigger_scenery_search(self):
        self.manager.scenery = AsyncMock()
        for result in ({'status': 'ready'}, {'status': 'background', 'choices': [{'title': 'live concert'}]}):
            await self.manager.with_scenery(TRACK, result, LYRICS)
        self.manager.scenery.assert_not_awaited()

    async def test_queries_contain_theme_only_and_candidates_are_labelled(self):
        async def response(url, params):
            if 'googleapis' in url:
                self.assertEqual(params['q'], 'ocean waves coast cinematic scenery')
                self.assertEqual(params['videoEmbeddable'], 'true')
                return {'items': [{'id': {'videoId': 'abcdefghijk'}, 'snippet': {'title': 'Ocean waves cinematic scenery'}}]}
            self.assertEqual(params['keyword'], '海边 海浪 空镜 风景')
            return {'code': 0, 'data': {'result': [
                {'bvid': 'BV1Fo4y1T7he', 'title': '<em>海边</em> 风景 空镜'},
                {'bvid': '../../unsafe', 'title': '海边 风景'},
                {'bvid': 'BV1tM4y1m7FF', 'title': '海边 拍摄教程'}]}}
        self.manager._external_json = AsyncMock(side_effect=response)
        result = await self.manager.with_scenery(TRACK, {'status': 'not_found'}, LYRICS)
        self.assertEqual(result['sceneryTheme'], '海边')
        self.assertEqual(len(result['choices']), 2)
        self.assertTrue(all(c['match'] == 'scenery' for c in result['choices']))
        self.assertNotIn('test-key', str(result))
        self.assertNotIn('海风吹过沙滩', str(self.manager._external_json.call_args_list))

    async def test_theme_cache_coalesces_across_songs_and_cannot_be_mutated(self):
        self.manager._external_json = AsyncMock(return_value={'items': [
            {'id': {'videoId': 'abcdefghijk'}, 'snippet': {'title': 'Ocean cinematic scenery'}}]})
        a, b = await asyncio.gather(*[self.manager.with_scenery(TRACK, {'status': 'not_found'}, LYRICS) for _ in range(2)])
        a['choices'].clear()
        c = await self.manager.with_scenery(dict(TRACK, title='其他歌'), {'status': 'not_found'}, LYRICS)
        self.assertEqual(b['choices'], c['choices'])
        self.assertEqual(self.manager._external_json.await_count, 2)

    async def test_empty_results_cached_and_network_failure_preserves_fallback(self):
        self.manager._external_json = AsyncMock(side_effect=asyncio.TimeoutError())
        for _ in range(2):
            result = await self.manager.with_scenery(TRACK, {'status': 'unavailable'}, LYRICS)
            self.assertEqual(result['choices'], [])
            self.assertEqual(result['status'], 'background')
        self.assertEqual(self.manager._external_json.await_count, 2)

    async def test_audio_only_result_uses_scenery_and_lyrics_refine_prepared_theme(self):
        self.manager.scenery = AsyncMock(return_value=[{'provider': 'youtube', 'id': 'abcdefghijk', 'match': 'scenery'}])
        result = await self.manager.with_scenery(TRACK, {'status': 'background', 'choices': [{'title': 'HiRes 纯音乐'}]}, LYRICS)
        self.assertEqual(result['sceneryTheme'], '海边')
        refined = await self.manager.with_scenery(TRACK, result, {'lines': [{'text': '雨夜 雨滴'}]})
        self.assertEqual(refined['sceneryTheme'], '雨夜')

    async def test_no_key_still_tries_bilibili(self):
        self.manager.youtube_key = ''
        self.manager._external_json = AsyncMock(return_value={'code': 0, 'data': {'result': []}})
        await self.manager.with_scenery(TRACK, {'status': 'not_found'}, LYRICS)
        self.assertEqual(self.manager._external_json.await_count, 1)
        self.assertIn('bilibili', self.manager._external_json.call_args.args[0])
