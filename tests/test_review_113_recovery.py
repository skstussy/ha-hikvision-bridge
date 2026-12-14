"""Offline recovery checks for post-polish fixes."""
import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, Mock

import test_integration as t


class Review113Recovery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fixture = t.IntegrationTests()
        await fixture.asyncSetUp()
        self.c, self.camera, self.responses = fixture.c, fixture.entity, fixture.responses
        self.addAsyncCleanup(self.c.audio.async_stop_all_native_streams)
        self.addAsyncCleanup(self.c.video.async_stop_all_monitors)

    async def test_video_and_classifier_resume_without_stale_labels(self):
        video = self.c.video
        sensors = [
            getattr(t.binary, f"HikvisionCameraVideo{kind}DetectedBinary")(self.c, "TEST", "1")
            for kind in ("Object", "Person", "Animal", "Vehicle")
        ]
        video.set_enabled("1", True)
        video.set_classifier_enabled("1", True)
        for toggle in (video.set_enabled, video.set_classifier_enabled):
            video.update_detection_result(
                "1", label="person", confidence=0.98, accepted=True,
                detections=[{"label": name} for name in ("person", "dog", "car")],
            )
            self.assertTrue(all(sensor.is_on for sensor in sensors))
            event = video.get_state("1")["last_event"]
            self.assertTrue(event)
            toggle("1", False)
            toggle("1", True)
            self.assertFalse(any(sensor.is_on for sensor in sensors))
            self.assertEqual(event, video.get_state("1")["last_event"])

    async def test_cleanup_after_stale_connection_still_stops_original(self):
        c = self.c
        c._send_put_xml = AsyncMock()
        task = asyncio.create_task(c.focus("1", duration=5000))
        await asyncio.sleep(0)
        c.last_update_success = False
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(c._send_put_xml.await_count, 2)
        self.assertIn("<focus>0</focus>", c._send_put_xml.call_args.args[1])

    async def test_cleanup_rechecks_target_after_digest_await(self):
        c = self.c
        c.verify_ssl = True
        c.session = NS(request=Mock())
        target = c.get_camera("1")

        async def authorize(*args, **kwargs):
            target["identity_revision"] = "new"
            return "Digest test"

        c.digest = NS(async_get_authorization=authorize)
        await c._send_put_xml("/demo", "stop", cleanup_target=("1", target["identity_revision"]))
        c.session.request.assert_not_called()

    async def test_cleanup_does_not_retry_after_replacement(self):
        c = self.c
        c.verify_ssl = True
        target = c.get_camera("1")

        async def replaced():
            target["identity_revision"] = "new"
            return ""

        response = MagicMock()
        response.__aenter__.return_value = NS(status=401, headers={}, text=replaced)
        c.session = NS(request=Mock(return_value=response))
        c.digest = NS(async_get_authorization=AsyncMock(return_value="Digest test"))
        c._refresh_digest_from_header = Mock()
        await c._send_put_xml("/demo", "stop", cleanup_target=("1", target["identity_revision"]))
        c.session.request.assert_called_once()

    async def test_stream_loss_invalidates_seek_and_recovers_live(self):
        camera = self.camera
        live = await camera.stream_source()
        self.assertTrue(live)
        await camera.start_playback("rtsp://demo.invalid/clip")
        generation = camera.begin_seek()
        path = "/ISAPI/Streaming/channels"
        self.responses[path] = "<StreamingChannelList/>"
        await self.c.async_request_refresh()
        camera._update_stream_source()
        self.assertFalse(camera.seek_is_current(generation))
        self.assertIsNone(await camera.stream_source())
        self.assertFalse(camera.extra_state_attributes["playback_active"])
        with self.assertRaises(t.m.UpdateFailed):
            await self.c.async_playback_seek("1", "2026-12-10T09:00:00Z")
        self.responses[path] = t.STREAMS
        await self.c.async_request_refresh()
        camera._update_stream_source()
        self.assertTrue(camera.available)
        self.assertEqual(live, await camera.stream_source())

    async def test_storage_merge_handles_contradiction_and_zero(self):
        base = {"hdds": [{"id": "1", "capacity_mb": 1000}]}
        for free, expected in ((1001, None), (1000, 0), (0, 1000)):
            detail = {"hdds": [{"id": "1", "free_space_mb": free, "used_space_mb": 0}]}
            summary = t.h.merge_storage_sources(base, detail)
            self.assertEqual(summary["used_capacity_mb"], expected)
            self.assertEqual(summary["free_capacity_mb"], free if free <= 1000 else None)
