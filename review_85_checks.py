"""Offline review probes. Run from the backend root. Failures indicate reproduced issues."""
import asyncio
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

sys.path[:0] = [str(Path.cwd()), str(Path.cwd() / "tests")]
import test_integration as t  # noqa: E402

PROXY = "/ISAPI/ContentMgmt/InputProxy/channels"
STREAMS = "/ISAPI/Streaming/channels"
STORAGE = "/ISAPI/ContentMgmt/Storage"


class Review(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fixture = t.IntegrationTests()
        await fixture.asyncSetUp()
        self.c, self.xml, self.entity = fixture.c, fixture.responses, fixture.entity
        self.addAsyncCleanup(self.c.audio.async_stop_all_native_streams)
        self.addAsyncCleanup(self.c.video.async_stop_all_monitors)
        self.entity.entity_id = "camera.demo"
        self.c.entities = {"camera.demo": self.entity}
        svc = self.svc = t.ServiceBoundaryTests()
        await svc.asyncSetUp()
        svc.hass.data[t.m.DOMAIN] = {"A": self.c}
        svc.hass.config_entries = NS(async_unload_platforms=AsyncMock(return_value=True))
        svc.hass.services.async_remove = lambda domain, name: svc.registered.pop(name)

    async def test_profile_disallowed_before_storage_poll(self):
        c = self.c
        tag = "<id>102</id>"
        self.xml[STREAMS] = t.STREAMS.replace(tag, tag + "<Audio><enabled>false</enabled></Audio>")
        get = c._request_xml.side_effect
        entered, release = asyncio.Event(), asyncio.Event()

        async def fetch(method, path, **kw):
            if path == STORAGE:
                entered.set()
                await release.wait()
            return await get(method, path, **kw)

        c._request_xml.side_effect = fetch
        seen = []

        async def observe(*args, **kw):
            seen.append(entered.is_set() and not release.is_set())
            raise FileNotFoundError()

        with patch.object(asyncio, "create_subprocess_exec", side_effect=observe) as launch:
            # Request the start only after parsing has finished. Hold publication
            # at an unrelated storage request, as on a slow recorder.
            poll = asyncio.create_task(c.async_request_refresh())
            try:
                await asyncio.wait_for(entered.wait(), 1)
                try:
                    await asyncio.wait_for(c.async_start_native_audio_stream("1", profile="sub"), 1)
                except t.m.UpdateFailed:
                    pass
                await asyncio.sleep(0)
            finally:
                release.set()
                await poll
            self.assertFalse(c.get_stream_profiles("1")["sub"]["audio_enabled"])
            self.assertEqual(launch.await_count, 0, f"Launcher invoked during storage wait: {seen}")

    async def test_running_capture_stops_when_named_profile_is_disabled(self):
        c = self.c
        waiting = asyncio.Event()
        chunks = asyncio.Queue()

        async def read(size):
            waiting.set()
            return await chunks.get()

        proc = NS(stdout=NS(read=read), stderr=None, returncode=None,
                  terminate=Mock(), communicate=AsyncMock(), wait=AsyncMock())
        with patch.object(asyncio, "create_subprocess_exec", return_value=proc):
            await c.async_start_native_audio_stream("1", profile="sub", enable_classifier=False)
            task = c.audio._native_tasks["1"]
            await asyncio.wait_for(waiting.wait(), 1)
            self.xml[STREAMS] = t.STREAMS.replace("<id>102</id>", "<id>102</id><Audio><enabled>false</enabled></Audio>")
            await c.async_request_refresh()
            self.assertIs(c.get_stream_profiles("1")["sub"]["audio_enabled"], False)
            if task.done():
                return
            chunks.put_nowait(b"\x01\x00")
            chunks.put_nowait(b"")
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 1)
            self.assertFalse(c.audio.get_state("1")["sample_count"], "Accepted samples after profile disable")

    async def test_editor_timing_examples_rejected_by_schema(self):
        # A passing check here verifies the backend side of the card contract.
        for name, data in (("ptz", {"duration": 5500}),
                           ("ptz_return_to_center", {"state": {"pan": 1}, "step_delay": 25})):
            with self.assertRaises(t.vol.Invalid):
                self.svc.registered[name][1]({"channel": "1", "entry_id": "A", **data})

    async def test_active_stream_preserved_on_intact_decline_with_alarm(self):
        c, entity = self.c, self.entity
        source = await entity.stream_source()
        stream = entity.stream = NS(source=source, stop=AsyncMock())
        tasks = []
        entity.hass = NS(async_create_task=lambda coro: tasks.append(asyncio.create_task(coro)))
        # Simulate the camera's normal coordinator listener.
        c.async_update_listeners.side_effect = entity._update_stream_source

        async def decline(*args):
            t.alarm.apply_alert(c, ET.fromstring(
                "<event><channelID>1</channelID><eventType>VMD</eventType><eventState>inactive</eventState></event>"
            ))
            await asyncio.sleep(0)
            return False

        self.svc.hass.config_entries.async_unload_platforms.side_effect = decline
        self.assertFalse(await t.release.services.async_unload_entry(self.svc.hass, c.entry))
        await asyncio.gather(*tasks)
        await c.async_request_refresh()
        entity._update_stream_source()
        self.assertTrue(entity.available)
        self.assertEqual(stream.stop.await_count, 0, "Intact rollback stopped the attached live stream")
        self.assertIs(entity.stream, stream)

    async def test_audio_classifier_status_after_rollback(self):
        c = self.c
        c.audio.set_enabled("1", True)
        c.audio.set_classifier_enabled("1", True)
        result, pending = asyncio.Event(), asyncio.Event()

        async def classify(*args, **kwargs):
            pending.set()
            await result.wait()
            return {"label": "ambient", "confidence": 0.9}

        c.audio_classifier = NS(classify_clip=classify)
        task = asyncio.create_task(c.async_ingest_audio_samples("1", [32767] * 10))
        await asyncio.wait_for(pending.wait(), 1)

        async def decline(*args):
            result.set()
            await task
            return False

        self.svc.hass.config_entries.async_unload_platforms.side_effect = decline
        self.assertFalse(await t.release.services.async_unload_entry(self.svc.hass, c.entry))
        state = c.audio.get_state("1")
        self.assertFalse(state["inference_pending"])
        self.assertNotEqual(state["classifier_runtime_status"], "running")

    async def test_video_classifier_status_after_rollback(self):
        c = self.c
        c.video.set_enabled("1", True)
        c.video.set_classifier_enabled("1", True)
        c.snapshot_image = AsyncMock(return_value=b"frame")
        result, pending = asyncio.Event(), asyncio.Event()

        async def classify(*args, **kwargs):
            pending.set()
            await result.wait()
            return None

        c.video_classifier = NS(classify_image=classify)
        task = asyncio.create_task(c.async_run_video_detection_cycle("1", motion_active=True))
        await asyncio.wait_for(pending.wait(), 1)

        async def decline(*args):
            result.set()
            await task
            return False

        self.svc.hass.config_entries.async_unload_platforms.side_effect = decline
        self.assertFalse(await t.release.services.async_unload_entry(self.svc.hass, c.entry))
        self.assertNotEqual(c.video.get_state("1")["runtime_status"], "running")

    async def test_disabled_profile_rejected_after_completed_poll(self):
        self.xml[STREAMS] = t.STREAMS.replace("<id>102</id>", "<id>102</id><Audio><enabled>false</enabled></Audio>")
        await self.c.async_request_refresh()
        with self.assertRaises(t.m.UpdateFailed):
            await self.c.async_start_native_audio_stream("1", profile="sub")

    async def test_storage_unknown_without_live_capacity(self):
        self.xml[STORAGE] = "<Storage/>"
        self.xml[STORAGE + "/hdd/capabilities"] = "<Storage/>"
        await self.c.async_request_refresh()
        info = t.sensor.HikvisionNVRStorageInfoSensor(self.c, self.c.entry, "TEST")
        self.assertEqual(info.extra_state_attributes["storage_health"], "unknown")
        self.assertFalse(info.extra_state_attributes["playback_supported"])


if __name__ == "__main__":
    unittest.main()
