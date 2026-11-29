import asyncio
import hashlib
import json
import re
import tempfile
import unittest
from pathlib import Path

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from ktv_sync.server import APP_CONFIG, Controller, Store, make_app, now_ms


def sample(key="one", state="PLAYING", position=12000, **metadata):
    result = {"serial": "phone", "trackKey": key, "title": "测试歌曲", "artist": "测试歌手",
            "album": None, "durationMs": None, "state": state, "speed": 1,
            "serverTimeMs": now_ms(), "estimatedPositionMs": position,
            "rawPositionMs": position, "rawUpdatedMs": 2306929381,
            "syncStatus": "estimated", "sampleRttMs": 100}
    result.update(metadata)
    return result


class FakeManager:
    async def search(self, *args):
        return []

    async def fetch(self, candidate):
        return {"format": "lrc", "lines": [{"startMs": 1000, "endMs": 2000, "text": "测试"}], "source": "test"}


class SlowViewer:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.snapshots = []
        self.active_sends = 0
        self.max_active_sends = 0
        self.cancelled = False
        self.closed = False

    async def send_json(self, snapshot):
        self.snapshots.append(snapshot)
        self.active_sends += 1
        self.max_active_sends = max(self.max_active_sends, self.active_sends)
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        finally:
            self.active_sends -= 1

    async def close(self):
        self.closed = True


def candidate(identifier, **values):
    result = {"id": str(identifier), "provider": "netease", "title": "测试歌曲",
              "artist": "测试歌手", "album": "普通专辑", "durationMs": 180000}
    result.update(values)
    return result


def fetched_lyrics(record, format="lrc"):
    timed = format in ("lrc", "yrc")
    return {"id": record["id"], "format": format, "durationMs": record.get("durationMs"),
            "lines": [{"startMs": 1000 if timed else None, "endMs": 2000 if timed else None,
                       "text": "歌词 " + record["id"]}], "source": "test"}


class CandidateManager(FakeManager):
    def __init__(self, candidates, outcomes=None):
        self.candidates = candidates
        self.outcomes = outcomes or {}
        self.search_calls = []
        self.fetch_calls = []

    async def search(self, *args):
        self.search_calls.append(args)
        return list(self.candidates)

    async def fetch(self, record):
        self.fetch_calls.append(record["id"])
        result = self.outcomes.get(record["id"])
        if isinstance(result, Exception):
            raise result
        return dict(result) if result is not None else fetched_lyrics(record)


class NonCancellableFetchManager(CandidateManager):
    def __init__(self, candidates, delayed_id):
        super().__init__(candidates)
        self.delayed_id = delayed_id
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def fetch(self, record):
        if record["id"] == self.delayed_id:
            self.started.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                await self.release.wait()
        return await super().fetch(record)


async def finish_lyrics(controller):
    if controller.lyric_task:
        await asyncio.wait_for(controller.lyric_task, timeout=1)


class ControllerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.controller = Controller(None, FakeManager(), Store(Path(self.temp.name)))

    async def asyncTearDown(self):
        await self.controller.close()
        self.temp.cleanup()

    async def test_broadcast_coalesces_to_latest_and_default_publish_still_waits(self):
        viewer = SlowViewer()
        self.controller.clients.add(viewer)
        await self.controller.publish(wait_for_clients=False)
        worker = self.controller._broadcast_task
        await asyncio.wait_for(viewer.started.wait(), .5)
        waiting = asyncio.create_task(self.controller.publish())
        await asyncio.sleep(0)
        completed = self.controller._broadcast_pending[1]
        for offset in range(100):
            self.controller.store.values['globalOffsetMs'] = offset
            await self.controller.publish(wait_for_clients=False)
            self.assertIs(self.controller._broadcast_task, worker)
            self.assertIs(self.controller._broadcast_pending[1], completed)
        self.assertFalse(waiting.done())
        self.assertEqual(len(viewer.snapshots), 1)
        latest = self.controller.seq
        viewer.release.set()
        await asyncio.wait_for(waiting, .5)
        await asyncio.wait_for(worker, .5)
        self.assertEqual([snapshot['seq'] for snapshot in viewer.snapshots], [1, latest])
        self.assertEqual(viewer.snapshots[-1]['settings']['globalOffsetMs'], 99)
        self.assertEqual(viewer.max_active_sends, 1)
        self.assertIsNone(self.controller._broadcast_task)
        self.assertIsNone(self.controller._broadcast_pending)

    async def test_cancelled_waiter_does_not_cancel_shared_broadcast(self):
        viewer = SlowViewer()
        self.controller.clients.add(viewer)
        waiting = asyncio.create_task(self.controller.publish())
        await asyncio.wait_for(viewer.started.wait(), .5)
        worker = self.controller._broadcast_task
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        await self.controller.publish(wait_for_clients=False)
        viewer.release.set()
        await asyncio.wait_for(worker, .5)
        self.assertEqual([snapshot['seq'] for snapshot in viewer.snapshots], [1, 2])
        self.assertFalse(viewer.cancelled)

    async def test_close_cancels_active_and_pending_broadcasts(self):
        viewer = SlowViewer()
        self.controller.clients.add(viewer)
        waiting = asyncio.create_task(self.controller.publish())
        await asyncio.wait_for(viewer.started.wait(), .5)
        worker = self.controller._broadcast_task
        await self.controller.publish(wait_for_clients=False)
        pending = self.controller._broadcast_pending[1]
        await asyncio.wait_for(self.controller.close(), .5)
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        self.assertTrue(worker.done())
        self.assertTrue(pending.cancelled())
        self.assertTrue(viewer.cancelled)
        self.assertTrue(viewer.closed)
        self.assertFalse(self.controller.clients)
        self.assertIsNone(self.controller._broadcast_task)
        self.assertIsNone(self.controller._broadcast_pending)
        sequence = self.controller.seq
        await self.controller.publish(wait_for_clients=False)
        self.assertEqual(self.controller.seq, sequence)

    async def test_close_before_worker_starts_discards_unsent_snapshot(self):
        viewer = SlowViewer()
        self.controller.clients.add(viewer)
        await self.controller.publish(wait_for_clients=False)
        pending = self.controller._broadcast_pending[1]
        worker = self.controller._broadcast_task
        await self.controller.close()
        self.assertTrue(worker.done())
        self.assertTrue(pending.cancelled())
        self.assertEqual(viewer.snapshots, [])
        self.assertTrue(viewer.closed)
        self.assertIsNone(self.controller._broadcast_task)
        self.assertIsNone(self.controller._broadcast_pending)

    async def test_control_duration_hint_never_uses_display_duration_or_lyric_offsets(self):
        self.controller.set_lyrics({"status": "ready", "durationMs": 99999, "lines": []})
        self.assertIsNone(self.controller.control_duration_hint(sample()))
        saved = candidate(108138)
        self.controller.store.update_track("one", offsetMs=60000,
                                           lyrics={"candidate": saved, "selectionMode": "auto"})
        hint = self.controller.control_duration_hint(sample())
        self.assertEqual(hint, saved)
        hint["durationMs"] = 1
        self.assertEqual(self.controller.control_duration_hint(sample())["durationMs"], 180000)
        self.assertIsNone(self.controller.control_duration_hint(sample(key="two")))
        self.controller.store.update_track("one", lyrics={"localFile": "test.lrc"})
        self.assertIsNone(self.controller.control_duration_hint(sample()))
        self.controller.store.update_track("one", lyrics={"candidate": candidate(1, provider="lrclib")})
        self.assertIsNone(self.controller.control_duration_hint(sample()))

    async def test_pause_and_bounded_disconnection(self):
        await self.controller.apply_sample(sample(state="PAUSED"))
        self.assertEqual(self.controller.position(now_ms() + 10000), 12000)
        await self.controller.apply_sample(sample())
        self.assertEqual(self.controller.position(self.controller.sample["serverTimeMs"] + 10000), 15000)

    async def test_song_changes_clear_lyrics_and_do_not_reuse_track_offset(self):
        await self.controller.apply_sample(sample())
        self.controller.store.update_track("one", offsetMs=500)
        self.controller.set_lyrics({"status": "ready", "lines": [{"text": "old"}]})
        self.assertEqual(self.controller.snapshot()["settings"]["trackOffsetMs"], 500)
        await self.controller.apply_sample(sample(key="two"))
        self.assertEqual(self.controller.snapshot()["settings"]["trackOffsetMs"], 0)
        self.assertEqual(self.controller.lyrics["lines"], [])
        self.assertEqual(self.controller.generation, 2)

    async def test_old_async_search_result_cannot_replace_new_song(self):
        gate = asyncio.Event()
        class Slow(FakeManager):
            async def search(self, *args):
                try:
                    await gate.wait()
                except asyncio.CancelledError:
                    await gate.wait()  # Model a provider whose request cannot be cancelled.
                return [{"id": 1, "provider": "x", "title": "old", "artist": "old"}]
        self.controller.manager = Slow()
        await self.controller.apply_sample(sample())
        await asyncio.sleep(0)
        oldtask = self.controller.lyric_task
        await self.controller.apply_sample(sample(key=None))
        gate.set()
        await oldtask
        self.assertEqual(self.controller.lyrics["status"], "empty")
        self.assertEqual(self.controller.lyrics["lines"], [])

    async def test_multiple_matching_versions_choose_nearest_duration_automatically(self):
        manager = CandidateManager([candidate(1, durationMs=180000), candidate(2, durationMs=220000)])
        self.controller.manager = manager
        await self.controller.apply_sample(sample(durationMs=220500))
        await finish_lyrics(self.controller)
        self.assertEqual(self.controller.lyrics["status"], "ready")
        self.assertEqual(self.controller.lyrics["id"], "2")
        self.assertEqual(manager.fetch_calls, ["2"])
        saved = self.controller.store.track("one")["lyrics"]
        self.assertEqual(saved["selectionMode"], "auto")
        self.assertEqual(saved["candidate"]["id"], "2")

    async def test_missing_phone_duration_uses_default_version_without_prompt(self):
        manager = CandidateManager([
            candidate(1, title="测试歌曲 (Live)", album="演唱会"),
            candidate(2, title="测试歌曲", album="原版专辑"),
        ])
        self.controller.manager = manager
        await self.controller.apply_sample(sample())
        await finish_lyrics(self.controller)
        self.assertEqual(self.controller.lyrics["status"], "ready")
        self.assertEqual(self.controller.lyrics["id"], "2")
        self.assertIsNone(self.controller.track["durationMs"])

    async def test_failed_first_candidate_automatically_tries_next_and_saves_success(self):
        manager = CandidateManager([candidate(1), candidate(2)], {"1": RuntimeError("temporary provider failure")})
        self.controller.manager = manager
        await self.controller.apply_sample(sample())
        await finish_lyrics(self.controller)
        self.assertEqual(manager.fetch_calls, ["1", "2"])
        self.assertEqual(self.controller.lyrics["status"], "ready")
        self.assertEqual(self.controller.store.track("one")["lyrics"]["candidate"]["id"], "2")

    async def test_empty_first_candidate_automatically_tries_next(self):
        manager = CandidateManager([candidate(1), candidate(2)], {"1": {"format": "lrc", "lines": []}})
        self.controller.manager = manager
        await self.controller.apply_sample(sample())
        await finish_lyrics(self.controller)
        self.assertEqual(manager.fetch_calls, ["1", "2"])
        self.assertEqual(self.controller.lyrics["id"], "2")
        self.assertEqual(self.controller.lyrics["status"], "ready")

    async def test_timed_lyrics_preferred_to_plain_text_fallback(self):
        first, second = candidate(1), candidate(2)
        manager = CandidateManager([first, second], {"1": fetched_lyrics(first, "plain")})
        self.controller.manager = manager
        await self.controller.apply_sample(sample())
        await finish_lyrics(self.controller)
        self.assertEqual(manager.fetch_calls, ["1", "2"])
        self.assertEqual(self.controller.lyrics["format"], "lrc")
        self.assertEqual(self.controller.lyrics["id"], "2")

    async def test_plain_text_kept_when_later_timed_sources_fail(self):
        first, second = candidate(1), candidate(2)
        manager = CandidateManager([first, second], {
            "1": fetched_lyrics(first, "plain"), "2": RuntimeError("unavailable"),
        })
        self.controller.manager = manager
        await self.controller.apply_sample(sample())
        await finish_lyrics(self.controller)
        self.assertEqual(self.controller.lyrics["format"], "plain")
        self.assertEqual(self.controller.lyrics["status"], "ready")
        self.assertEqual(self.controller.lyrics["id"], "1")

    async def test_all_candidates_fail_without_selection_prompt_or_bad_mapping(self):
        records = [candidate(index) for index in range(1, 7)]
        manager = CandidateManager(records, {record["id"]: RuntimeError("unavailable") for record in records})
        self.controller.manager = manager
        await self.controller.apply_sample(sample())
        await finish_lyrics(self.controller)
        self.assertEqual(len(manager.fetch_calls), 5)
        self.assertEqual(self.controller.lyrics["status"], "not_found")
        self.assertEqual(self.controller.lyrics["lines"], [])
        self.assertNotIn("lyrics", self.controller.store.track("one"))

    async def test_real_duration_arriving_later_reranks_auto_using_cached_candidates(self):
        manager = CandidateManager([candidate(1, durationMs=180000), candidate(2, durationMs=230000)])
        self.controller.manager = manager
        await self.controller.apply_sample(sample())
        await finish_lyrics(self.controller)
        self.assertEqual(self.controller.lyrics["id"], "1")
        # Display duration from selected lyrics must not become phone evidence.
        self.assertEqual(self.controller.snapshot()["track"]["durationMs"], 180000)
        self.assertIsNone(self.controller.track["durationMs"])
        generation, request = self.controller.generation, self.controller.lyric_request
        await self.controller.apply_sample(sample(durationMs=230000))
        await finish_lyrics(self.controller)
        self.assertEqual(self.controller.lyrics["id"], "2")
        self.assertEqual(self.controller.generation, generation)
        self.assertGreater(self.controller.lyric_request, request)
        self.assertEqual(len(manager.search_calls), 1)

    async def test_missing_or_jittering_duration_does_not_repeat_auto_selection(self):
        manager = CandidateManager([candidate(1, durationMs=230000)])
        self.controller.manager = manager
        await self.controller.apply_sample(sample(durationMs=230000))
        await finish_lyrics(self.controller)
        request = self.controller.lyric_request
        for duration in (None, 230500, None, 230000):
            await self.controller.apply_sample(sample(durationMs=duration))
            await finish_lyrics(self.controller)
        self.assertEqual(self.controller.lyric_request, request)
        self.assertEqual(manager.fetch_calls, ["1"])

    async def test_failed_duration_reranking_preserves_ready_lyrics_and_mapping(self):
        manager = CandidateManager([candidate(1, durationMs=180000), candidate(2, durationMs=230000)])
        self.controller.manager = manager
        await self.controller.apply_sample(sample())
        await finish_lyrics(self.controller)
        manager.outcomes = {"1": RuntimeError("unavailable"), "2": RuntimeError("unavailable")}
        await self.controller.apply_sample(sample(durationMs=230000))
        await finish_lyrics(self.controller)
        self.assertEqual(self.controller.lyrics["status"], "ready")
        self.assertEqual(self.controller.lyrics["id"], "1")
        self.assertEqual(self.controller.store.track("one")["lyrics"]["candidate"]["id"], "1")

    async def test_saved_manual_and_legacy_choices_ignore_later_duration(self):
        for index, mode in enumerate(("manual", None)):
            with self.subTest(mode=mode):
                key = "manual-" + str(index)
                preferred = candidate(90 + index, durationMs=180000)
                saved = {"candidate": preferred}
                if mode:
                    saved["selectionMode"] = mode
                self.controller.store.update_track(key, lyrics=saved)
                manager = CandidateManager([candidate(2, durationMs=230000)])
                self.controller.manager = manager
                await self.controller.apply_sample(sample(key=key))
                await finish_lyrics(self.controller)
                request = self.controller.lyric_request
                await self.controller.apply_sample(sample(key=key, durationMs=230000))
                await finish_lyrics(self.controller)
                self.assertEqual(self.controller.lyrics["id"], preferred["id"])
                self.assertEqual(self.controller.lyric_request, request)
                self.assertEqual(manager.search_calls, [])
                self.assertEqual(manager.fetch_calls, [preferred["id"]])

    async def test_saved_local_lyrics_ignore_later_duration(self):
        directory = Path(self.temp.name) / "imports"
        directory.mkdir()
        (directory / "favorite.lrc").write_text("[00:01.00]自己的歌词\n", encoding="utf-8")
        self.controller.store.update_track("one", lyrics={"localFile": "favorite.lrc", "selectionMode": "local"})
        manager = CandidateManager([candidate(2, durationMs=230000)])
        self.controller.manager = manager
        await self.controller.apply_sample(sample())
        await finish_lyrics(self.controller)
        request = self.controller.lyric_request
        await self.controller.apply_sample(sample(durationMs=230000))
        await finish_lyrics(self.controller)
        self.assertEqual(self.controller.lyric_request, request)
        self.assertEqual(self.controller.lyrics["lines"][0]["text"], "自己的歌词")
        self.assertEqual(manager.search_calls, [])
        self.assertEqual(manager.fetch_calls, [])

    async def test_uncancellable_old_fetch_cannot_overwrite_new_song_or_persist(self):
        manager = NonCancellableFetchManager([candidate(1)], "1")
        self.controller.manager = manager
        await self.controller.apply_sample(sample())
        await asyncio.wait_for(manager.started.wait(), 1)
        old_task = self.controller.lyric_task
        try:
            # Deliberately leave the old task running: stale-result protection
            # must work independently of whether cancellation succeeds.
            self.controller.lyric_task = None
            manager.candidates = [candidate(2)]
            await self.controller.apply_sample(sample(key="two"))
            await finish_lyrics(self.controller)
            self.assertEqual(self.controller.lyrics["id"], "2")
        finally:
            manager.release.set()
            await asyncio.wait_for(old_task, 1)
        self.assertEqual(self.controller.lyrics["id"], "2")
        self.assertNotIn("lyrics", self.controller.store.track("one"))
        self.assertEqual(self.controller.store.track("two")["lyrics"]["candidate"]["id"], "2")


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_frontend_asset_versions_match_served_content(self):
        for path in ("/", "/index.html"):
            response = await self.client.get(path)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.headers["Permissions-Policy"], "picture-in-picture=()")
            html = await response.text()
            assets = re.findall(r'(?:src|href)="((?:style\.css|mv-player\.js|backgrounds\.js|app\.js)\?v=([a-f0-9]{16}))"', html)
            self.assertEqual(len(assets), 4)
            for url, version in assets:
                asset = await self.client.get("/" + url)
                self.assertEqual(asset.status, 200)
                self.assertEqual(hashlib.sha256(await asset.read()).hexdigest()[:16], version)

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.controller = Controller(None, FakeManager(), Store(Path(self.temp.name)))
        app = make_app(self.controller, port=0, start_poller=False)
        self.server = TestServer(app)
        await self.server.start_server()
        app[APP_CONFIG]["port"] = self.server.port
        self.client = TestClient(self.server)
        await self.client.start_server()
        await self.controller.apply_sample(sample())
        await asyncio.sleep(0)

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def test_full_snapshot_on_websocket_and_settings_persist(self):
        ws = await self.client.ws_connect("/ws")
        state = await ws.receive_json()
        self.assertEqual(state["track"]["key"], "one")
        response = await self.client.post("/api/settings", json={"globalOffsetMs": -300, "trackOffsetMs": 100})
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["settings"], {"globalOffsetMs": -300, "trackOffsetMs": 100})
        reloaded = Store(Path(self.temp.name))
        self.assertEqual(reloaded.track("one")["offsetMs"], 100)
        self.assertEqual(reloaded.values["globalOffsetMs"], -300)
        await ws.close()

    async def test_new_websocket_joins_ordered_broadcast_with_a_slow_viewer(self):
        viewer = SlowViewer()
        self.controller.clients.add(viewer)
        await self.controller.publish(wait_for_clients=False)
        await asyncio.wait_for(viewer.started.wait(), .5)
        ws = await self.client.ws_connect('/ws')
        self.controller.store.values['globalOffsetMs'] = 321
        await self.controller.publish(wait_for_clients=False)
        latest = self.controller.seq
        viewer.release.set()
        initial = await asyncio.wait_for(ws.receive_json(), .5)
        self.assertEqual(initial['seq'], latest)
        self.assertEqual(initial['settings']['globalOffsetMs'], 321)
        await self.controller.publish()
        updated = await asyncio.wait_for(ws.receive_json(), .5)
        self.assertGreater(updated['seq'], initial['seq'])
        self.assertEqual(viewer.max_active_sends, 1)
        await ws.close()

    async def test_stale_select_rejected_and_cross_site_rejected(self):
        response = await self.client.post("/api/lyrics/select", json={"trackGeneration": 0, "candidate": {"id": 1, "provider": "x"}})
        self.assertEqual(response.status, 409)
        response = await self.client.post("/api/settings", json={"globalOffsetMs": 900}, headers={"Origin": "https://example.com"})
        self.assertEqual(response.status, 403)
        self.assertEqual(self.controller.store.values["globalOffsetMs"], 0)
        response = await self.client.post("/api/settings", json={"trackOffsetMs": 100, "trackGeneration": 0})
        self.assertEqual(response.status, 409)

    async def test_import_offset_is_applied_once_and_persists(self):
        form = FormData()
        form.add_field("file", b"[offset:100]\n[00:01.000]Test\n[00:02.000]Line", filename="my.lrc", content_type="text/plain")
        form.add_field("trackGeneration", str(self.controller.generation))
        response = await self.client.post("/api/lyrics/import", data=form)
        self.assertEqual(response.status, 200, await response.text())
        result = await response.json()
        self.assertEqual(result["lyrics"]["format"], "lrc")
        self.assertEqual(self.controller.store.track("one")["lyrics"]["selectionMode"], "local")
        first_time = result["lyrics"]["lines"][0]["startMs"]
        self.assertNotEqual(first_time, 1000)
        self.controller.lyric_request += 1
        await self.controller.resolve_lyrics(self.controller.generation, self.controller.lyric_request)
        self.assertEqual(self.controller.lyrics["lines"][0]["startMs"], first_time)

    async def test_manual_api_selection_persists_and_is_not_replaced_by_duration(self):
        manager = CandidateManager([candidate(1, durationMs=230000)])
        self.controller.manager = manager
        preferred = candidate(99, durationMs=180000)
        response = await self.client.post("/api/lyrics/select", json={
            "trackGeneration": self.controller.generation, "candidate": preferred,
        })
        self.assertEqual(response.status, 200, await response.text())
        saved = Store(Path(self.temp.name)).track("one")["lyrics"]
        self.assertEqual(saved["selectionMode"], "manual")
        self.assertEqual(saved["candidate"]["id"], "99")
        request = self.controller.lyric_request
        await self.controller.apply_sample(sample(durationMs=230000))
        self.assertEqual(self.controller.lyric_request, request)
        self.assertEqual(self.controller.lyrics["id"], "99")
        self.assertEqual(manager.fetch_calls, ["99"])

    async def test_uncancelled_auto_fetch_cannot_overwrite_successful_manual_choice(self):
        manager = NonCancellableFetchManager([candidate(1)], "1")
        self.controller.manager = manager
        await self.controller.apply_sample(sample(key="manual-race"))
        await asyncio.wait_for(manager.started.wait(), 1)
        old_task = self.controller.lyric_task
        try:
            # Keep the old request alive so the request-id guard, rather than
            # task cancellation, must protect the manual choice.
            self.controller.lyric_task = None
            response = await self.client.post("/api/lyrics/select", json={
                "trackGeneration": self.controller.generation,
                "candidate": candidate(99),
            })
            self.assertEqual(response.status, 200, await response.text())
            self.assertEqual(self.controller.lyrics["id"], "99")
        finally:
            manager.release.set()
            await asyncio.wait_for(old_task, 1)
        self.assertEqual(self.controller.lyrics["id"], "99")
        saved = self.controller.store.track("manual-race")["lyrics"]
        self.assertEqual(saved["candidate"]["id"], "99")
        self.assertEqual(saved["selectionMode"], "manual")

    async def test_invalid_offsets_rejected(self):
        response = await self.client.post("/api/settings", json={"globalOffsetMs": "not-a-number"})
        self.assertEqual(response.status, 400)


if __name__ == "__main__":
    unittest.main()
