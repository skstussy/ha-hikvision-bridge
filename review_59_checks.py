"""Additional offline review cases. Run with the reviewed repository as the working directory."""

import asyncio
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, Mock, patch

sys.path[:0] = [str(Path.cwd()), str(Path.cwd() / "tests")]
import test_integration as t  # noqa: E402

PROXY = "/ISAPI/ContentMgmt/InputProxy/channels"
STREAMS = "/ISAPI/Streaming/channels"


def camera(serial, address="192.0.2.1", online="true"):
    status = f"<online>{online}</online>" if online else ""
    return (
        "<channels><InputProxyChannel><id>1</id>"
        f"<serialNumber>{serial}</serialNumber><ipAddress>{address}</ipAddress>"
        f"{status}</InputProxyChannel></channels>"
    )


def motion(c, state):
    t.alarm.apply_alert(c, ET.fromstring(
        f"<alert><eventType>VMD</eventType><eventState>{state}</eventState><channelID>1</channelID></alert>"
    ))


class ReviewChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        f = t.IntegrationTests()
        await f.asyncSetUp()
        self.c, self.xml, self.entity = f.c, f.responses, f.entity
        self.addAsyncCleanup(self.c.audio.async_stop_all_native_streams)
        self.addAsyncCleanup(self.c.video.async_stop_all_monitors)

    async def refresh(self, proxy):
        self.xml[PROXY] = proxy
        await self.c.async_request_refresh()

    async def interrupted_swap(self):
        self.xml[STREAMS] = TimeoutError()
        with self.assertRaises(TimeoutError):
            await self.refresh(camera("NEW"))
        self.c.last_update_success = False
        self.xml[STREAMS] = t.STREAMS

    async def test_pending_lens_after_partial_recovery(self):
        c = self.c
        await self.refresh(camera("OLD"))
        c._send_put_xml = AsyncMock()
        lock = c._control_locks.setdefault("1", asyncio.Lock())
        async with lock:
            command = asyncio.create_task(c.focus("1", duration=1))
            await asyncio.sleep(0)
            self.assertFalse(command.done())
            await self.interrupted_swap()
            await self.refresh(camera(""))
            c.last_update_success = True
        try:
            await asyncio.wait_for(command, 1)
        except t.m.UpdateFailed:
            pass
        writes = [a.args[1] for a in c._send_put_xml.await_args_list if "<focus>60</focus>" in a.args[1]]
        self.assertEqual(writes, [])

    async def test_no_analysis_after_interrupted_swap(self):
        c = self.c
        await self.refresh(camera("OLD"))
        c.video.set_enabled("1", True)
        c.video.set_classifier_enabled("1", True)
        c.video_classifier = NS(classify_image=AsyncMock(return_value={"label": "person", "confidence": 0.99}))
        c.snapshot_image = AsyncMock(return_value=b"new camera")
        await self.interrupted_swap()
        await c.async_run_video_detection_cycle("1", motion_active=True)
        self.assertEqual((c.snapshot_image.await_count, c.hass.bus.async_fire.call_count), (0, 0))

    async def test_no_lost_motion_clear_on_poll_failure(self):
        c = self.c
        await self.refresh(camera("A"))
        c._alarm_states["stream_connected"] = True
        motion(c, "active")
        self.assertTrue(c._alarm_states["motion_1"])
        self.xml[PROXY + "/status"] = (
            "<InputProxyChannelStatus><id>1</id><online>false</online></InputProxyChannelStatus>"
        )
        self.xml[STREAMS] = TimeoutError()
        with self.assertRaises(TimeoutError):
            await c.async_request_refresh()
        c.last_update_success = False
        motion(c, "inactive")
        self.xml[STREAMS] = t.STREAMS
        self.xml[PROXY + "/status"] = self.xml[PROXY + "/status"].replace("false", "true")
        await c.async_request_refresh()
        c.last_update_success = True
        sensor = t.binary.HikvisionCameraMotionBinary(c, "TEST", "1")
        self.assertFalse(sensor.available and sensor.is_on)

    async def reconfirm(self):
        await self.refresh(camera("A", online=None))
        await self.refresh(camera("", "192.0.2.2", None))
        self.assertTrue(self.c.get_camera("1").get("identity_uncertain"))
        for _ in range(2):
            await self.refresh(camera("A", "192.0.2.2", None))
        self.assertFalse(self.c.get_camera("1").get("identity_uncertain"))
        self.assertTrue(self.entity.available)

    async def test_controls_recover_without_optional_status(self):
        c = self.c
        c._send_put_xml = AsyncMock()
        await self.refresh(camera("A", online=None))
        await c.focus("1", duration=1)
        await self.reconfirm()
        try:
            await c.focus("1", duration=1)
        except t.m.UpdateFailed as exc:
            self.fail(f"Reconfirmed camera with no offline status stayed blocked: {exc}")
        self.assertEqual(c._send_put_xml.await_count, 4)

    async def test_motion_recovers_without_optional_status(self):
        await self.reconfirm()
        motion(self.c, "active")
        self.assertTrue(self.c._alarm_states.get("motion_1", False))

    async def test_stream_detaches_when_mismatch_follows_poll_error(self):
        c, entity = self.c, self.entity
        c.entry.data["recorder_serial"] = "TEST"
        c.entities = {"camera.example": entity}
        entity.hass = NS(async_create_task=asyncio.create_task)
        stream = entity.stream = NS(source=await entity.stream_source(), stop=AsyncMock())
        c.async_update_listeners = entity._update_stream_source
        c.verify_ssl = True
        c.digest = NS(async_get_authorization=AsyncMock(return_value="example"))
        c.session = MagicMock()
        c.session.get.return_value.__aenter__.return_value = NS(status=503)
        sleeping = asyncio.Event()

        async def backoff(delay):
            sleeping.set()
            await asyncio.Event().wait()

        # The alert listener has already published its disconnected state.
        with patch.object(t.alarm.asyncio, "sleep", side_effect=backoff):
            c._alarm_stream_task = asyncio.create_task(t.alarm.listen(c))
            await asyncio.wait_for(sleeping.wait(), 1)
        self.addAsyncCleanup(c.async_stop_alarm_stream)
        device = "/ISAPI/System/deviceInfo"
        self.xml[device] = TimeoutError()
        with self.assertRaises(TimeoutError):
            await c.async_request_refresh()
        c.last_update_success = False
        c.async_update_listeners()
        self.xml[device] = t.DEVICE.replace("TEST", "OTHER")
        with self.assertRaises(t.m.UpdateFailed):
            await c.async_request_refresh()
        # Home Assistant skips another listener pass on consecutive failures.
        await asyncio.sleep(0)
        self.assertIsNone(await entity.stream_source())
        self.assertEqual((entity.stream is None, stream.stop.await_count), (True, 1))

    async def test_snapshot_mode_provides_a_still_without_webrtc(self):
        c, entity = self.c, self.entity
        c.snapshot_image = AsyncMock(return_value=b"jpeg")
        await entity.set_stream_mode("snapshot")
        self.assertEqual(await entity.async_camera_image(), b"jpeg")
        # With no provider and no stream, Core needs the camera's own image
        # path or a usable stream source to produce a still.
        self.assertFalse(entity.use_stream_for_stills and not entity.stream and not await entity.stream_source())

    async def test_disabled_native_samples_do_not_reappear(self):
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
            c.audio.set_enabled("1", False)
            chunks.put_nowait(b"\xff\x7f" * 1600)
            await asyncio.wait_for(queued.wait(), 1)
            c.audio.set_enabled("1", True)
            release.set()
            await asyncio.wait_for(consumed.wait(), 1)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertEqual((c.hass.bus.async_fire.call_count, c.audio.get_state("1")["clipping"]), (0, False))

    async def test_one_termination_failure_does_not_leave_video_running(self):
        c = self.c
        c.entry.data["recorder_serial"] = "TEST"
        await c.async_start_video_monitor("1", classifier_enabled=False)
        monitor = c.video._monitor_tasks["1"]
        await asyncio.sleep(0)
        # A previous unconfirmed child exit remains registered for retry.
        c.audio._native_processes["1"] = NS(returncode=None, terminate=Mock(), communicate=AsyncMock(),
                                           wait=AsyncMock(side_effect=TimeoutError()))
        self.xml["/ISAPI/System/deviceInfo"] = t.DEVICE.replace("TEST", "OTHER")
        try:
            with self.assertRaises((t.m.UpdateFailed, TimeoutError)):
                await c.async_request_refresh()
            self.assertTrue(c.recorder_mismatch)
            self.assertTrue(monitor.done())
        finally:
            c.audio._native_processes.pop("1", None)

    async def test_concurrent_video_restart_reports_running(self):
        c = self.c
        await c.async_start_video_monitor("1", classifier_enabled=False)
        await asyncio.sleep(0)
        stopping = asyncio.create_task(c.async_stop_video_monitor("1"))
        await asyncio.sleep(0)
        await c.async_start_video_monitor("1", classifier_enabled=False)
        await asyncio.wait_for(stopping, 1)
        await asyncio.sleep(0)
        self.assertFalse(c.video._monitor_tasks["1"].done())
        self.assertEqual(c.video.get_state("1")["loop_status"], "running")

    async def test_retry_after_interrupted_swap_and_partial_recovery(self):
        c = self.c
        await self.refresh(camera("OLD"))
        c.verify_ssl = True
        challenge = 'Digest realm="demo", nonce="n1", qop="auth", algorithm=MD5'
        c.digest = t.digest.DigestAuth("demo", "example")
        c.digest.parse(challenge)
        motion_writes = []

        async def delayed_challenge():
            await self.interrupted_swap()
            await self.refresh(camera(""))
            c.last_update_success = True
            return ""

        def request(method, url, **kwargs):
            move = "<focus>60</focus>" in kwargs["data"]
            first = move and not motion_writes
            if move:
                motion_writes.append(c.get_camera("1").get("serial_number"))
            response = MagicMock()
            response.__aenter__.return_value = NS(
                status=401 if first else 200,
                headers={"WWW-Authenticate": challenge.replace("n1", "n2")},
                text=delayed_challenge if first else AsyncMock(return_value="<ok/>"),
            )
            return response

        c.session = NS(request=request)
        try:
            await c.focus("1", duration=1)
        except t.m.UpdateFailed:
            pass
        self.assertEqual(motion_writes, ["OLD"])


if __name__ == "__main__":
    unittest.main()
