import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from aiohttp import WSServerHandshakeError
from aiohttp.test_utils import TestClient, TestServer

from ktv_sync.auth import CloudAuth
from ktv_sync.server import Controller, Store, make_app, now_ms


class NoNetworkLyrics:
    async def search(self, *args):
        return []


class CloudTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        viewer = None if getattr(self, "public_view", False) else "viewer-" + "v" * 30
        self.auth = CloudAuth(viewer, "publisher-" + "p" * 30, "https://ktv.test", "/ktv")
        self.controller = Controller(None, NoNetworkLyrics(), Store(Path(self.temp.name)))
        app = make_app(self.controller, start_poller=False, base_path="/ktv", cloud_auth=self.auth)
        self.client = TestClient(TestServer(app), headers={"Host": "ktv.test"})
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def login(self):
        response = await self.client.post("/ktv/api/login", json={"token": self.auth.viewer_token})
        self.assertEqual(response.status, 200)
        cookie = response.cookies[self.auth.cookie_name]
        self.assertEqual(cookie["path"], "/ktv/")
        self.assertTrue(cookie["secure"])
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Strict")
        return {"Cookie": self.auth.cookie_name + "=" + cookie.value}

    def publisher(self):
        return {"Authorization": "Bearer " + self.auth.publisher_token}

    def payload(self, sequence=1, bridge="bridge-001"):
        return {"schemaVersion": 1, "bridgeId": bridge, "sequence": sequence,
                "serverSessionId": self.controller.session_id, "capturedServerTimeMs": now_ms() - 100,
                "sampleAgeMs": 100, "clockAgeMs": 1000, "clockRttMs": 150,
                "sample": {"trackKey": "track-one", "title": "原创测试", "artist": "测试", "album": None,
                           "durationMs": 100000, "state": "PLAYING", "active": True, "speed": 1,
                           "estimatedPositionMs": 20000, "rawPositionMs": 10000,
                           "rawUpdatedMs": 2308996633, "sampleRttMs": 100, "syncStatus": "estimated",
                           "serial": "192.168.1.20:5555", "deviceIdentity": "private-device"}}

    async def test_public_bootstrap_and_base_path(self):
        response = await self.client.get("/ktv", allow_redirects=False)
        self.assertEqual(response.status, 308)
        self.assertEqual(response.headers["Location"], "/ktv/")
        response = await self.client.get("/ktv/api/info")
        self.assertEqual(await response.json(), {"mode": "cloud", "authRequired": True, "authenticated": False, "basePath": "/ktv"})
        for path in ("/ktv/", "/ktv/app.js", "/ktv/style.css", "/ktv/api/health"):
            self.assertEqual((await self.client.get(path)).status, 200)

    async def test_unauthenticated_state_mutations_and_ws_are_blocked(self):
        self.assertEqual((await self.client.get("/ktv/api/state")).status, 401)
        for path in ("settings", "lyrics/import", "lyrics/select", "reconnect", "ingest"):
            self.assertEqual((await self.client.post("/ktv/api/" + path, json={})).status, 401)
        with self.assertRaises(WSServerHandshakeError) as caught:
            await self.client.ws_connect("/ktv/ws")
        self.assertEqual(caught.exception.status, 401)

    async def test_login_only_viewer_key_and_publisher_role_limited(self):
        response = await self.client.post("/ktv/api/login", json={"token": self.auth.publisher_token})
        self.assertEqual(response.status, 401)
        response = await self.client.post("/ktv/api/login", json={"token": "错误访问码"})
        self.assertEqual(response.status, 401)
        self.assertEqual((await self.client.get("/ktv/api/clock", headers=self.publisher())).status, 200)
        self.assertEqual((await self.client.get("/ktv/api/state", headers=self.publisher())).status, 401)
        viewer = await self.login()
        self.assertEqual((await self.client.get("/ktv/api/state", headers=viewer)).status, 200)
        self.assertEqual((await self.client.post("/ktv/api/ingest", json=self.payload(), headers=viewer)).status, 401)

    async def test_host_and_origin_are_checked_before_auth(self):
        response = await self.client.get("/ktv/api/info", headers={"Host": "attacker.invalid"})
        self.assertEqual(response.status, 403)
        response = await self.client.post("/ktv/api/login", json={"token": self.auth.viewer_token}, headers={"Origin": "https://evil.test"})
        self.assertEqual(response.status, 403)

    async def test_ingest_maps_clock_and_strips_private_device_data(self):
        payload = self.payload()
        response = await self.client.post("/ktv/api/ingest", json=payload, headers=self.publisher())
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(self.controller.sample["serverTimeMs"], payload["capturedServerTimeMs"])
        self.assertGreaterEqual(self.controller.snapshot()["playback"]["positionMs"], 20100)
        self.assertNotIn("deviceIdentity", self.controller.sample)
        self.assertNotIn("192.168.", json.dumps(self.controller.snapshot()))
        response = await self.client.post("/ktv/api/ingest", json=self.payload(bridge="bridge-002"), headers=self.publisher())
        self.assertEqual(response.status, 409)
        self.assertEqual((await response.json())["code"], "bridge_conflict")

    async def test_expired_clock_rejected_and_stale_source_frozen(self):
        payload = self.payload()
        payload["serverSessionId"] = "previous-process"
        response = await self.client.post("/ktv/api/ingest", json=payload, headers=self.publisher())
        self.assertEqual((await response.json())["code"], "clock_stale")
        self.assertEqual((await self.client.post("/ktv/api/ingest", json=self.payload(), headers=self.publisher())).status, 200)
        self.assertEqual(self.controller.position(self.controller.sample["serverTimeMs"] + 9000), 23000)

    async def test_logout_revokes_cookie_and_open_socket(self):
        viewer = await self.login()
        socket = await self.client.ws_connect("/ktv/ws", headers=viewer)
        self.assertEqual((await socket.receive_json())["type"], "state")
        logout = asyncio.create_task(self.client.post("/ktv/api/logout", json={}, headers=viewer))
        await socket.receive(timeout=2)
        response = await logout
        self.assertEqual(response.status, 200)
        self.assertEqual((await self.client.get("/ktv/api/state", headers=viewer)).status, 401)
        await socket.close()

    async def test_login_rate_limit_and_chunked_body_limit(self):
        for _ in range(10):
            self.assertEqual((await self.client.post("/ktv/api/login", json={"token": "bad"})).status, 401)
        self.assertEqual((await self.client.post("/ktv/api/login", json={"token": "bad"})).status, 429)
        async def chunks():
            for _ in range(6):
                yield b"x" * 1024
        response = await self.client.post("/ktv/api/login", data=chunks())
        self.assertEqual(response.status, 413)

    async def test_split_chunk_ingest_reads_complete_json(self):
        raw = json.dumps(self.payload()).encode()
        async def chunks():
            for start in range(0, len(raw), 17):
                yield raw[start:start + 17]
                await asyncio.sleep(0)
        response = await self.client.post("/ktv/api/ingest", data=chunks(), headers=self.publisher())
        self.assertEqual(response.status, 200, await response.text())


