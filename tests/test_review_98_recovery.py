"""Recovery paths for camera revisions, alarm ordering, audio and capacity."""
import unittest
import xml.etree.ElementTree as ET
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import test_integration as t


class Recovery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fixture = t.IntegrationTests()
        await fixture.asyncSetUp()
        self.c, self.xml = fixture.c, fixture.responses
        self.addAsyncCleanup(self.c.audio.async_stop_all_native_streams)
        self.addAsyncCleanup(self.c.video.async_stop_all_monitors)
        self.svc = t.ServiceBoundaryTests()
        await self.svc.asyncSetUp()
        self.svc.hass.data[t.m.DOMAIN] = {"A": self.c}
        self.addAsyncCleanup(self.svc.manager.async_stop_all_monitors)

    async def test_stale_position_revision_rejected_before_control(self):
        self.c.return_to_center = AsyncMock()
        data = {"entry_id": "A", "state": {"tilt": -1}}
        with self.assertRaises(ValueError):
            await self.svc.call("ptz_return_to_center", **data, identity_revision="retired")
        self.c.return_to_center.assert_not_awaited()
        await self.svc.call("ptz_return_to_center", **data, identity_revision=self.c.get_camera("1")["identity_revision"])
        self.c.return_to_center.assert_awaited_once()

    async def test_positive_tilt_correction_uses_original_speed(self):
        c = self.c
        c._ensure_ptz_supported = AsyncMock(return_value=c.get_camera("1")["identity_revision"])
        c._send_put_xml_with_response = AsyncMock(return_value=("", {}))
        for speed in (1, 35):
            await self.svc.call("ptz_return_to_center", state={"tilt": -1}, speed=speed, duration=1, step_delay=50)
            xml = ET.fromstring(c._send_put_xml_with_response.await_args.args[1])
            self.assertEqual(xml.findtext("{*}tilt"), str(speed))

    async def test_input_survives_refresh_then_reconciles(self):
        c = self.c
        original = c._request_xml.side_effect
        c._alarm_states["stream_connected"] = True

        async def same_input(method, path, **kwargs):
            if path == "/ISAPI/ContentMgmt/Storage":
                t.alarm.apply_alert(c, ET.fromstring(
                    "<event><eventType>IO</eventType><inputIOPortID>2</inputIOPortID><eventState>active</eventState></event>"
                ))
            return await original(method, path, **kwargs)

        self.xml["/ISAPI/System/IO/inputs"] = "<ports/>"
        c._request_xml.side_effect = same_input
        await c.async_request_refresh()
        stream = t.binary.HikvisionNVRAlarmStreamBinary(c, c.entry, "TEST")
        self.assertEqual(stream.extra_state_attributes["alarm_input_ids"], ["2"])
        self.assertTrue(c._alarm_states["alarm_input_2"])
        c._request_xml.side_effect = original
        await c.async_request_refresh()
        self.assertNotIn("alarm_input_2", c._alarm_states)
        self.assertEqual(stream.extra_state_attributes["alarm_input_ids"], [])

    async def test_unknown_space_and_measured_zero_are_different(self):
        path = "/ISAPI/ContentMgmt/Storage"
        self.xml[path + "/hdd/capabilities"] = t.STORAGE
        self.xml[path] = t.STORAGE.replace("<freeSpace>500</freeSpace>", "")
        await self.c.async_request_refresh()
        self.assertIsNone(self.c.data["storage"]["used_capacity_mb"])
        self.xml[path] = t.STORAGE.replace(">500<", ">0<")
        await self.c.async_request_refresh()
        self.assertEqual(self.c.data["storage"]["free_capacity_mb"], 0)
        self.assertEqual(self.c.data["storage"]["used_capacity_mb"], 1000)

    async def test_multiple_disks_incomplete_totals(self):
        self.xml["/ISAPI/ContentMgmt/Storage"] = t.STORAGE.replace(
            "</Storage>", "<hdd><id>2</id><capacity>500</capacity></hdd></Storage>"
        )
        await self.c.async_request_refresh()
        data = self.c.data["storage"]
        self.assertEqual(data["total_capacity_mb"], 1500)
        self.assertIsNone(data["used_capacity_mb"])
        self.assertIsNone(data["free_capacity_mb"])

    async def test_one_shot_preserves_summary_and_normal_classifier_history(self):
        classifier = AsyncMock(return_value=None)
        self.c.audio_classifier = NS(classify_clip=classifier)
        for sample, enabled in ((12, False), (32767, True)):
            await self.svc.call("audio_ingest_samples", samples=[sample], classifier=enabled)
        self.assertEqual((await self.svc.call("audio_capture_clip"))["samples"], 2)
        await self.svc.call("audio_enable_classifier")
        await self.svc.call("audio_ingest_samples", samples=[2])
        await self.svc.call("audio_ingest_samples", samples=[32767])
        self.assertEqual(classifier.await_args.args[2], [[2 / 32768], [32767 / 32768]])
