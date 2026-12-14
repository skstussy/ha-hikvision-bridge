"""Recovery paths alongside the ten review reproductions."""

import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, call, patch

import test_integration as t

integration = t.release.services


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fixture = t.IntegrationTests()
        await fixture.asyncSetUp()
        self.c, self.entity = fixture.c, fixture.entity
        self.addAsyncCleanup(self.c.audio.async_stop_all_native_streams)
        self.addAsyncCleanup(self.c.video.async_stop_all_monitors)
        services = self.services = t.ServiceBoundaryTests()
        await services.asyncSetUp()
        self.hass = services.hass
        self.hass.data[t.m.DOMAIN] = {"A": self.c}
        self.hass.config_entries = NS(async_unload_platforms=AsyncMock(return_value=True))
        self.hass.services.async_remove = lambda domain, name: services.registered.pop(name)

    async def test_cleanup_retries_without_another_core_unload(self):
        self.c.entities = {"camera.demo": self.entity}
        stream = self.entity.stream = NS(stop=AsyncMock(side_effect=[TimeoutError(), None]))
        with patch.object(integration, "_RETRY_DELAYS", (0,)):
            with self.assertRaises(TimeoutError):
                await integration.async_unload_entry(self.hass, self.c.entry)
            pending = self.hass.data[integration._PENDING_CLEANUP]
            await asyncio.wait_for(pending["A"].task, 1)
        self.assertEqual(stream.stop.await_count, 2)
        self.assertNotIn("A", pending)
        self.assertNotIn("A", self.hass.data.get(t.m.DOMAIN, {}))
        self.assertFalse(self.services.registered)
        self.hass.config_entries.async_unload_platforms.assert_awaited_once()

    async def test_successful_unload_cancels_queued_start(self):
        async def unload(*args):
            await asyncio.sleep(0)
            return True

        self.hass.config_entries.async_unload_platforms.side_effect = unload
        with patch.object(asyncio, "create_subprocess_exec") as launch:
            await self.services.call("audio_start_stream", entry_id="A")
            self.assertTrue(await integration.async_unload_entry(self.hass, self.c.entry))
            await asyncio.sleep(0)
            launch.assert_not_called()
        self.assertFalse(self.c.audio._native_tasks)

    async def test_sensor_removal_blocks_controls_even_when_camera_remains(self):
        self.c.entities = {"camera.demo": self.entity}

        async def decline(*args):
            self.c.platform_detached = True
            return False

        self.hass.config_entries.async_unload_platforms.side_effect = decline
        self.assertFalse(await integration.async_unload_entry(self.hass, self.c.entry))
        self.assertEqual(self.c.entry_state, "partial_unload")
        self.assertFalse(self.c.media_camera("1"))

    async def test_snapshot_stop_retried_then_forgotten(self):
        stream = self.entity.stream = NS(stop=AsyncMock(side_effect=[TimeoutError(), None]))
        with self.assertRaises(TimeoutError):
            await self.entity.set_stream_mode("snapshot")
        await self.c.async_request_refresh()
        await self.c.async_request_refresh()
        self.assertEqual(stream.stop.await_count, 2)
        self.assertTrue(self.c.media_camera("1"))

    async def test_reload_exception_reports_saved_but_inactive(self):
        flow = t.flow.HikvisionFlow()
        entry = self.c.entry
        entry.data.update(host="old.invalid", recorder_serial="TEST")
        proposed = t.flow._build_connection_schema()({"host": "new.invalid"})
        self.hass.config_entries.async_reload = AsyncMock(side_effect=RuntimeError())
        self.hass.config_entries.async_update_entry = Mock()
        flow.hass = self.hass
        flow._get_reconfigure_entry = lambda: entry
        flow._async_current_entries = lambda: [entry]
        flow._test_connection = AsyncMock(return_value="TEST")
        flow.async_abort = lambda reason: reason
        self.assertEqual(await flow.async_step_reconfigure(proposed), "reload_failed")
        self.hass.config_entries.async_update_entry.assert_called_once()

    async def test_split_sample_excluded_from_classifier_only(self):
        audio = self.c.audio
        audio.set_enabled("1", True)
        state = audio.get_state("1")
        self.c.async_ingest_audio_samples = AsyncMock()
        queue = asyncio.Queue()
        queue.put_nowait((state["capture_generation"], state["classifier_epoch"], [32767, 2, 3], True))
        worker = asyncio.create_task(audio._consume_audio("1", queue))
        try:
            await asyncio.wait_for(queue.join(), 1)
            self.assertEqual(self.c.async_ingest_audio_samples.await_args_list,
                             [call("1", [32767], False), call("1", [2, 3])])
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_recorder_attributes_match_across_platforms(self):
        for entity in (self.entity, t.sensor.HikvisionCameraInfoSensor(self.c, "TEST", "1"),
                       t.binary.HikvisionCameraMotionBinary(self.c, "TEST", "1")):
            attrs = entity.extra_state_attributes
            self.assertEqual(attrs["entry_id"], "A")
            self.assertEqual(str(attrs["channel"]), "1")
