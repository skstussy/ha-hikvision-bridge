"""Offline acceptance checks from the post-polish review. Run from the backend root."""
import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

sys.path[:0] = [str(Path.cwd()), str(Path.cwd() / "tests")]
import test_integration as t  # noqa: E402


class Review113(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        f = t.IntegrationTests()
        await f.asyncSetUp()
        self.c, self.xml, self.camera = f.c, f.responses, f.entity
        self.addAsyncCleanup(self.c.audio.async_stop_all_native_streams)
        self.addAsyncCleanup(self.c.video.async_stop_all_monitors)
        self.service = t.ServiceBoundaryTests()
        await self.service.asyncSetUp()
        self.service.hass.data[t.m.DOMAIN] = {"A": self.c}
        self.addAsyncCleanup(self.service.manager.async_stop_all_monitors)

    async def test_video_off_releases_current_detection(self):
        c = self.c
        person = t.binary.HikvisionCameraVideoPersonDetectedBinary(c, "TEST", "1")
        await self.service.call("video_enable", entry_id="A")
        await self.service.call("video_enable_classifier", entry_id="A")
        c.video.update_detection_result(
            "1", label="person", confidence=0.99, detections=[{"label": "person"}], accepted=True
        )
        self.assertTrue(person.is_on and person.available)
        await self.service.call("video_disable", entry_id="A")
        self.assertFalse(person.available and person.is_on, "Person sensor still active after disable")

    async def test_playback_detaches_when_last_stream_disappears(self):
        self.c.entities = {"camera.demo": self.camera}
        self.camera.hass = NS(async_create_task=asyncio.create_task)
        await self.camera.start_playback("rtsp://demo.invalid/clip")
        stream = NS(source="rtsp://demo.invalid/clip", stop=AsyncMock(), update_source=Mock())
        self.camera.stream = stream
        self.xml["/ISAPI/Streaming/channels"] = "<StreamingChannelList/>"
        await self.c.async_request_refresh()
        self.assertFalse(self.camera.available)
        self.camera._update_stream_source()
        await asyncio.sleep(0)
        self.assertIsNone(self.camera.stream, "Unavailable camera retained its old playback worker")

    async def test_inconsistent_disk_reading_does_not_report_empty_disk(self):
        self.xml["/ISAPI/ContentMgmt/Storage"] = t.STORAGE.replace("500", "1500")
        await self.c.async_request_refresh()
        disk = self.c.data["storage"]
        self.assertIsNone(disk["used_capacity_mb"], "More free space than capacity became zero usage")

    async def test_delayed_lens_cleanup_does_not_target_replacement(self):
        c = self.c
        sent = []
        target = c.get_camera("1")
        revision = target["identity_revision"]

        async def put(path, body, **options):
            if options.get("control_target"):
                c._check_control_target(*options["control_target"])
            sent.append(target["identity_revision"])
            target["identity_revision"] = "replacement"

        c._send_put_xml = put
        try:
            await c.focus("1", duration=1)
        except t.m.UpdateFailed:
            pass
        self.assertEqual(sent, [revision], "Cleanup PUT crossed a camera revision")

    async def test_no_disabled_profile_is_selected_for_video(self):
        self.xml["/ISAPI/Streaming/channels"] = t.STREAMS.replace(
            "<id>101</id>", "<id>101</id><enabled>false</enabled>"
        )
        await self.c.async_request_refresh()
        self.assertEqual(self.c.get_active_stream("1")["id"], "102")

    async def test_motion_and_disk_state_cleared_on_recorder_mismatch(self):
        self.c._alarm_states.update(motion_1=True, disk_full=True)
        self.xml["/ISAPI/System/deviceInfo"] = t.DEVICE.replace("TEST", "OTHER")
        with self.assertRaises(t.m.UpdateFailed):
            await self.c.async_request_refresh()
        self.assertFalse(self.c.media_camera("1"))
        self.assertNotIn("motion_1", self.c._alarm_states)
        self.assertNotIn("disk_full", self.c._alarm_states)


if __name__ == "__main__":
    unittest.main()
