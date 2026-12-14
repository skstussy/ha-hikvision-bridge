"""Offline recovery checks for interrupted refreshes and overlapping media operations."""

import asyncio
import unittest
import xml.etree.ElementTree as ET
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import test_integration as t

PROXY = "/ISAPI/ContentMgmt/InputProxy/channels"
STREAMS = "/ISAPI/Streaming/channels"
DEVICE = "/ISAPI/System/deviceInfo"


def camera(serial, address="192.0.2.1"):
    return (
        "<channels><InputProxyChannel><id>1</id>"
        f"<serialNumber>{serial}</serialNumber><ipAddress>{address}</ipAddress>"
        "</InputProxyChannel></channels>"
    )


def process():
    return NS(returncode=None, terminate=Mock(), communicate=AsyncMock(), wait=AsyncMock())


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        f = t.IntegrationTests()
        await f.asyncSetUp()
        self.c, self.xml, self.entity = f.c, f.responses, f.entity
        self.addAsyncCleanup(self.c.audio.async_stop_all_native_streams)
        self.addAsyncCleanup(self.c.video.async_stop_all_monitors)

    async def test_interrupted_conflict_and_original_camera_return(self):
        c = self.c
        self.xml[PROXY] = camera("A")
        await c.async_request_refresh()
        original = c.get_camera("1")["identity_revision"]
        c.video.set_options("1", object_threshold=0.91)
        await c.async_start_video_monitor("1", classifier_enabled=False)
        monitor = c.video._monitor_tasks["1"]
        self.xml[PROXY] = camera("B")
        self.xml[STREAMS] = TimeoutError()
        with self.assertRaises(TimeoutError):
            await c.async_request_refresh()
        self.assertTrue(monitor.done())
        self.assertFalse(c.media_camera("1"))
        self.xml[STREAMS] = t.STREAMS
        for partial in (TimeoutError(), camera("")):
            self.xml[PROXY] = partial
            await c.async_request_refresh()
            self.assertFalse(c.media_camera("1"))
        self.xml[PROXY] = camera("A")
        await c.async_request_refresh()
        self.assertTrue(self.entity.available)
        with self.assertRaises(t.m.UpdateFailed):
            c._check_control_target("1", original)
        self.assertEqual(c.video.get_config("1")["object_threshold"], 0.91)
        self.assertFalse(c.video._monitor_tasks)

    async def test_motion_wakeup_clears_before_stream_discovery(self):
        c = self.c
        await c.async_start_video_monitor("1", classifier_enabled=False)
        alert = ET.fromstring("<e><eventType>VMD</eventType><eventState>active</eventState><channelID>1</channelID></e>")
        t.alarm.apply_alert(c, alert)
        self.assertTrue(c.video._motion_events["1"].is_set())
        self.xml[PROXY] = t.PROXY.replace("true", "false")
        self.xml[STREAMS] = TimeoutError()
        with self.assertRaises(TimeoutError):
            await c.async_request_refresh()
        t.alarm.apply_alert(c, alert)
        self.assertFalse(c.video._motion_events["1"].is_set())
        self.assertFalse(c._alarm_states.get("motion_1", False))

    async def test_reconfirming_identity_does_not_override_known_outage(self):
        c = self.c
        self.xml[PROXY] = camera("A")
        status = "<InputProxyChannelStatus><id>1</id><online>false</online></InputProxyChannelStatus>"
        self.xml[PROXY + "/status"] = status
        await c.async_request_refresh()
        self.xml[PROXY + "/status"] = TimeoutError()
        for serial in ("", "A"):
            self.xml[PROXY] = camera(serial, "192.0.2.2")
            await c.async_request_refresh()
        self.assertTrue(c.media_camera("1"))
        with self.assertRaises(t.m.UpdateFailed):
            c._check_control_target("1")
        self.xml[PROXY + "/status"] = status.replace("false", "true")
        await c.async_request_refresh()
        self.assertTrue(c._check_control_target("1"))

    async def test_preloaded_playback_detaches_before_recorder_recovery(self):
        c, entity = self.c, self.entity
        c.entities = {"camera.demo": entity}
        c.entry.data["recorder_serial"] = "TEST"
        await entity.start_playback("rtsp://demo.invalid/clip")
        stream = entity.stream = NS(dynamic_stream_settings=NS(preload_stream=True), stop=AsyncMock())
        self.xml[DEVICE] = t.DEVICE.replace("TEST", "OTHER")
        with self.assertRaises(t.m.UpdateFailed):
            await c.async_request_refresh()
        stream.stop.assert_awaited_once()
        self.assertFalse(stream.dynamic_stream_settings.preload_stream)
        self.assertIsNone(entity.stream)
        self.xml[DEVICE] = t.DEVICE
        await c.async_request_refresh()
        self.assertFalse(entity._playback_active)
        self.assertIsNone(entity.stream)
        self.assertTrue(await entity.stream_source())

    async def test_audio_already_queued_is_stale_but_new_pcm_is_accepted(self):
        c = self.c
        started, release, queued, fresh = (asyncio.Event() for _ in range(4))
        chunks = asyncio.Queue()
        observed = []

        async def read(size):
            if started.is_set() and chunks.empty():
                queued.set()
            return await chunks.get()

        async def ingest(cam, samples):
            observed.extend(samples)
            started.set()
            await release.wait()
            if 3 in samples:
                fresh.set()

        proc = process()
        proc.stdout, proc.stderr = NS(read=read), None
        c.async_ingest_audio_samples = ingest
        with patch.object(asyncio, "create_subprocess_exec", return_value=proc):
            await c.async_start_native_audio_stream("1")
            chunks.put_nowait(b"\x01\x00")
            await asyncio.wait_for(started.wait(), 1)
            chunks.put_nowait(b"\x02\x00\xff")
            await asyncio.wait_for(queued.wait(), 1)
            c.audio.set_enabled("1", False)
            c.audio.set_enabled("1", True)
            release.set()
            chunks.put_nowait(b"\x7f\x03\x00")
            await asyncio.wait_for(fresh.wait(), 1)
            self.assertEqual(observed, [1, 3])

    async def test_all_children_attempted_and_failed_exit_retried(self):
        c = self.c
        failed, other = process(), process()
        failed.wait.side_effect = [TimeoutError(), None]
        c.audio._native_processes.update({"1": failed, "2": other})
        self.xml[DEVICE] = t.DEVICE.replace("TEST", "OTHER")
        with self.assertRaises(TimeoutError):
            await c.async_request_refresh()
        other.wait.assert_awaited_once()
        self.assertEqual(c.audio._native_processes, {"1": failed})
        self.xml[DEVICE] = t.DEVICE
        await c.async_request_refresh()
        self.assertEqual(failed.wait.await_count, 2)
        self.assertFalse(c.audio._native_processes)
        self.assertFalse(c.recorder_mismatch)

    async def test_snapshot_stills_follow_playback_transitions(self):
        entity = self.entity
        await entity.set_stream_mode("snapshot")
        self.assertFalse(entity.use_stream_for_stills)
        await entity.start_playback("rtsp://demo.invalid/clip")
        self.assertTrue(entity.use_stream_for_stills)
        await entity.stop_playback()
        self.assertFalse(entity.use_stream_for_stills)
        await entity.set_stream_mode("rtsp")
        self.assertTrue(entity.use_stream_for_stills)

    async def test_replacement_monitor_processes_next_motion(self):
        c = self.c
        cycles = asyncio.Queue()

        async def cycle(cam, motion_active):
            cycles.put_nowait(motion_active)

        c.async_run_video_detection_cycle = cycle
        await c.async_start_video_monitor("1")
        await asyncio.wait_for(cycles.get(), 1)
        stopping = asyncio.create_task(c.async_stop_video_monitor("1"))
        await asyncio.sleep(0)
        await c.async_start_video_monitor("1")
        await asyncio.wait_for(stopping, 1)
        await asyncio.wait_for(cycles.get(), 1)
        c.video.signal_motion("1")
        self.assertTrue(await asyncio.wait_for(cycles.get(), 1))
        self.assertEqual(c.video.get_state("1")["loop_status"], "running")
        await c.async_stop_video_monitor("1")
        self.assertEqual(c.video.get_state("1")["loop_status"], "stopped")
