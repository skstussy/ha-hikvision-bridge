"""Recovery checks for audio discovery and dashboard entity metadata."""
import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import test_integration as t

STREAMS = "/ISAPI/Streaming/channels"
DISABLED = t.STREAMS.replace("<id>102</id>", "<id>102</id><Audio><enabled>false</enabled></Audio>")


class Recovery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fixture = t.IntegrationTests()
        await fixture.asyncSetUp()
        self.c, self.xml = fixture.c, fixture.responses
        self.addAsyncCleanup(self.c.audio.async_stop_all_native_streams)
        self.addAsyncCleanup(self.c.video.async_stop_all_monitors)

    async def test_disabled_then_restored_during_launch(self):
        entered, release = asyncio.Event(), asyncio.Event()
        proc = NS(stdout=NS(read=AsyncMock(return_value=b"")), stderr=None, returncode=None,
                  terminate=Mock(), communicate=AsyncMock(), wait=AsyncMock())

        async def launch(*args, **kwargs):
            entered.set()
            await release.wait()
            return proc

        with patch.object(asyncio, "create_subprocess_exec", side_effect=launch):
            await self.c.async_start_native_audio_stream("1", profile="sub", enable_classifier=False)
            worker = self.c.audio._native_tasks["1"]
            try:
                await asyncio.wait_for(entered.wait(), 1)
                for inventory in (DISABLED, t.STREAMS):
                    self.xml[STREAMS] = inventory
                    await self.c.async_request_refresh()
            finally:
                release.set()
                await asyncio.wait_for(worker, 1)
        proc.stdout.read.assert_not_awaited()
        proc.terminate.assert_called_once()
        self.assertEqual(self.c.audio.get_state("1")["native_stream_restart_count"], 0)

    async def test_negative_evidence_survives_cancelled_poll(self):
        self.xml[STREAMS] = DISABLED
        original = self.c._request_xml.side_effect

        async def fetch(method, path, **kwargs):
            if path == "/ISAPI/ContentMgmt/Storage":
                raise asyncio.CancelledError
            return await original(method, path, **kwargs)

        self.c._request_xml.side_effect = fetch
        with self.assertRaises(asyncio.CancelledError):
            await self.c.async_request_refresh()
        with self.assertRaises(t.m.UpdateFailed):
            await self.c.async_start_native_audio_stream("1", profile="sub")
        self.c._request_xml.side_effect = original
        self.xml[STREAMS] = t.STREAMS
        await self.c.async_request_refresh()
        self.assertIsNot(self.c.get_stream_profiles("1")["sub"]["audio_enabled"], False)

    async def test_main_audio_keeps_running_when_sub_disabled(self):
        reading = asyncio.Event()

        async def read(size):
            reading.set()
            await asyncio.Event().wait()

        proc = NS(stdout=NS(read=read), stderr=None, returncode=None,
                  terminate=Mock(), communicate=AsyncMock(), wait=AsyncMock())
        with patch.object(asyncio, "create_subprocess_exec", return_value=proc):
            await self.c.async_start_native_audio_stream("1", profile="main", enable_classifier=False)
            await asyncio.wait_for(reading.wait(), 1)
            self.xml[STREAMS] = DISABLED
            await self.c.async_request_refresh()
            await asyncio.sleep(0)
            self.assertEqual(self.c.audio.get_state("1")["native_stream_status"], "running")
            proc.terminate.assert_not_called()

    async def test_entity_roles_do_not_depend_on_device_name(self):
        for cls, role in ((t.binary.HikvisionNVRDiskFullBinary, "disk_full"),
                          (t.binary.HikvisionNVRDiskErrorBinary, "disk_error"),
                          (t.binary.HikvisionNVRAlarmStreamBinary, "alarm_stream")):
            attrs = cls(self.c, self.c.entry, "TEST").extra_state_attributes
            self.assertEqual(attrs["bridge_role"], role)
        sensor = t.sensor.HikvisionCameraAudioClassifierLabelSensor(self.c, "TEST", "1")
        self.assertEqual(sensor.extra_state_attributes["bridge_role"], "audio_classifier_label")
