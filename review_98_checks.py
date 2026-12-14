"""Offline acceptance probes for the 98-finding review. No real device calls."""
import asyncio
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

sys.path[:0] = [str(Path.cwd()), str(Path.cwd() / "tests")]
import test_integration as t  # noqa: E402

STREAMS = "/ISAPI/Streaming/channels"
STORAGE = "/ISAPI/ContentMgmt/Storage"
PROXY = "/ISAPI/ContentMgmt/InputProxy/channels"


class Review(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fixture = t.IntegrationTests()
        await fixture.asyncSetUp()
        self.c, self.xml, self.entity = fixture.c, fixture.responses, fixture.entity
        self.addAsyncCleanup(self.c.audio.async_stop_all_native_streams)
        self.addAsyncCleanup(self.c.video.async_stop_all_monitors)
        self.svc = t.ServiceBoundaryTests()
        await self.svc.asyncSetUp()
        self.svc.hass.data[t.m.DOMAIN] = {"A": self.c}
        self.addAsyncCleanup(self.svc.manager.async_stop_all_monitors)

    async def test_revocation_after_main_stream_remapped(self):
        # 103 is selected while 101 is unavailable. After 101 returns, the
        # active process is still attached to 103, which is disabled next.
        self.xml[STREAMS] = t.STREAMS.replace(">101<", ">103<")
        c = self.c
        await c.async_request_refresh()
        self.assertEqual(c.get_stream_profiles("1")["main"]["id"], "103")
        entered, queue = asyncio.Event(), asyncio.Queue()

        async def read(size):
            entered.set()
            return await queue.get()

        proc = NS(stdout=NS(read=read), stderr=None, returncode=None,
                  terminate=Mock(), wait=AsyncMock(), communicate=AsyncMock())
        with patch.object(asyncio, "create_subprocess_exec", return_value=proc):
            await c.async_start_native_audio_stream("1", profile="main", enable_classifier=False)
            worker = c.audio._native_tasks["1"]
            await asyncio.wait_for(entered.wait(), 1)
            self.xml[STREAMS] = t.STREAMS.replace("</StreamingChannelList>",
                                                 "<StreamingChannel><id>103</id></StreamingChannel></StreamingChannelList>")
            await c.async_request_refresh()
            self.assertEqual(c.get_stream_profiles("1")["main"]["id"], "101")
            self.xml[STREAMS] = self.xml[STREAMS].replace("<id>103</id>", "<id>103</id><Audio><enabled>false</enabled></Audio>")
            await c.async_request_refresh()
            queue.put_nowait(bytes([1, 0]))
            queue.put_nowait(b"")
            await asyncio.wait_for(asyncio.gather(worker, return_exceptions=True), 1)
            self.assertFalse(c.audio.get_state("1")["sample_count"], "Accepted PCM after 103 was disabled")

    async def test_queued_start_cannot_outlive_disable_restore(self):
        c = self.c
        lock = c.audio._locks.setdefault("1", asyncio.Lock())
        with patch.object(asyncio, "create_subprocess_exec", side_effect=FileNotFoundError) as launch:
            async with lock:
                queued = asyncio.create_task(c.async_start_native_audio_stream("1", profile="sub"))
                await asyncio.sleep(0)
                self.assertFalse(queued.done())
                self.xml[STREAMS] = t.STREAMS.replace("<id>102</id>", "<id>102</id><Audio><enabled>false</enabled></Audio>")
                await c.async_request_refresh()
                self.xml[STREAMS] = t.STREAMS
                await c.async_request_refresh()
            try:
                await queued
            except t.m.UpdateFailed:
                pass
            await asyncio.sleep(0)
            self.assertEqual(launch.await_count, 0)

    async def test_one_shot_uses_only_eligible_samples(self):
        c = self.c
        c.audio.set_enabled("1", True)
        c.audio.set_classifier_enabled("1", False)
        c.audio_classifier = NS(classify_clip=AsyncMock(return_value=None))
        await self.svc.call("audio_ingest_samples", samples=[123] * 10, classifier=False)
        c.audio_classifier.classify_clip.assert_not_awaited()
        await self.svc.call("audio_ingest_samples", samples=[32767] * 10, classifier=True)
        c.audio_classifier.classify_clip.assert_awaited_once()
        clip = c.audio_classifier.classify_clip.await_args.args[2]
        self.assertEqual(sum(map(len, clip)), 10, "Disabled samples were sent to the one-shot classifier")

    async def test_cancelled_audio_service_clears_running(self):
        c = self.c
        c.audio.set_enabled("1", True)
        started = asyncio.Event()

        async def classify(*a, **kw):
            started.set()
            await asyncio.Event().wait()

        c.audio_classifier = NS(classify_clip=classify)
        task = asyncio.create_task(self.svc.call("audio_ingest_samples", samples=[32767] * 10, classifier=True))
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        state = c.audio.get_state("1")
        self.assertFalse(state["inference_pending"])
        self.assertNotEqual(state["classifier_runtime_status"], "running")

    async def test_unit_speed_correction_uses_unit_speed(self):
        c = self.c
        c._ensure_ptz_supported = AsyncMock(return_value=c.get_camera("1")["identity_revision"])
        c._send_put_xml_with_response = AsyncMock(return_value=("", {}))
        await self.svc.call("ptz_return_to_center", state={"pan": 1}, speed=1, duration=100, step_delay=50)
        body = c._send_put_xml_with_response.await_args.args[1]
        self.assertEqual(ET.fromstring(body).findtext("{*}pan"), "-1")

    async def test_input_event_newer_than_inventory_survives_refresh(self):
        c = self.c
        c._alarm_states["stream_connected"] = True
        get = c._request_xml.side_effect
        sent = False

        async def fetch(method, path, **kwargs):
            nonlocal sent
            if path == STORAGE and not sent:
                sent = True
                t.alarm.apply_alert(c, ET.fromstring(
                    "<event><eventType>IO</eventType><inputIOPortID>5</inputIOPortID><eventState>active</eventState></event>"
                ))
                self.assertTrue(c._alarm_states.get("alarm_input_5"))
            return await get(method, path, **kwargs)

        c._request_xml.side_effect = fetch
        await c.async_request_refresh()
        self.assertTrue(sent)
        self.assertTrue(c._alarm_states.get("alarm_input_5"), "An older inventory erased the active alarm")

    async def test_motion_clear_after_activation(self):
        c = self.c
        for state in ("active", "inactive"):
            t.alarm.apply_alert(c, ET.fromstring(
                f"<event><eventType>VMD</eventType><channelID>1</channelID><eventState>{state}</eventState></event>"
            ))
            self.assertEqual(c._camera_motion_active("1"), state == "active")

    async def test_absent_free_space_stays_unknown(self):
        self.xml[STORAGE] = t.STORAGE.replace("<freeSpace>500</freeSpace>", "")
        await self.c.async_request_refresh()
        data = self.c.data["storage"]
        self.assertNotIn("free_space_mb", data["hdds"][0])
        self.assertIsNone(data.get("free_capacity_mb"), "Missing free space was converted to zero")

    async def test_replacement_distinguishable_in_card_state(self):
        def serial(name):
            return t.PROXY.replace("</online>", f"</online><serialNumber>{name}</serialNumber>")

        self.xml[PROXY] = serial("FIRST")
        await self.c.async_request_refresh()
        before = self.entity.extra_state_attributes
        revision = self.c.get_camera("1")["identity_revision"]
        self.xml[PROXY] = serial("SECOND")
        await self.c.async_request_refresh()
        self.assertNotEqual(self.c.get_camera("1")["identity_revision"], revision)
        after = self.entity.extra_state_attributes
        self.assertNotEqual(before.get("identity_revision"), after.get("identity_revision"),
                            "No camera generation for invalidating card state")

    async def test_ordinary_disabled_stream_rejected(self):
        self.xml[STREAMS] = t.STREAMS.replace("<id>102</id>", "<id>102</id><Audio><enabled>false</enabled></Audio>")
        await self.c.async_request_refresh()
        with self.assertRaises(t.m.UpdateFailed):
            await self.c.async_start_native_audio_stream("1", profile="sub")


    async def test_superseded_seek_does_not_overwrite_newer_client(self):
        c = self.c
        c.entities = {"camera.demo": self.entity}
        await t.release.services._register_stream_service(self.svc.hass, t.m.DOMAIN)
        handler, schema = self.svc.registered["playback_seek"]
        started, release = asyncio.Event(), asyncio.Event()
        old, new = "2026-01-01T10:00:00", "2026-01-01T12:00:00"

        async def delayed(channel, timestamp):
            if timestamp == old:
                started.set()
                await release.wait()
            return {"playback_uri": "rtsp://demo.invalid/clip"}

        def seek(timestamp):
            data = schema(dict(entity_id="camera.demo", timestamp=timestamp))
            return handler(NS(service="playback_seek", data=data, context=NS(user_id=None)))

        c.search_playback_uri = delayed
        task = asyncio.create_task(seek(old))
        try:
            await asyncio.wait_for(started.wait(), 1)
            await seek(new)
        finally:
            release.set()
            await asyncio.wait_for(task, 1)
        self.assertEqual(self.entity.extra_state_attributes["playback_requested_time"], new)


if __name__ == "__main__":
    unittest.main()
