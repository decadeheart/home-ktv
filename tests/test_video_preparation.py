import asyncio
import unittest
from unittest.mock import AsyncMock
from ktv_sync.server import Controller
from ktv_sync.song_control import SongControl
from ktv_sync.video_preparation import VideoPreparation
from tests.test_song_control import Clock, MemoryStore

SONG = dict(id='123', title='Song', artist='Artist', album='Album', durationMs=200000)


class PreparationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.videos = AsyncMock()
        self.videos.resolve.return_value = {'status': 'ready', 'url': 'https://test.vod.126.net/a.mp4', 'choices': []}
        self.videos.with_scenery.side_effect = lambda track, result: result
        self.now = 0
        self.prep = VideoPreparation(self.videos, timeout=.02, clock=lambda: self.now)

    async def asyncTearDown(self):
        await self.prep.close()

    async def finish(self):
        await asyncio.gather(*list(self.prep.jobs.values()))

    async def test_coalesces_and_reuses_search_for_phone_metadata(self):
        self.prep.ensure([SONG, SONG])
        self.assertIsNone(self.prep.cached(SONG))
        await self.finish()
        self.prep.ensure([SONG])
        self.assertEqual(self.videos.resolve.await_count, 1)
        result = self.prep.for_track(dict(SONG, album=None))
        self.assertEqual(result['status'], 'ready')
        result['choices'].append('changed')
        self.assertEqual(self.prep.cached(SONG)['choices'], [])

    async def test_scenery_completes_before_background_result_is_cached(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def scenery(track, result):
            started.set()
            await release.wait()
            return {'status': 'background', 'choices': [{'provider': 'youtube', 'id': 'abcdefghijk', 'match': 'scenery'}]}
        self.videos.with_scenery.side_effect = scenery
        self.prep.timeout = 1
        self.prep.ensure([SONG])
        await started.wait()
        self.assertIsNone(self.prep.cached(SONG))
        release.set()
        await self.finish()
        self.assertEqual(self.prep.cached(SONG)['choices'][0]['match'], 'scenery')

    async def test_other_versions_do_not_reuse_preparation(self):
        self.prep.ensure([SONG])
        await self.finish()
        for changes in ({'title': 'Other'}, {'artist': 'Other'}, {'album': 'Live'}, {'durationMs': 220000}):
            self.assertIsNone(self.prep.for_track(dict(SONG, **changes)))
        self.assertIsNone(self.prep.for_track(SONG, {'id': '456'}))
        self.now = 31
        self.assertIsNone(self.prep.for_track(SONG))

    async def test_timeout_confirms_ambient_fallback(self):
        async def slow(*args):
            await asyncio.Event().wait()
        self.videos.resolve.side_effect = slow
        self.prep.ensure([SONG])
        await self.finish()
        self.assertEqual(self.prep.cached(SONG)['status'], 'background')

    async def test_reordered_queue_cancels_obsolete_job(self):
        async def slow(*args):
            await asyncio.Event().wait()
        self.videos.resolve.side_effect = slow
        self.prep.ensure([SONG])
        old = list(self.prep.jobs.values())[0]
        self.prep.ensure([dict(SONG, id='456')])
        await asyncio.sleep(0)
        self.assertTrue(old.cancelled())
        self.assertIsNone(self.prep.cached(SONG))

    async def test_source_error_does_not_block_music_forever(self):
        self.videos.resolve.side_effect = RuntimeError('offline')
        self.prep.ensure([SONG])
        await self.finish()
        self.assertEqual(self.prep.cached(SONG)['choices'], [])

    def controller(self, automatic=False, queued=True):
        clock = Clock()
        control = SongControl(MemoryStore(), 'server-1', clock, auto_next_default=automatic)
        old = dict(id='456', title='Previous', artist='Artist', durationMs=30000, provider='netease')
        control.register_songs([SONG, old])

        def observe(position, native=False):
            clock.advance(500)
            sample = dict(serverTimeMs=clock(), trackKey='native' if native else 'old',
                          title='Native playlist' if native else old['title'], artist=old['artist'],
                          active=True, state='PLAYING', speed=1, syncStatus='estimated',
                          estimatedPositionMs=position, rawPositionMs=0,
                          rawUpdatedMs=2000 if native else 1000, durationMs=None)
            control.observe(sample, 'bridge-1', ['play-song-v1'], duration_hint=None if native else old)

        observe(15000)
        if queued:
            control.add(SONG['id'], 'queue-request')
        if automatic:
            for position in range(15500, 30000, 500):
                observe(position)
            observe(0, native=True)
            self.assertEqual(control.command['trigger'], 'auto')
        elif queued:
            control.next('next-request')
        else:
            control.play(SONG['id'], 'play-request')
        controller = object.__new__(Controller)
        controller.song_control = control
        controller.video_preparation = self.prep
        return controller

    async def test_natural_end_delivers_queue_head_without_waiting_for_slow_video(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def slow(*args):
            started.set()
            await release.wait()
            return {'status': 'background', 'choices': []}

        self.videos.resolve.side_effect = slow
        self.prep.timeout = 1
        controller = self.controller(automatic=True)
        selected = controller.song_control.command['song']
        controller.prepare_videos()
        await started.wait()
        self.assertIsNone(self.prep.cached(selected))
        expiry = controller.song_control.command['expiresAtMs']
        command = controller.song_delivery('bridge-1')
        self.assertIsNotNone(command)
        self.assertEqual(command['action'], 'play')
        self.assertEqual(command['song']['id'], SONG['id'])
        self.assertEqual(controller.song_control.command['status'], 'sent')
        self.assertEqual(controller.song_control.command['expiresAtMs'], expiry)
        self.assertEqual(len(controller.song_control.queue), 1)
        self.assertIsNone(self.prep.cached(selected))
        release.set()
        await self.finish()
        self.assertIsNotNone(self.prep.cached(selected))

    async def test_sent_direct_play_keeps_background_prefetch_running(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def slow(*args):
            started.set()
            await release.wait()
            return {'status': 'background', 'choices': []}

        self.videos.resolve.side_effect = slow
        self.prep.timeout = 1
        controller = self.controller(queued=False)
        command = controller.song_delivery('bridge-1')
        self.assertIsNotNone(command)
        selected = command['song']
        await started.wait()
        original_job = self.prep.jobs[self.prep.key(selected)]
        controller.prepare_videos()
        self.assertIs(self.prep.jobs[self.prep.key(selected)], original_job)
        self.assertFalse(original_job.cancelled())
        self.assertEqual(controller.song_delivery('bridge-1')['id'], command['id'])
        release.set()
        await self.finish()
        self.assertIsNotNone(self.prep.cached(selected))

    async def test_unavailable_video_never_prevents_manual_next_delivery(self):
        self.videos.resolve.side_effect = RuntimeError('offline')
        controller = self.controller()
        command = controller.song_delivery('bridge-1')
        self.assertIsNotNone(command)
        self.assertEqual(command['song']['id'], SONG['id'])
        self.assertEqual(len(controller.song_control.queue), 1)
        await self.finish()
        self.assertEqual(self.prep.cached(command['song'])['status'], 'background')
