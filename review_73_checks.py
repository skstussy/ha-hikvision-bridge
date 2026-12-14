"""Supplementary checks for the 73-item review. Run from the integration repository root."""

import asyncio
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

sys.path[:0] = [str(Path.cwd()), str(Path.cwd() / "tests")]
import test_integration as t  # noqa: E402

DEVICE = "/ISAPI/System/deviceInfo"
PROXY = "/ISAPI/ContentMgmt/InputProxy/channels"
STREAMS = "/ISAPI/Streaming/channels"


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

    async def test_motion_clear_survives_declined_unload(self):
        c, services = self.c, await self.services()
        motion = t.binary.HikvisionCameraMotionBinary(c, "TEST", "1")
        c._alarm_states["stream_connected"] = True

        def alert(state):
            t.alarm.apply_alert(c, ET.fromstring(
                f"<event><channelID>1</channelID><eventType>VMD</eventType><eventState>{state}</eventState></event>"
            ))

        async def decline(*args):
            alert("inactive")
            return False

        alert("active")
        self.assertTrue(motion.available and motion.is_on)
        services.hass.config_entries.async_unload_platforms.side_effect = decline
        self.assertFalse(await t.release.services.async_unload_entry(services.hass, c.entry))
        await c.async_request_refresh()
        self.assertFalse(motion.available and motion.is_on)

    async def test_declined_unload_keeps_accepted_audio_start(self):
        c, services = self.c, await self.services()
        chunks = asyncio.Queue()

        async def read(size):
            return await chunks.get()

        async def decline(*args):
            await asyncio.sleep(0)
            return False

        services.hass.config_entries.async_unload_platforms.side_effect = decline
        proc = NS(stdout=NS(read=read), stderr=None, returncode=None,
                  terminate=Mock(), communicate=AsyncMock(), wait=AsyncMock())
        with patch.object(asyncio, "create_subprocess_exec", return_value=proc):
            await services.call("audio_start_stream", entry_id="A")
            self.assertTrue(c.audio.get_state("1")["native_stream_enabled"])
            self.assertFalse(await t.release.services.async_unload_entry(services.hass, c.entry))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertEqual(c.audio.get_state("1")["native_stream_status"], "running")

    async def test_failed_snapshot_stop_does_not_mask_other_camera_status(self):
        c, entity = self.c, self.entity
        self.xml[PROXY] = t.PROXY.replace("</channels>", t.PROXY.split("<channels>")[1].replace("1", "2"))
        await c.async_request_refresh()
        self.assertTrue(c.get_camera("2")["online"])
        entity.stream = NS(stop=AsyncMock(side_effect=TimeoutError()))
        with self.assertRaises(TimeoutError):
            await entity.set_stream_mode("snapshot")
        self.xml[PROXY] = self.xml[PROXY].replace("<id>2</id><online>true", "<id>2</id><online>false")
        try:
            await c.async_request_refresh()
        except (t.m.UpdateFailed, TimeoutError):
            c.last_update_success = False
        online = t.binary.HikvisionCameraOnlineBinary(c, "TEST", "2")
        self.assertTrue(online.available and not online.is_on, "Offline status never published for camera 2")

    async def test_failed_setup_cleanup_retried_on_new_setup(self):
        c, services = self.c, await self.services()
        hass, integration = services.hass, t.release.services
        hass.data[t.m.DOMAIN].clear()
        services.registered.clear()
        c.entry.data["recorder_serial"] = "TEST"
        c.async_config_entry_first_refresh = AsyncMock()
        other = t.IntegrationTests()
        await other.asyncSetUp()
        new = other.c
        new.entry = c.entry
        new.async_config_entry_first_refresh = AsyncMock()
        new.async_start_alarm_stream = AsyncMock()
        worker = NS(stop=AsyncMock(side_effect=[TimeoutError(), None]))

        async def partial(*args):
            c.entities = {"camera.demo": self.entity}
            self.entity.stream = worker
            raise RuntimeError("platform failed")

        forward = hass.config_entries.async_forward_entry_setups = AsyncMock(side_effect=partial)
        with (
            patch.object(integration, "HikvisionCoordinator", side_effect=[c, new]),
            patch.object(integration, "_create_parent_dvr_device"),
        ):
            with patch.object(integration, "_LOGGER", create=True), self.assertRaisesRegex(RuntimeError, "platform failed"):
                await integration.async_setup_entry(hass, c.entry)
            forward.side_effect = None
            loaded = await integration.async_setup_entry(hass, new.entry)
        self.assertFalse(loaded and worker.stop.await_count < 2,
                         f"Setup succeeded after {worker.stop.await_count} stops and no confirmed exit")

    async def test_alarm_listener_resumes_if_recovery_overlaps_declined_unload(self):
        c, services = self.c, await self.services()
        stopping = asyncio.Event()

        async def listen(coordinator):
            await stopping.wait()

        def background(hass, coro, name):
            return asyncio.create_task(coro)

        async def decline(*args):
            self.xml[DEVICE] = t.DEVICE
            await c.async_request_refresh()
            return False

        c.entry.async_create_background_task = background
        services.hass.config_entries.async_unload_platforms.side_effect = decline
        with patch.object(t.m.alarm, "listen", listen):
            await c.async_start_alarm_stream()
            await asyncio.sleep(0)
            self.xml[DEVICE] = t.DEVICE.replace("TEST", "OTHER")
            with self.assertRaises(t.m.UpdateFailed):
                await c.async_request_refresh()
            self.assertTrue(c._resume_alerts)
            self.assertFalse(await t.release.services.async_unload_entry(services.hass, c.entry))
            await c.async_request_refresh()
            self.assertTrue(c.media_camera("1"))
            try:
                self.assertTrue(c._alarm_stream_task is not None and not c._alarm_stream_task.done())
            finally:
                stopping.set()
                await c.async_stop_alarm_stream()

    async def test_classifier_toggle_preserves_split_pcm_for_levels(self):
        c = self.c
        chunks = asyncio.Queue()
        first_read = asyncio.Event()
        reads = 0

        async def read(size):
            nonlocal reads
            reads += 1
            if reads == 2:
                first_read.set()
            return await chunks.get()

        proc = NS(stdout=NS(read=read), stderr=None, returncode=None,
                  terminate=Mock(), communicate=AsyncMock(), wait=AsyncMock())
        with patch.object(asyncio, "create_subprocess_exec", return_value=proc):
            await c.async_start_native_audio_stream("1")
            task = c.audio._native_tasks["1"]
            chunks.put_nowait(b"\xff")
            await asyncio.wait_for(first_read.wait(), 1)
            c.audio.set_classifier_enabled("1", False)
            chunks.put_nowait(b"\x7f")
            chunks.put_nowait(b"")
            await asyncio.wait_for(task, 1)
        state = c.audio.get_state("1")
        self.assertEqual(state["native_stream_bytes"], 2)
        self.assertEqual((state["sample_count"], state["peak"]), (1, 32767 / 32768))

    async def start_before_poll_completes(self):
        c = self.c
        seen = []
        chunks = asyncio.Queue()

        async def read(size):
            return await chunks.get()

        async def launch(*args, **kwargs):
            sub = c.get_stream_profiles("1").get("sub", {})
            seen.append((bool(c.media_camera("1")), sub.get("audio_enabled")))
            return NS(stdout=NS(read=read), stderr=None, returncode=None,
                      terminate=Mock(), communicate=AsyncMock(), wait=AsyncMock())

        with patch.object(asyncio, "create_subprocess_exec", side_effect=launch):
            await c.async_start_native_audio_stream("1", profile="sub")
            self.assertEqual(seen, [])
            try:
                await c.async_request_refresh()
            except t.m.UpdateFailed:
                pass
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        return seen

    async def test_no_audio_launch_after_recorder_mismatch(self):
        self.c.entry.data["recorder_serial"] = "TEST"
        self.xml[DEVICE] = t.DEVICE.replace("TEST", "OTHER")
        seen = await self.start_before_poll_completes()
        self.assertTrue(self.c.recorder_mismatch)
        self.assertEqual(seen, [], "Launcher observed recorder already blocked")

    async def test_no_audio_launch_after_profile_disabled(self):
        tag = "<id>102</id>"
        self.xml[STREAMS] = t.STREAMS.replace(tag, tag + "<Audio><enabled>false</enabled></Audio>")
        seen = await self.start_before_poll_completes()
        self.assertIs(self.c.get_stream_profiles("1")["sub"]["audio_enabled"], False)
        self.assertEqual(seen, [], "Launcher observed audio already disabled")

    async def test_reconfigure_does_not_report_success_on_failed_reload(self):
        flow = t.flow.HikvisionFlow()
        entry = self.c.entry
        entry.data.update(host="old.invalid", recorder_serial="TEST")
        proposed = t.flow._build_connection_schema()({"host": "new.invalid"})
        config = NS(async_update_entry=Mock(), async_reload=AsyncMock(return_value=False))
        flow.hass = NS(data={t.m.DOMAIN: {"A": self.c}}, config_entries=config)
        flow._get_reconfigure_entry = lambda: entry
        flow._async_current_entries = lambda: [entry]
        flow._test_connection = AsyncMock(return_value="TEST")
        flow.async_abort = lambda reason: reason
        flow.async_show_form = lambda **kwargs: kwargs
        result = await flow.async_step_reconfigure(proposed)
        config.async_reload.assert_awaited_once_with("A")
        self.assertNotEqual(result, "reconfigure_successful")

    async def test_partial_platform_unload_does_not_reopen_controls(self):
        c, services = self.c, await self.services()
        c.entities = {"camera.demo": self.entity}
        c._send_put_xml = AsyncMock()

        async def partial(*args):
            # The camera platform finished removing its entities. Another
            # platform failed, so the combined unload result is false.
            c.entities.clear()
            return False

        services.hass.config_entries.async_unload_platforms.side_effect = partial
        self.assertFalse(await t.release.services.async_unload_entry(services.hass, c.entry))
        try:
            await services.call("focus", entry_id="A", duration=1)
        except (KeyError, ValueError, t.m.UpdateFailed):
            pass
        writes = [call.args[1] for call in c._send_put_xml.await_args_list if "<focus>60</focus>" in call.args[1]]
        self.assertFalse(writes, "Automation issued movement after the camera platform was removed")


if __name__ == "__main__":
    unittest.main()
