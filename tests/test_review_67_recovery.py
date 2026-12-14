"""Entry lifecycle, cleanup ownership and media recovery checks."""

import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import test_integration as t

integration = t.release.services
DOMAIN = t.m.DOMAIN
DEVICE = "/ISAPI/System/deviceInfo"


def process():
    return NS(returncode=None, terminate=Mock(), communicate=AsyncMock(), wait=AsyncMock())


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fixture = t.IntegrationTests()
        await fixture.asyncSetUp()
        self.c, self.xml, self.entity = fixture.c, fixture.responses, fixture.entity
        self.addAsyncCleanup(self.c.audio.async_stop_all_native_streams)
        self.addAsyncCleanup(self.c.video.async_stop_all_monitors)
        self.services = t.ServiceBoundaryTests()
        await self.services.asyncSetUp()
        self.hass = self.services.hass
        self.hass.data[DOMAIN] = {"A": self.c}
        self.hass.config_entries = NS(async_unload_platforms=AsyncMock(return_value=True))
        self.hass.services.async_remove = lambda domain, name: self.services.registered.pop(name)
        self.call = self.services.call

    async def test_declined_unload_restores_service_access(self):
        async def decline(*args):
            with self.assertRaises(ValueError):
                await self.call("video_start_monitor", entry_id="A")
            self.assertFalse(t.ws._iter_coordinators(self.hass))
            return False

        self.hass.config_entries.async_unload_platforms.side_effect = decline
        self.assertFalse(await integration.async_unload_entry(self.hass, self.c.entry))
        await self.call("video_start_monitor", entry_id="A", classifier=False)
        self.assertIsNotNone(self.c.video.monitor_owner("1"))
        self.assertEqual(t.ws._iter_coordinators(self.hass), [self.c])

    async def test_stream_service_rechecks_registry_after_authorization(self):
        c = self.c
        c.entities = {"camera.demo": self.entity}
        await integration._register_stream_service(self.hass, DOMAIN)
        c.async_set_stream_mode = AsyncMock()

        async def replace(user_id):
            self.hass.data[DOMAIN]["A"] = self.services.coordinator
            return NS(is_active=True, is_admin=True)

        self.hass.auth = NS(async_get_user=replace)
        handler, schema = self.services.registered["set_stream_mode"]
        with self.assertRaises(ValueError):
            await handler(NS(service="set_stream_mode", context=NS(user_id="admin"),
                             data=schema({"entity_id": "camera.demo", "mode": "snapshot"})))
        c.async_set_stream_mode.assert_not_awaited()

    async def test_audio_stop_waiting_for_lock_preserves_new_process(self):
        audio = self.c.audio
        original, replacement = process(), process()
        async with audio._locks.setdefault("1", asyncio.Lock()):
            audio._native_processes["1"] = original
            stop = asyncio.create_task(self.call("audio_stop_stream", entry_id="A"))
            await asyncio.sleep(0)
            self.assertFalse(stop.done())
            await audio._terminate(original)
            audio._native_processes["1"] = replacement
        await asyncio.wait_for(stop, 1)
        replacement.terminate.assert_not_called()
        await self.call("audio_stop_stream", entry_id="A")
        replacement.wait.assert_awaited_once()

    async def test_old_stop_after_same_camera_restart_is_rejected(self):
        await self.call("video_start_monitor", entry_id="A", classifier=False)

        async def restart(user_id):
            await self.call("video_stop_monitor", entry_id="A")
            await self.call("video_start_monitor", entry_id="A", classifier=False)
            return NS(is_admin=True, is_active=True)

        self.hass.auth = NS(async_get_user=restart)
        handler, schema = self.services.registered["video_stop_monitor"]
        with self.assertRaises(ValueError):
            await handler(NS(service="video_stop_monitor", context=NS(user_id="admin"),
                             data=schema({"entry_id": "A", "channel": "1"})))
        self.assertFalse(self.c.video.monitor_owner("1").done())

    async def test_setup_cancellation_preserves_sibling_and_retry(self):
        c = self.c
        other = self.services.coordinator
        self.hass.data[DOMAIN] = {"entry": other}
        c.entry.data["recorder_serial"] = "TEST"
        c.async_config_entry_first_refresh = AsyncMock()
        c.async_start_alarm_stream = AsyncMock()

        async def cancel(*args):
            with self.assertRaises(ValueError):
                await self.call("video_start_monitor", entry_id="A")
            raise asyncio.CancelledError

        forward = self.hass.config_entries.async_forward_entry_setups = AsyncMock(side_effect=cancel)
        with (
            patch.object(integration, "HikvisionCoordinator", return_value=c),
            patch.object(integration, "_create_parent_dvr_device"),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await integration.async_setup_entry(self.hass, c.entry)
            self.assertEqual(self.hass.data[DOMAIN], {"entry": other})
            self.hass.config_entries.async_unload_platforms.assert_awaited_once()
            await self.call("video_enable", entry_id="entry")
            self.assertTrue(other.video.get_state("1")["enabled"])
            forward.side_effect = None
            self.assertTrue(await integration.async_setup_entry(self.hass, c.entry))
        await self.call("video_start_monitor", entry_id="A", classifier=False)
        self.assertTrue(await integration.async_unload_entry(self.hass, c.entry))
        await self.call("video_disable", entry_id="entry")
        self.assertFalse(other.video.get_state("1")["enabled"])

    async def test_fresh_clip_excludes_classifier_off_period(self):
        c = self.c
        c.audio.set_enabled("1", True)
        c.audio_classifier = NS(classify_clip=AsyncMock(return_value={"label": "impact", "confidence": 0.99}))
        await self.call("audio_enable_classifier", entry_id="A")
        await c.async_ingest_audio_samples("1", [0.01])
        await self.call("audio_disable_classifier", entry_id="A")
        await c.async_ingest_audio_samples("1", [1.0] * 10)
        self.assertTrue(c.audio.get_state("1")["clipping"])
        await self.call("audio_enable_classifier", entry_id="A")
        self.assertEqual(c.audio.get_classifier_clip("1"), [])
        await c.async_ingest_audio_samples("1", [-1.0] * 10)
        self.assertEqual(c.audio_classifier.classify_clip.await_args.args[2], [[-1.0] * 10])
        self.assertEqual(len(c.audio.get_clip("1")), 3)
        c.hass.bus.async_fire.assert_called_once()

    async def test_repeated_worker_failure_blocks_recovery_until_confirmed(self):
        c = self.c
        c.entities = {"camera.demo": self.entity}
        stream = self.entity.stream = NS(stop=AsyncMock(side_effect=[TimeoutError(), TimeoutError(), None]))
        self.xml[DEVICE] = t.DEVICE.replace("TEST", "OTHER")
        with self.assertRaises(TimeoutError):
            await c.async_request_refresh()
        self.xml[DEVICE] = t.DEVICE
        with self.assertRaises(TimeoutError):
            await c.async_request_refresh()
        self.assertIsNone(await self.entity.stream_source())
        await c.async_request_refresh()
        self.assertTrue(await self.entity.stream_source())
        self.assertEqual(stream.stop.await_count, 3)
        self.assertFalse(c._pending_stream_stops)

    async def test_unload_retries_detached_stream_after_entity_is_gone(self):
        c = self.c
        c.entities = {"camera.demo": self.entity}
        stream = self.entity.stream = NS(stop=AsyncMock(side_effect=[TimeoutError(), None]))
        with self.assertRaises(TimeoutError):
            await integration.async_unload_entry(self.hass, c.entry)
        c.entities.clear()
        with self.assertRaises(ValueError):
            await self.call("video_start_monitor", entry_id="A")
        self.assertTrue(await integration.async_unload_entry(self.hass, c.entry))
        self.assertEqual(stream.stop.await_count, 2)
        self.hass.config_entries.async_unload_platforms.assert_awaited_once()
        self.assertFalse(self.services.registered)