class PublicCloudTests(unittest.IsolatedAsyncioTestCase):
    public_view = True
    asyncSetUp = CloudTests.asyncSetUp
    asyncTearDown = CloudTests.asyncTearDown
    publisher = CloudTests.publisher
    payload = CloudTests.payload

    async def test_anonymous_page_state_controls_and_live_socket(self):
        response = await self.client.get("/ktv/api/info")
        self.assertEqual(await response.json(), {"mode": "cloud", "authRequired": False, "authenticated": True, "basePath": "/ktv"})
        for path in ("/ktv/", "/ktv/api/state", "/ktv/api/clock"):
            self.assertEqual((await self.client.get(path)).status, 200)
        self.assertEqual((await self.client.post("/ktv/api/settings", json={"globalOffsetMs": 100})).status, 200)
        socket = await self.client.ws_connect("/ktv/ws")
        first = await socket.receive_json(timeout=2)
        self.assertEqual(first["type"], "state")
        # Cross two watchdog ticks: public sockets must not be revoked for lacking a cookie.
        for _ in range(2):
            message = await socket.receive_json(timeout=2)
            self.assertEqual(message["type"], "state")
        self.assertFalse(socket.closed)
        self.assertFalse(self.auth.socket_sessions)
        response = await self.client.post("/ktv/api/login", json={})
        self.assertEqual(response.status, 200)
        self.assertFalse(response.cookies)
        self.assertEqual((await self.client.post("/ktv/api/logout", json={})).status, 200)
        self.assertEqual((await socket.receive_json(timeout=2))["type"], "state")
        await socket.close()

    async def test_public_view_does_not_allow_anonymous_or_wrong_key_upload(self):
        for headers in ({}, {"Authorization": "Bearer wrong"}):
            response = await self.client.post("/ktv/api/ingest", json=self.payload(), headers=headers)
            self.assertEqual(response.status, 401)
        self.assertIsNone(self.controller.sample)
        response = await self.client.post("/ktv/api/ingest", json=self.payload(), headers=self.publisher())
        self.assertEqual(response.status, 200)
        response = await self.client.get("/ktv/api/state")
        state = await response.json()
        self.assertEqual(state["track"]["title"], "原创测试")
        self.assertNotIn("private-device", json.dumps(state))
        self.assertNotIn("192.168.", json.dumps(state))

    async def test_public_view_keeps_host_and_cross_site_boundaries(self):
        self.assertEqual((await self.client.get("/ktv/api/state", headers={"Host": "evil.test"})).status, 403)
        self.assertEqual((await self.client.post("/ktv/api/settings", json={}, headers={"Origin": "https://evil.test"})).status, 403)
        with self.assertRaises(ValueError):
            CloudAuth(None, "short", "https://ktv.test")


if __name__ == "__main__":
    unittest.main()
