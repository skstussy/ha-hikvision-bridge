"""Supplementary checks for the 67-item review. Run from the integration repository root."""

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

sys.path[:0] = [str(Path.cwd()), str(Path.cwd() / "tests")]
import test_integration as t  # noqa: E402

DEVICE = "/ISAPI/System/deviceInfo"
PROXY = "/ISAPI/ContentMgmt/InputProxy/channels"
STREAMS = "/ISAPI/Streaming/channels"


def camera(serial):
    return t.PROXY.replace("</id>", f"</id><serialNumber>{serial}</serialNumber>")


class ReviewChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fixture = t.IntegrationTests()
        await fixture.asyncSetUp()
        self.c, self.xml, self.entity = fixture.c, fixture.responses, fixture.entity
        self.addAsyncCleanup(self.c.audio.async_stop_all_native_streams)
        self.addAsyncCleanup(self.c.video.async_stop_all_monitors)

    async def services(self):
        services = t.ServiceBoundaryTests()
        await services.asyncSetUp()
        services.hass.data[t.m.DOMAIN] = {"A": self.c}
        services.hass.config_entries = NS(async_unload_platforms=AsyncMock(return_value=True))
        services.hass.services.async_remove = lambda domain, name: services.registered.pop(name)
        return services

    async def test_start_during_unload_does_not_leave_orphan_monitor(self):
        c = self.c
        services = await self.services()
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed_exit():
            entered.set()
            await release.wait()

        c.audio._native_processes["1"] = NS(
            returncode=None, terminate=Mock(), communicate=delayed_exit, wait=AsyncMock()
        )
        unload = asyncio.create_task(t.release.services.async_unload_entry(services.hass, c.entry))
        await asyncio.wait_for(entered.wait(), 1)
        try:
            await services.call("video_start_monitor", entry_id="A", classifier=False)
        except (ValueError, KeyError, t.m.UpdateFailed):
            pass
        finally:
            release.set()
        self.assertTrue(await asyncio.wait_for(unload, 1))
        self.assertNotIn("A", services.hass.data[t.m.DOMAIN])
        self.assertFalse([key for key, task in c.video._monitor_tasks.items() if not task.done()])

    async def test_delayed_stop_does_not_kill_replacement_monitor(self):
        c = self.c
        services = await self.services()
        self.xml[PROXY] = camera("OLD")
        await c.async_request_refresh()
        await c.async_start_video_monitor("1", classifier_enabled=False)

        async def authorize(user_id):
            self.xml[PROXY] = camera("NEW")
            await c.async_request_refresh()
            await c.async_start_video_monitor("1", classifier_enabled=False)
            return NS(is_active=True, is_admin=True)

        services.hass.auth = NS(async_get_user=authorize)
        handler, schema = services.registered["video_stop_monitor"]
        call = NS(service="video_stop_monitor", context=NS(user_id="test"),
                  data=schema({"channel": "1", "entry_id": "A"}))
        try:
            await handler(call)
        except (ValueError, t.m.UpdateFailed):
            pass
        self.assertEqual(c.get_camera("1")["serial_number"], "NEW")
        task = c.video._monitor_tasks.get("1")
        self.assertTrue(task is not None and not task.done())

    async def test_failed_stream_stop_retried_before_access_returns(self):
        c, entity = self.c, self.entity
        c.entities = {"camera.demo": entity}
        c.entry.data["recorder_serial"] = "TEST"
        stream = entity.stream = NS(
            source=await entity.stream_source(), stop=AsyncMock(side_effect=[TimeoutError(), None])
        )
        self.xml[DEVICE] = t.DEVICE.replace("TEST", "WRONG")
        with self.assertRaises((TimeoutError, t.m.UpdateFailed)):
            await c.async_request_refresh()
        self.xml[DEVICE] = t.DEVICE
        try:
            await c.async_request_refresh()
        except (TimeoutError, t.m.UpdateFailed):
            pass
        if c.media_camera("1"):
            self.assertEqual(stream.stop.await_count, 2, "Access restored without a successful stream stop")

    async def test_authorized_start_cannot_revive_unloaded_entry(self):
        services = await self.services()
        c = self.c

        async def authorize(user_id):
            self.assertTrue(await t.release.services.async_unload_entry(services.hass, c.entry))
            return NS(is_active=True, is_admin=True)

        services.hass.auth = NS(async_get_user=authorize)
        handler, schema = services.registered["video_start_monitor"]
        call = NS(service="video_start_monitor", context=NS(user_id="test"),
                  data=schema({"channel": "1", "entry_id": "A", "classifier": False}))
        try:
            await handler(call)
        except (ValueError, t.m.UpdateFailed):
            pass
        self.assertNotIn("A", services.hass.data[t.m.DOMAIN])
        self.assertFalse([key for key, task in c.video._monitor_tasks.items() if not task.done()])

    async def test_failed_platform_setup_cannot_accept_new_work(self):
        services = await self.services()
        hass, c, integration = services.hass, self.c, t.release.services
        hass.data[t.m.DOMAIN].clear()
        services.registered.clear()
        c.entry.data["recorder_serial"] = "TEST"
        c.async_config_entry_first_refresh = AsyncMock()
        hass.config_entries.async_forward_entry_setups = AsyncMock(side_effect=RuntimeError("platform setup"))
        with (
            patch.object(integration, "HikvisionCoordinator", return_value=c),
            patch.object(integration, "_create_parent_dvr_device"),
            self.assertRaisesRegex(RuntimeError, "platform setup"),
        ):
            await integration.async_setup_entry(hass, c.entry)
        try:
            await services.call("video_start_monitor", entry_id="A", classifier=False)
        except (KeyError, ValueError, t.m.UpdateFailed):
            pass
        self.assertFalse([key for key, task in c.video._monitor_tasks.items() if not task.done()])
        self.assertNotIn("A", hass.data[t.m.DOMAIN])

    async def test_disabled_classifier_does_not_replay_queued_samples(self):
        c = self.c
        started, release, queued, consumed = (asyncio.Event() for _ in range(4))
        chunks = asyncio.Queue()

        async def read(size):
            if chunks.empty() and started.is_set():
                queued.set()
            return await chunks.get()

        async def classify(*args, **kwargs):
            started.set()
            await release.wait()
            return {"label": "impact", "confidence": 0.99}

        async def record(*args):
            await ingest(*args)
            if release.is_set():
                consumed.set()

        ingest = c.async_ingest_audio_samples
        c.async_ingest_audio_samples = record
        c.audio_classifier = NS(classify_clip=classify)
        proc = NS(stdout=NS(read=read), stderr=None, returncode=None,
                  wait=AsyncMock(), communicate=AsyncMock(), terminate=Mock())
        with patch.object(asyncio, "create_subprocess_exec", return_value=proc):
            await c.async_start_native_audio_stream("1")
            chunks.put_nowait(b"\xff\x7f" * 1600)
            await asyncio.wait_for(started.wait(), 1)
            c.audio.set_classifier_enabled("1", False)
            chunks.put_nowait(b"\xff\x7f" * 1600)
            await asyncio.wait_for(queued.wait(), 1)
            c.audio.set_classifier_enabled("1", True)
            release.set()
            await asyncio.wait_for(consumed.wait(), 1)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertEqual((c.hass.bus.async_fire.call_count, c.audio.get_state("1")["clipping"]), (0, True))

    async def interrupted_removal(self, returning_proxy=t.PROXY):
        c = self.c
        proc = NS(returncode=None, terminate=Mock(), communicate=AsyncMock(),
                  wait=AsyncMock(side_effect=[TimeoutError(), None]))
        c.audio._native_processes["1"] = proc
        self.xml[PROXY] = self.xml[STREAMS] = "<channels/>"
        with self.assertRaises((TimeoutError, t.m.UpdateFailed)):
            await c.async_request_refresh()
        c.last_update_success = False
        self.assertFalse(c.media_camera("1"))
        self.xml[PROXY], self.xml[STREAMS] = returning_proxy, t.STREAMS
        await c.async_request_refresh()
        c.last_update_success = True
        return proc

    async def test_channel_return_requires_pending_exit_retry(self):
        self.xml[PROXY] = camera("OLD")
        await self.c.async_request_refresh()
        proc = await self.interrupted_removal(camera("OLD"))
        self.assertEqual(proc.wait.await_count, 2)
        self.assertTrue(self.c.media_camera("1"))

    async def test_pending_control_does_not_cross_failed_channel_removal(self):
        c = self.c
        self.xml[PROXY] = camera("OLD")
        await c.async_request_refresh()
        c._send_put_xml = AsyncMock()
        async with c._control_locks.setdefault("1", asyncio.Lock()):
            command = asyncio.create_task(c.focus("1", duration=1))
            await asyncio.sleep(0)
            self.assertFalse(command.done())
            await self.interrupted_removal()
        try:
            await asyncio.wait_for(command, 1)
        except t.m.UpdateFailed:
            pass
        writes = [a.args[1] for a in c._send_put_xml.await_args_list if "<focus>60</focus>" in a.args[1]]
        self.assertEqual(writes, [])

    async def test_queued_lens_command_cannot_run_after_unload(self):
        c, services = self.c, await self.services()
        c._send_put_xml = AsyncMock()
        async with c._control_locks.setdefault("1", asyncio.Lock()):
            command = asyncio.create_task(services.call("focus", entry_id="A", duration=1))
            await asyncio.sleep(0)
            self.assertFalse(command.done())
            self.assertTrue(await t.release.services.async_unload_entry(services.hass, c.entry))
        try:
            await asyncio.wait_for(command, 1)
        except (ValueError, t.m.UpdateFailed):
            pass
        writes = [a.args[1] for a in c._send_put_xml.await_args_list if "<focus>60</focus>" in a.args[1]]
        self.assertEqual(writes, [])

    async def test_queued_audio_start_cannot_spawn_after_unload(self):
        c, services = self.c, await self.services()
        waiting = asyncio.Event()

        async def read(size):
            await waiting.wait()
            return b""

        proc = NS(stdout=NS(read=read), stderr=None, returncode=None,
                  wait=AsyncMock(), communicate=AsyncMock(), terminate=Mock())
        with patch.object(asyncio, "create_subprocess_exec", return_value=proc) as spawn:
            async with c.audio._locks.setdefault("1", asyncio.Lock()):
                start = asyncio.create_task(services.call("audio_start_stream", entry_id="A"))
                await asyncio.sleep(0)
                self.assertFalse(start.done())
                self.assertTrue(await t.release.services.async_unload_entry(services.hass, c.entry))
            try:
                await asyncio.wait_for(start, 1)
            except (ValueError, t.m.UpdateFailed):
                pass
            await asyncio.sleep(0)
            self.assertEqual(spawn.await_count, 0)


if __name__ == "__main__":
    unittest.main()
