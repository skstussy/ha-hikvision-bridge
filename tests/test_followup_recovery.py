"""Exercise recovery after the follow-up review's failure cases, entirely offline."""

import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import test_integration as t

PROXY = "/ISAPI/ContentMgmt/InputProxy/channels"
STREAMS = "/ISAPI/Streaming/channels"
DEVICE = "/ISAPI/System/deviceInfo"
STORAGE = "/ISAPI/ContentMgmt/Storage"


def camera(ip, serial):
    return t.PROXY.replace(
        "<id>1</id>", f"<id>1</id><ipAddress>{ip}</ipAddress><serialNumber>{serial}</serialNumber>"
    )


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fixture = t.IntegrationTests()
        await fixture.asyncSetUp()
        self.c, self.xml, self.entity = fixture.c, fixture.responses, fixture.entity
        self.addAsyncCleanup(self.c.audio.async_stop_all_native_streams)
        self.addAsyncCleanup(self.c.video.async_stop_all_monitors)

    async def test_missing_proxy_preserves_known_identity_without_claiming_observation(self):
        c = self.c
        self.xml[PROXY] = camera("192.0.2.1", "A")
        await c.async_request_refresh()
        c.video.set_options("1", object_threshold=0.9)
        await c.async_start_video_monitor("1", classifier_enabled=False)
        task = c.video._monitor_tasks["1"]
        self.xml[PROXY] = TimeoutError()
        await c.async_request_refresh()
        self.assertIsNone(c.get_camera("1")["serial_number"])
        self.xml[PROXY] = camera("192.0.2.1", "A")
        await c.async_request_refresh()
        self.assertFalse(task.done())
        self.assertEqual(c.video.get_config("1")["object_threshold"], 0.9)

    async def test_changed_address_requires_confirmation(self):
        c = self.c
        self.xml[PROXY] = camera("192.0.2.1", "A")
        await c.async_request_refresh()
        c.video.set_options("1", object_threshold=0.91)
        await c.async_start_video_monitor("1", classifier_enabled=False)
        task = c.video._monitor_tasks["1"]
        self.xml[PROXY] = camera("192.0.2.2", "")
        for _ in range(2):
            await c.async_request_refresh()
            self.assertTrue(c.get_camera("1")["identity_uncertain"])
            self.assertFalse(c.get_camera("1")["serial_number"])
            self.assertFalse(self.entity.available)
            self.assertIsNone(await self.entity.stream_source())
            with self.assertRaises(t.m.UpdateFailed):
                await c.async_start_video_monitor("1")
        self.assertTrue(task.done())
        self.xml[PROXY] = camera("192.0.2.2", "A")
        await c.async_request_refresh()
        self.assertTrue(self.entity.available)
        self.assertEqual(c.video.get_config("1")["object_threshold"], 0.91)

    async def test_mismatch_stops_capture_and_only_verified_refresh_restores_access(self):
        c = self.c
        c.entry.data["recorder_serial"] = "TEST"
        c.entities = {"camera.sample": self.entity}
        await self.entity.start_playback("rtsp://demo.invalid/clip")
        await c.async_start_video_monitor("1", classifier_enabled=False)
        task = c.video._monitor_tasks["1"]
        c.audio.async_stop_all_native_streams = AsyncMock()
        self.xml[DEVICE] = t.DEVICE.replace("TEST", "WRONG")
        with self.assertRaises(t.m.UpdateFailed):
            await c.async_request_refresh()
        c.audio.async_stop_all_native_streams.assert_awaited_once()
        self.assertTrue(task.done())
        self.assertFalse(self.entity._playback_active)
        self.assertIsNone(await self.entity.stream_source())
        with self.assertRaises(t.m.UpdateFailed):
            await c.async_playback_seek("1", "2026-04-01T12:01:00Z")
        self.xml[DEVICE] = t.DEVICE
        self.xml[STREAMS] = TimeoutError()
        with self.assertRaises(TimeoutError):
            await c.async_request_refresh()
        self.assertIsNone(await self.entity.stream_source())
        self.xml[STREAMS] = t.STREAMS
        await c.async_request_refresh()
        self.assertIsNotNone(await self.entity.stream_source())

    async def test_snapshot_from_before_identity_failure_is_discarded_after_recovery(self):
        c = self.c
        c.entry.data["recorder_serial"] = "TEST"
        c.verify_ssl = True
        c.session = MagicMock()
        c.digest = NS(async_get_authorization=AsyncMock(return_value="test"))

        async def delayed_read():
            self.xml[DEVICE] = t.DEVICE.replace("TEST", "WRONG")
            with self.assertRaises(t.m.UpdateFailed):
                await c.async_request_refresh()
            self.xml[DEVICE] = t.DEVICE
            await c.async_request_refresh()
            return b"old frame"

        response = c.session.get.return_value.__aenter__.return_value
        response.status = 200
        response.read = AsyncMock(side_effect=delayed_read)
        self.assertIsNone(await c.snapshot_image("1"))
        response.read = AsyncMock(return_value=b"new frame")
        self.assertEqual(await c.snapshot_image("1"), b"new frame")

    async def test_status_endpoint_must_confirm_recovery(self):
        c = self.c
        path = PROXY + "/status"
        self.xml[path] = (
            "<s><InputProxyChannelStatus><id>1</id><online>false</online></InputProxyChannelStatus></s>"
        )
        await c.async_request_refresh()
        c._send_put_xml = AsyncMock()
        self.xml[path] = TimeoutError()
        await c.async_request_refresh()
        with self.assertRaises(t.m.UpdateFailed):
            await c.focus("1", duration=1)
        c._send_put_xml.assert_not_awaited()
        self.xml[path] = (
            "<s><InputProxyChannelStatus><id>1</id><online>true</online></InputProxyChannelStatus></s>"
        )
        await c.async_request_refresh()
        await c.focus("1", duration=1)
        self.assertEqual(c._send_put_xml.await_count, 2)

    async def test_preset_cannot_follow_channel_reuse(self):
        c = self.c
        c._request_text = AsyncMock()
        lock = c._control_locks["1"] = asyncio.Lock()
        async with lock:
            action = asyncio.create_task(c.goto_preset("1", 1))
            await asyncio.sleep(0)
            self.assertFalse(action.done())
            self.xml[PROXY] = self.xml[STREAMS] = "<channels/>"
            await c.async_request_refresh()
            self.xml[PROXY], self.xml[STREAMS] = t.PROXY, t.STREAMS
            await c.async_request_refresh()
        with self.assertRaises(t.m.UpdateFailed):
            await action
        c._request_text.assert_not_awaited()

    async def test_audio_fallback_leaves_video_unchanged(self):
        c = self.c
        disabled = "<Audio><enabled>false</enabled></Audio>"
        self.xml[STREAMS] = t.STREAMS.replace("<id>102</id>", "<id>102</id>" + disabled)
        await c.async_request_refresh()
        c.audio.async_start_native_stream = AsyncMock()
        await c.async_start_native_audio_stream("1")
        self.assertEqual(c.audio.async_start_native_stream.await_args.kwargs["profile"], "main")
        self.assertTrue(c.audio.async_start_native_stream.await_args.kwargs["stream_url"].endswith("/101"))
        self.assertEqual(c.get_active_stream("1")["id"], "102")
        self.xml[STREAMS] = self.xml[STREAMS].replace("<id>101</id>", "<id>101</id>" + disabled)
        await c.async_request_refresh()
        with self.assertRaises(t.m.UpdateFailed):
            await c.async_start_native_audio_stream("1")
        c.audio.async_start_native_stream.assert_awaited_once()

    async def test_live_disk_health_recovers_and_warns(self):
        c = self.c
        sensor = t.sensor.HikvisionNVRStorageInfoSensor(c, c.entry, "TEST")
        for response, expected in [
            (TimeoutError(), "unknown"),
            (t.STORAGE, "ok"),
            (t.STORAGE.replace(">ok<", ">failed<"), "warning"),
        ]:
            self.xml[STORAGE] = response
            await c.async_request_refresh()
            self.assertEqual(sensor.extra_state_attributes["storage_health"], expected)

    async def test_changed_labels_reject_old_result_and_preserve_full_text(self):
        c = self.c
        c.video.set_enabled("1", True)
        c.video.set_classifier_enabled("1", True)

        async def change(*args, **kwargs):
            c.video.set_options("1", target_labels=["car"])
            return {"label": "person", "confidence": 0.99}

        c.video_classifier = NS(classify_image=change)
        await c.async_analyze_video_snapshot("1", b"mock")
        c.hass.bus.async_fire.assert_not_called()
        label = "custom" * 60
        c.video.update_detection_result("1", label=label, confidence=0.9, accepted=True)
        for cls, field in (
            (t.sensor.HikvisionCameraVideoClassifierLabelSensor, "top_label"),
            (t.sensor.HikvisionCameraVideoLastEventSensor, "last_event"),
        ):
            sensor = cls(c, "TEST", "1")
            self.assertLessEqual(len(sensor.native_value), 255)
            self.assertIn(label, sensor.extra_state_attributes[field])
