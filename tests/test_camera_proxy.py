"""Recording-scoped HA camera URLs, real HTTP requests, and recovery."""

import asyncio
import base64
import json
import shutil
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import BasicAuth, web
from aiohttp.test_utils import TestClient, TestServer
from yarl import URL

from tests.helpers import PROFILE, api, camera_proxy, coordinator, make_coordinator

CAMERA = "camera.printer"
CAMERA_PROFILE = {
    **{k: v for k, v in PROFILE.items() if k != "stream_url"},
    "stream_type": "ha_camera",
    "camera_entity": CAMERA,
}
# A tiny, valid PNG fixture for the FFmpeg interoperability test.
IMAGE = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRz8AAAAASUVORK5CYII="
)


class CameraProxyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.c = make_coordinator(
            {"p": dict(CAMERA_PROFILE), "other": dict(CAMERA_PROFILE)}
        )
        self.hass = self.c.hass
        self.hass.set_state("idle", CAMERA)
        self.view = camera_proxy.ChronoSnapSnapshotView(self.hass)
        app = web.Application()

        async def handler(request):
            return await self.view.get(request, **request.match_info)

        app.router.add_get(camera_proxy.SNAPSHOT_PATH, handler)
        self.http = TestClient(TestServer(app))
        await self.http.start_server()
        self.c.profiles["p"]["ha_base_url"] = str(self.http.make_url("/"))
        self.c.profiles["other"]["ha_base_url"] = str(self.http.make_url("/"))
        self.fake_image = AsyncMock(
            return_value=SimpleNamespace(content=IMAGE, content_type="image/png")
        )
        self.patcher = patch.object(camera_proxy, "async_get_image", self.fake_image)
        self.patcher.start()

    async def asyncTearDown(self):
        self.patcher.stop()
        await self.http.close()
        await self.c.async_shutdown()

    async def start(self, profile_id="p"):
        await self.c._handle_start(profile_id)
        params = self.c.client.create_job.call_args.kwargs
        self.assertEqual(params["stream_type"], "http")
        return URL(params["url"])

    async def fetch(self, url, auth=None):
        return await self.http.get(url.raw_path, auth=auth)

    @staticmethod
    def auth(url):
        return BasicAuth(url.user, url.password)

    async def test_http_source_and_no_general_ha_token(self):
        url = await self.start()
        self.assertEqual(url.path, "/api/chronosnap/snapshot/entry/p")
        self.assertEqual(url.user, "chronosnap")
        self.assertGreaterEqual(len(url.password), 40)
        self.assertNotIn("test-key", str(url))
        self.assertNotIn(url.password, json.dumps(self.hass.storage))
        self.assertNotIn(url.password, json.dumps(self.c.profiles))
        response = await self.fetch(url, self.auth(url))
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.content_type, "image/png")
        self.assertEqual(await response.read(), IMAGE)
        self.fake_image.assert_awaited_once_with(self.hass, CAMERA)

    async def test_missing_or_wrong_credentials_never_read_camera(self):
        url = await self.start()
        response = await self.fetch(url)
        self.assertEqual(response.status, 401)
        self.assertIn("Basic", response.headers["WWW-Authenticate"])
        for auth in (
            BasicAuth(url.user, "wrong"),
            BasicAuth("other", url.password),
        ):
            self.assertEqual((await self.fetch(url, auth)).status, 403)
        response = await self.http.get(
            url.path, headers={"Authorization": "Bearer test-key"}
        )
        self.assertEqual(response.status, 403)
        self.fake_image.assert_not_awaited()

    async def test_credential_is_profile_and_recording_scoped(self):
        first = await self.start()
        second = await self.start("other")
        self.assertNotEqual(first.password, second.password)
        self.assertEqual((await self.fetch(second, self.auth(first))).status, 403)
        self.assertEqual((await self.fetch(first, self.auth(second))).status, 403)
        self.assertEqual(
            (
                await self.http.get(
                    "/api/chronosnap/snapshot/missing/p", auth=self.auth(first)
                )
            ).status,
            403,
        )
        self.fake_image.assert_not_awaited()
        await self.c._handle_stop("p")
        self.assertEqual((await self.fetch(first, self.auth(first))).status, 403)
        self.assertEqual((await self.fetch(second, self.auth(second))).status, 200)

    async def test_capture_can_begin_before_create_job_returns(self):
        async def create(**kwargs):
            url = URL(kwargs["url"])
            self.assertEqual((await self.fetch(url, self.auth(url))).status, 200)
            return {"id": 1}

        self.c.client.create_job.side_effect = create
        url = await self.start()
        self.assertEqual((await self.fetch(url, self.auth(url))).status, 200)

    async def test_failed_create_revokes_pending_credential(self):
        async def create(**kwargs):
            url = URL(kwargs["url"])
            self.assertEqual((await self.fetch(url, self.auth(url))).status, 200)
            raise api.ChronoSnapConnectionError("Timeout connecting to ChronoSnap")

        self.c.client.create_job.side_effect = create
        url = await self.start()
        self.assertEqual((await self.fetch(url, self.auth(url))).status, 403)
        self.assertNotIn("p", self.c.recordings)

    async def test_restart_and_profile_edit_keep_original_grant(self):
        url = await self.start()
        await self.c.async_shutdown()
        self.assertEqual((await self.fetch(url, self.auth(url))).status, 403)
        self.c.entry.options["profiles"]["p"]["camera_entity"] = "camera.changed"
        recovered = coordinator.ProfileCoordinator(
            self.hass, self.c.client, self.c.entry
        )
        await recovered.async_load()
        recovered._running = recovered._ready = True
        self.hass.data["chronosnap"]["entry"]["coordinator"] = recovered
        self.c = recovered
        self.assertEqual((await self.fetch(url, self.auth(url))).status, 200)
        self.fake_image.assert_awaited_once_with(self.hass, CAMERA)
        self.c.client.get_job.return_value = {"id": 1, "status": "completed"}
        await self.c._reconcile("p")
        self.assertEqual((await self.fetch(url, self.auth(url))).status, 403)
        self.assertIsNone(self.c.recordings["p"].snapshot_secret_hash)

    async def test_unavailable_camera_returns_retryable_error(self):
        url = await self.start()
        self.fake_image.side_effect = camera_proxy.HomeAssistantError("off")
        response = await self.fetch(url, self.auth(url))
        self.assertEqual(response.status, 503)
        self.assertEqual(await response.read(), b"")

    async def test_unloaded_entry_denies_access(self):
        url = await self.start()
        self.hass.data["chronosnap"].pop("entry")
        self.assertEqual((await self.fetch(url, self.auth(url))).status, 403)
        self.fake_image.assert_not_awaited()

    async def test_default_internal_url_and_missing_url(self):
        self.c.profiles["p"].pop("ha_base_url")
        with patch.object(
            camera_proxy, "get_url", return_value="https://ha.example"
        ) as get_url:
            url = await self.start()
        self.assertEqual(url.host, "ha.example")
        self.assertEqual(url.scheme, "https")
        get_url.assert_called_once_with(
            self.hass, allow_external=False, allow_cloud=False
        )
        self.c.profiles["other"].pop("ha_base_url")
        with patch.object(
            camera_proxy, "get_url", side_effect=camera_proxy.NoURLAvailableError
        ):
            await self.c._handle_start("other")
        self.assertIn("No internal Home Assistant URL", self.c.last_errors["other"])
        self.c.client.create_job.assert_awaited_once()

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg not installed")
    async def test_ffmpeg_can_fetch_authenticated_frame(self):
        url = await self.start()
        # The same HTTP input and single-frame capture that ChronoSnap uses.
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-loglevel",
            "error",
            "-i",
            str(url),
            "-frames:v",
            "1",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "pipe:1",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            output, error = await asyncio.wait_for(proc.communicate(), timeout=20)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        self.assertEqual(
            proc.returncode, 0, error.decode().replace(url.password, "***")
        )
        self.assertTrue(output.startswith(b"\xff\xd8"))
        self.fake_image.assert_awaited()
