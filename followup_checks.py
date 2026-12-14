"""Follow-up review. Offline tests of additional edge cases. Run from the project root."""

import asyncio
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent / "tests"))
import test_integration as t  # noqa: E402

PROXY = "/ISAPI/ContentMgmt/InputProxy/channels"
STREAMS = "/ISAPI/Streaming/channels"
DISKS = "/ISAPI/ContentMgmt/Storage"


def camera(serial="", ip="192.0.2.1"):
    return t.PROXY.replace(
        "<id>1</id>", f"<id>1</id><serialNumber>{serial}</serialNumber><ipAddress>{ip}</ipAddress>"
    )


class Followup(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = t.IntegrationTests()
        await self.fixture.asyncSetUp()
        self.c = self.fixture.c
        self.xml = self.fixture.responses
        self.addAsyncCleanup(self.c.audio.async_stop_all_native_streams)
        self.addAsyncCleanup(self.c.video.async_stop_all_monitors)

    async def test_first_serial_is_enrichment(self):
        c = self.c
        self.xml[PROXY] = camera()
        await c.async_request_refresh()
        c.audio.set_enabled("1", True)
        c.video.set_options("1", object_threshold=0.91)
        await c.async_start_video_monitor("1", classifier_enabled=False)
        task = c.video._monitor_tasks["1"]
        self.xml[PROXY] = camera("FIRST")
        await c.async_request_refresh()
        self.assertEqual(
            (
                task.done(),
                (c.audio.get_state("1") or {}).get("enabled"),
                c.video.get_config("1")["object_threshold"],
            ),
            (False, True, 0.91),
        )

    async def test_motion_not_inherited_when_ip_changes_without_serial(self):
        c = self.c
        self.xml[PROXY] = camera("A")
        await c.async_request_refresh()
        c._alarm_states.update(stream_connected=True)
        t.alarm.apply_alert(
            c,
            ET.fromstring(
                "<e><eventType>VMD</eventType><channelID>1</channelID><eventState>active</eventState></e>"
            ),
        )
        motion = t.binary.HikvisionCameraMotionBinary(c, "TEST", "1")
        self.assertTrue(motion.available and motion.is_on)
        self.xml[PROXY] = camera("", "192.0.2.2")
        await c.async_request_refresh()
        cam = c.get_camera("1")
        self.assertEqual(cam["ip_address"], "192.0.2.2")
        self.assertFalse(
            motion.available and motion.is_on,
            f"active motion carried to {cam['ip_address']} with serial {cam['serial_number']}",
        )

    async def test_queued_control_cannot_follow_replacement(self):
        c = self.c
        self.xml[PROXY] = camera("OLD")
        await c.async_request_refresh()
        lock = c._control_locks["1"] = asyncio.Lock()
        c._send_put_xml = AsyncMock()
        async with lock:
            pending = asyncio.create_task(c.focus("1", duration=1))
            await asyncio.sleep(0)
            self.assertFalse(pending.done())
            self.xml[PROXY] = camera("NEW", "192.0.2.2")
            await c.async_request_refresh()
            self.assertEqual(c.get_camera("1")["serial_number"], "NEW")
        await asyncio.gather(pending, return_exceptions=True)
        self.assertEqual(c._send_put_xml.await_count, 0)

    async def test_no_new_audio_capture_after_recorder_mismatch(self):
        c = self.c
        c.entry.data["recorder_serial"] = "TEST"
        self.xml["/ISAPI/System/deviceInfo"] = "<DeviceInfo><serialNumber>OTHER</serialNumber></DeviceInfo>"
        with self.assertRaises(t.m.UpdateFailed):
            await c.async_request_refresh()
        c.last_update_success = False  # emulate HA's failed refresh retaining the previous data
        c.audio.async_start_native_stream = AsyncMock()
        try:
            await c.async_start_native_audio_stream("1")
        except t.m.UpdateFailed:
            pass
        self.assertEqual(c.audio.async_start_native_stream.await_count, 0)

    async def test_no_event_after_recorder_mismatch(self):
        c = self.c
        c.video.set_enabled("1", True)
        c.video.set_classifier_enabled("1", True)
        c.snapshot_image = AsyncMock(return_value=b"mock")
        c.video_classifier = NS(
            classify_image=AsyncMock(return_value={"label": "person", "confidence": 0.99})
        )
        c.entry.data["recorder_serial"] = "TEST"
        self.xml["/ISAPI/System/deviceInfo"] = "<DeviceInfo><serialNumber>OTHER</serialNumber></DeviceInfo>"
        with self.assertRaises(t.m.UpdateFailed):
            await c.async_request_refresh()
        c.last_update_success = False
        await c.async_run_video_detection_cycle("1")
        self.assertEqual((c.snapshot_image.await_count, c.hass.bus.async_fire.call_count), (0, 0))

    async def test_new_threshold_invalidates_pending_prediction(self):
        c = self.c
        c.video.set_enabled("1", True)
        c.video.set_classifier_enabled("1", True)
        c.video.set_options("1", object_threshold=0.4)

        async def infer(*args, **kwargs):
            c.video.set_options("1", object_threshold=0.95)
            return {"label": "person", "confidence": 0.6}

        c.video_classifier = NS(classify_image=infer)
        await c.async_analyze_video_snapshot("1", b"image")
        self.assertEqual(c.hass.bus.async_fire.call_count, 0)

    async def test_playback_window_survives_wire_format(self):
        c = self.c
        clip = ET.fromstring(t.CLIP.format(status="OK", hour="12").replace("12:30:00Z", "12:30:00.900Z"))
        c._request_xml = AsyncMock(return_value=clip)
        try:
            res = await c.async_playback_seek("1", "2026-04-01T12:30:00.100Z")
        except t.m.UpdateFailed:
            return
        if not res.get("playback_uri"):
            return
        params = parse_qs(urlsplit(res["playback_uri"]).query)
        self.assertLess(params["starttime"][0], params["endtime"][0])

    async def test_disk_unknown_not_reported_as_ok(self):
        c = self.c
        self.xml[DISKS] = TimeoutError()
        await c.async_request_refresh()
        disk = t.sensor.HikvisionNVRHDDSensor(c, c.entry, "TEST", "1")
        storage = t.sensor.HikvisionNVRStorageInfoSensor(c, c.entry, "TEST")
        self.assertEqual(disk.native_value, "unknown")
        self.assertNotEqual(storage.extra_state_attributes["storage_health"], "ok")

    async def test_explicitly_disabled_audio_profile_rejected(self):
        c = self.c
        self.xml[STREAMS] = t.STREAMS.replace(
            "<id>102</id>",
            "<id>102</id><Video><enabled>true</enabled></Video><Audio><enabled>false</enabled></Audio>",
        )
        await c.async_request_refresh()
        c.audio.async_start_native_stream = AsyncMock()
        try:
            await c.async_start_native_audio_stream("1", profile="sub")
        except t.m.UpdateFailed:
            pass
        self.assertEqual(c.audio.async_start_native_stream.await_count, 0)

    async def test_first_refresh_validates_legacy_recorder_before_pinning(self):
        c = self.c
        c.entry.data = {"host": "demo.invalid"}
        self.xml["/ISAPI/System/deviceInfo"] = "<DeviceInfo><serialNumber>OTHER</serialNumber></DeviceInfo>"
        c.async_config_entry_first_refresh = c.async_request_refresh
        c.async_start_alarm_stream = AsyncMock()
        c.hass.config_entries = NS(async_update_entry=Mock(), async_forward_entry_setups=AsyncMock())
        c.hass.data = {}
        services = t.release.services
        registry = NS(
            async_get=Mock(),
            async_entries_for_config_entry=Mock(
                return_value=[
                    NS(serial_number="ORIGINAL", via_device_id=None, identifiers={(t.m.DOMAIN, "ORIGINAL")})
                ]
            ),
        )
        with (
            patch.object(services, "HikvisionCoordinator", return_value=c),
            patch.object(services, "dr", registry),
            patch.object(t.flow, "dr", registry, create=True),
            patch.object(services, "_async_register_services", AsyncMock()),
            patch.object(services, "_register_stream_service", AsyncMock()),
        ):
            try:
                await services.async_setup_entry(c.hass, c.entry)
            except t.m.UpdateFailed:
                pass
        for update in c.hass.config_entries.async_update_entry.call_args_list:
            self.assertNotEqual(update.kwargs.get("data", {}).get("recorder_serial"), "OTHER")
        c.async_start_alarm_stream.assert_not_awaited()

    async def test_custom_label_fits_all_video_states(self):
        c = self.c
        c.video.set_enabled("1", True)
        c.video.set_classifier_enabled("1", True)
        c.video.set_options("1", target_labels=[])
        label = "x" * 260
        c.video_classifier = NS(
            classify_image=AsyncMock(
                return_value={"label": label, "confidence": 0.99, "detections": [{"label": label}]}
            )
        )
        await c.async_analyze_video_snapshot("1", b"image")
        types = (
            t.sensor.HikvisionCameraVideoClassifierLabelSensor,
            t.sensor.HikvisionCameraVideoLastEventSensor,
            t.sensor.HikvisionCameraVideoDetectedObjectsSensor,
        )
        lengths = [len(cls(c, "TEST", "1").native_value) for cls in types]
        self.assertTrue(all(length <= 255 for length in lengths), lengths)

    async def test_audio_alert_not_active_when_disabled(self):
        c = self.c
        c.audio.set_enabled("1", True)
        sensor = t.binary.HikvisionCameraAudioClippingBinary(c, "TEST", "1")
        await c.async_ingest_audio_samples("1", [1.0] * 100)
        self.assertTrue(sensor.available and sensor.is_on)
        c.audio.set_enabled("1", False)
        self.assertFalse(sensor.available and sensor.is_on)

    async def test_optional_status_outage_does_not_reenable_offline_control(self):
        c = self.c
        status = PROXY + "/status"
        self.xml[PROXY] = t.PROXY.replace("<online>true</online>", "")
        self.xml[status] = (
            "<list><InputProxyChannelStatus><id>1</id><online>false</online></InputProxyChannelStatus></list>"
        )
        await c.async_request_refresh()
        self.assertIs(c.get_camera("1")["online"], False)
        self.xml[status] = t.m.HikvisionEndpointError(method="GET", path=status, status=500)
        try:
            await c.async_request_refresh()
        except t.m.UpdateFailed:
            c.last_update_success = False

        c._send_put_xml = AsyncMock()
        try:
            await c.focus("1", duration=1)
        except t.m.UpdateFailed:
            pass
        self.assertEqual(c._send_put_xml.await_count, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
