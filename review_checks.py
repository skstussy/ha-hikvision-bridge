"""Review-only checks. Run from the repository root with python -B review_checks.py.

Uses the project's offline integration fixtures. Failures describe gaps in the
reviewed version. This file is separate from the project's test discovery.
"""
import asyncio
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent / "tests"))
import test_integration as t  # noqa: E402

PROXY = "/ISAPI/ContentMgmt/InputProxy/channels"
STREAMS = "/ISAPI/Streaming/channels"
INPUTS = "/ISAPI/System/IO/inputs"


class ReviewChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = t.IntegrationTests()
        await self.fixture.asyncSetUp()
        self.c = self.fixture.c
        self.xml = self.fixture.responses
        self.services = t.ServiceBoundaryTests()
        await self.services.asyncSetUp()
        self.addAsyncCleanup(self.c.video.async_stop_all_monitors)
        self.addAsyncCleanup(self.c.audio.async_stop_all_native_streams)

    async def test_playback_track_100(self):
        self.xml[PROXY] = t.PROXY.replace("<id>1</id>", "<id>100</id>")
        self.xml[STREAMS] = t.STREAMS.replace("101", "10001").replace("102", "10002")
        await self.c.async_request_refresh()
        clip = ET.fromstring(t.CLIP.format(status="OK", hour="12"))
        self.c._request_xml = AsyncMock(return_value=clip)
        result = await self.c.async_playback_seek("100", "2026-04-01T12:05:00Z")
        self.assertEqual(result["track_id"], "10001")

    async def test_seek_cannot_reverse_stop(self):
        x = self.services
        x.hass.data[t.m.DOMAIN] = {"A": self.c}
        await t.release.services._register_stream_service(x.hass, t.m.DOMAIN)
        self.c.entities = {"camera.demo": self.fixture.entity}
        started, release = asyncio.Event(), asyncio.Event()

        async def delayed(*args):
            started.set()
            await release.wait()
            return {"playback_uri": "rtsp://demo.invalid/clip"}

        def invoke(action, **args):
            handler, schema = x.registered[action]
            data = schema(dict(entity_id="camera.demo", **args))
            return handler(NS(service=action, data=data, context=NS(user_id=None)))

        self.c.search_playback_uri = delayed
        task = asyncio.create_task(invoke("playback_seek", timestamp="2026-04-01T12:05:00Z"))
        try:
            await asyncio.wait_for(started.wait(), 2)
            await invoke("playback_stop")
        finally:
            release.set()
            await asyncio.wait_for(task, 2)
        self.assertFalse(self.fixture.entity._playback_active)

    async def test_video_not_disabled_by_audio(self):
        self.xml[STREAMS] = (
            "<channels><StreamingChannel><id>101</id><Video><enabled>true</enabled></Video>"
            "<Audio><enabled>false</enabled></Audio></StreamingChannel></channels>"
        )
        # Changing sibling order must not change whether video is enabled.
        await self.c.async_request_refresh()
        self.assertEqual(self.c.get_active_stream("1").get("id"), "101")
        self.xml[STREAMS] = (
            "<channels><StreamingChannel><id>101</id><Audio><enabled>false</enabled></Audio>"
            "<Video><enabled>true</enabled></Video></StreamingChannel></channels>"
        )
        await self.c.async_request_refresh()
        self.assertEqual(self.c.get_active_stream("1").get("id"), "101")

    async def check_optional(self, endpoint):
        self.xml[endpoint] = t.m.HikvisionEndpointError(method="GET", path=endpoint, status=500)
        try:
            await self.c.async_request_refresh()
        except t.m.HikvisionEndpointError as exc:
            self.fail(f"Camera refresh failed on {endpoint} ({exc.status})")
        self.assertTrue(self.c.get_active_stream("1").get("id"))

    async def test_optional_inputs(self):
        await self.check_optional(INPUTS)

    async def test_optional_status(self):
        await self.check_optional(PROXY + "/status")

    async def test_empty_input_inventory(self):
        self.xml[INPUTS] = "<ports/>"
        await self.c.async_request_refresh()
        self.assertEqual(self.c.data["alarm_inputs"], [])

    def active_motion(self):
        self.c._alarm_states["stream_connected"] = True
        t.alarm.apply_alert(self.c, ET.fromstring(
            "<event><eventType>VMD</eventType><channelID>1</channelID>"
            "<eventState>active</eventState></event>"
        ))
        sensor = t.binary.HikvisionCameraMotionBinary(self.c, "TEST", "1")
        self.assertTrue(sensor.available and sensor.is_on)
        return sensor

    async def test_offline_motion(self):
        sensor = self.active_motion()
        self.xml[PROXY] = t.PROXY.replace("true", "false")
        await self.c.async_request_refresh()
        self.assertFalse(sensor.available and sensor.is_on)

    async def test_replacement_motion(self):
        def camera(serial):
            return t.PROXY.replace("<id>1</id>", f"<id>1</id><serialNumber>{serial}</serialNumber>")

        self.xml[PROXY] = camera("OLD")
        await self.c.async_request_refresh()
        sensor = self.active_motion()
        self.xml[PROXY] = camera("NEW")
        await self.c.async_request_refresh()
        self.assertEqual(self.c.get_camera("1")["serial_number"], "NEW")
        self.assertFalse(sensor.available and sensor.is_on)

    async def test_repeated_start(self):
        x = self.services
        self.addAsyncCleanup(x.manager.async_stop_all_monitors)
        await x.call("video_start_monitor", classifier=False)
        self.assertFalse(x.manager.get_state("1")["classifier_enabled"])
        await x.call("video_start_monitor")
        self.assertFalse(x.manager.get_state("1")["classifier_enabled"])

    async def test_transient_clipping(self):
        c = self.c
        c.audio.set_enabled("1", True)
        seen = []
        c.async_update_listeners = lambda: seen.append(c.audio.get_state("1")["clipping"])
        with patch.object(t.m, "time", wraps=t.m.time) as clock:
            clock.monotonic.side_effect = [100, 100.1, 100.2, 101.1]
            for level in (0.0, 1.0, 0.0, 0.0):
                await c.async_ingest_audio_samples("1", [level] * 1600)
        self.assertIn(True, seen)
        self.assertFalse(seen[-1])

    async def test_final_pcm_block(self):
        proc = NS(stdout=NS(read=AsyncMock(side_effect=[b"\x01\x00" * 1600, b""])),
                  stderr=None, returncode=0, terminate=Mock(), wait=AsyncMock(), communicate=AsyncMock())
        self.c.async_ingest_audio_samples = AsyncMock()
        with patch.object(asyncio, "create_subprocess_exec", return_value=proc):
            await self.c.audio.async_start_native_stream("1", stream_url="test")
            await asyncio.wait_for(self.c.audio._native_tasks["1"], 2)
        self.assertEqual(self.c.async_ingest_audio_samples.await_count, 1)

    async def test_concurrent_audio_rearm(self):
        c = self.c
        c.audio.set_enabled("1", True)
        c.audio.set_classifier_enabled("1", True)

        async def infer(*args, **kwargs):
            await asyncio.sleep(0)
            return {"label": "impact", "confidence": 0.99}

        c.audio_classifier = NS(classify_clip=infer)
        await asyncio.gather(*(c.async_ingest_audio_samples("1", [0.99] * 30) for _ in range(2)))
        self.assertEqual(c.hass.bus.async_fire.call_count, 1)

    async def test_video_disable_reenable(self):
        c = self.c
        c.video.set_enabled("1", True)
        c.video.set_classifier_enabled("1", True)

        async def infer(*args, **kwargs):
            c.video.set_classifier_enabled("1", False)
            c.video.set_classifier_enabled("1", True)
            return {"label": "person", "confidence": 0.99}

        c.video_classifier = NS(classify_image=infer)
        await c.async_analyze_video_snapshot("1", b"image")
        c.hass.bus.async_fire.assert_not_called()

    async def test_removed_channel_detection(self):
        c = self.c
        c.video.set_enabled("1", True)
        c.video.set_classifier_enabled("1", True)
        c.snapshot_image = AsyncMock(return_value=b"image")
        c.video_classifier = NS(classify_image=AsyncMock(return_value={"label": "person", "confidence": 0.98}))
        self.xml[PROXY] = self.xml[STREAMS] = "<channels/>"
        await c.async_request_refresh()
        self.assertFalse(c.get_camera("1"))
        await c.async_run_video_detection_cycle("1")
        self.assertEqual((c.snapshot_image.await_count, c.hass.bus.async_fire.call_count), (0, 0))


if __name__ == "__main__":
    unittest.main(verbosity=2)
