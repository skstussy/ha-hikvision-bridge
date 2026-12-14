"""Supplementary offline checks for the consolidated review. Run from the repo root."""
import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, Mock, patch

sys.path[:0] = [str(Path.cwd()), str(Path.cwd() / "tests")]
import test_integration as t  # noqa: E402

PROXY = "/ISAPI/ContentMgmt/InputProxy/channels"
STORAGE = "/ISAPI/ContentMgmt/Storage"
DEVICE = "/ISAPI/System/deviceInfo"
CHALLENGE = 'Digest realm="demo", nonce="n1", qop="auth", algorithm=MD5'


def proxy(fields):
    return t.PROXY.replace("</id>", "</id>" + fields)


class ConsolidatedChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fixture = t.IntegrationTests()
        await fixture.asyncSetUp()
        self.c, self.xml, self.entity = fixture.c, fixture.responses, fixture.entity
        self.addAsyncCleanup(self.c.audio.async_stop_all_native_streams)
        self.addAsyncCleanup(self.c.video.async_stop_all_monitors)

    async def test_control_retry_after_replacement(self):
        c = self.c
        self.xml[PROXY] = proxy("<serialNumber>OLD</serialNumber>")
        await c.async_request_refresh()
        c.verify_ssl = True
        c.digest = t.digest.DigestAuth("demo", "example")
        c.digest.parse(CHALLENGE)
        sent = []

        async def changed():
            self.xml[PROXY] = proxy("<serialNumber>NEW</serialNumber>")
            await c.async_request_refresh()
            return ""

        def request(method, url, **kwargs):
            sent.append((c.get_camera("1").get("serial_number"), kwargs["data"]))
            context = MagicMock()
            context.__aenter__.return_value = NS(
                status=401 if len(sent) == 1 else 200,
                headers={"WWW-Authenticate": CHALLENGE.replace("n1", "n2")},
                text=changed if len(sent) == 1 else AsyncMock(return_value="<ok/>"),
            )
            return context

        c.session = NS(request=request)
        try:
            await c.focus("1", duration=1)
        except t.m.UpdateFailed:
            pass
        self.assertEqual(c.get_camera("1")["serial_number"], "NEW")
        self.assertEqual([s for s, body in sent if "<focus>60</focus>" in body], ["OLD"])

    async def check_metadata(self, initial, later):
        c = self.c
        self.xml[PROXY] = proxy(initial)
        await c.async_request_refresh()
        await c.async_start_video_monitor("1", classifier_enabled=False)
        task = c.video._monitor_tasks["1"]
        self.xml[PROXY] = proxy(later)
        await c.async_request_refresh()
        await c.async_request_refresh()
        self.assertEqual((self.entity.available, task.done()), (True, False))

    async def test_port_then_first_address(self):
        await self.check_metadata("<srcInputPort>1</srcInputPort>",
                                  "<srcInputPort>1</srcInputPort><ipAddress>192.0.2.1</ipAddress>")

    async def test_same_ipv6_address(self):
        await self.check_metadata("<ipAddress>2001:0db8:0:0:0:0:0:1</ipAddress>",
                                  "<ipAddress>2001:db8::1</ipAddress>")

    async def test_capabilities_without_live_status(self):
        c = self.c
        self.xml[STORAGE] = TimeoutError()
        self.xml[STORAGE + "/hdd/capabilities"] = t.STORAGE
        await c.async_request_refresh()
        disk = t.sensor.HikvisionNVRHDDSensor(c, c.entry, "TEST", "1")
        info = c.data["storage"]
        self.assertEqual((disk.native_value if disk.available else "unknown",
                          info["healthy_disks"], info["playback_supported"]), ("unknown", 0, False))

    async def test_re_enable_audio_without_new_samples(self):
        c = self.c
        c.audio.set_enabled("1", True)
        c.audio.set_classifier_enabled("1", True)
        c.audio_classifier = NS(classify_clip=AsyncMock(return_value={"label": "impact", "confidence": 0.99}))
        await c.async_ingest_audio_samples("1", [0.99] * 50)
        sensor = t.binary.HikvisionCameraAudioImpactDetectedBinary(c, "TEST", "1")
        seen = [sensor.is_on]
        c.audio.set_enabled("1", False)
        seen.append(sensor.is_on)
        c.audio.set_enabled("1", True)
        seen.append(sensor.is_on)
        self.assertEqual(seen, [True, False, False])

    async def test_eof_releases_signal(self):
        c = self.c
        proc = NS(stdout=NS(read=AsyncMock(side_effect=[b"\xff\x7f" * 1600, b""])),
                  stderr=None, returncode=0, terminate=Mock(), wait=AsyncMock(), communicate=AsyncMock())
        with patch.object(asyncio, "create_subprocess_exec", return_value=proc):
            await c.async_start_native_audio_stream("1", enable_classifier=False)
            await asyncio.wait_for(c.audio._native_tasks["1"], 2)
        state = c.audio.get_state("1")
        self.assertFalse(state["native_stream_enabled"])
        self.assertEqual(state["native_stream_frames"], 1)
        self.assertFalse(t.binary.HikvisionCameraAudioClippingBinary(c, "TEST", "1").is_on)

    async def test_audio_profile_while_waiting(self):
        c = self.c
        lock = c.audio._locks.setdefault("1", asyncio.Lock())
        with patch.object(c.audio, "_start_locked", new_callable=AsyncMock) as start:
            async with lock:
                pending = asyncio.create_task(c.async_start_native_audio_stream("1", profile="sub"))
                await asyncio.sleep(0)
                self.assertFalse(pending.done())
                self.xml["/ISAPI/Streaming/channels"] = t.STREAMS.replace(
                    "<id>102</id>", "<id>102</id><Audio><enabled>false</enabled></Audio>"
                )
                await c.async_request_refresh()
            try:
                await pending
            except t.m.UpdateFailed:
                pass
            self.assertEqual(start.await_count, 0)

    async def test_late_frame_after_new_clear(self):
        c = self.c
        c.video.set_enabled("1", True)
        c.video.set_classifier_enabled("1", True)
        entered, release = asyncio.Event(), asyncio.Event()

        async def old_frame(*args):
            entered.set()
            await release.wait()
            return b"older"

        async def predict(hass, channel, frame, **kwargs):
            if frame == b"older":
                return {"label": "person", "confidence": 0.99, "detections": [{"label": "person"}]}
            return {"label": None, "confidence": 0.0, "detections": []}

        c.snapshot_image = old_frame
        c.video_classifier = NS(classify_image=predict)
        monitor = asyncio.create_task(c.async_run_video_detection_cycle("1", motion_active=True))
        await asyncio.wait_for(entered.wait(), 1)
        await c.async_analyze_video_snapshot("1", b"newer", source="service_snapshot")
        release.set()
        await asyncio.wait_for(monitor, 1)
        self.assertEqual((c.video.get_state("1")["top_label"], c.hass.bus.async_fire.call_count), (None, 0))

    async def test_legacy_without_serial_then_two_recorders(self):
        c = self.c
        c.entry.data = {"host": "demo.invalid"}
        self.xml[DEVICE] = "<DeviceInfo><deviceName>Legacy</deviceName></DeviceInfo>"
        c.async_config_entry_first_refresh = c.async_request_refresh
        c.async_start_alarm_stream = AsyncMock()
        c.hass.config_entries = NS(async_update_entry=Mock(), async_forward_entry_setups=AsyncMock())
        c.hass.data = {}
        services = t.release.services
        registry = NS(async_get=Mock(), async_entries_for_config_entry=Mock(return_value=[]))
        with (
            patch.object(services, "HikvisionCoordinator", return_value=c),
            patch.object(services, "dr", registry),
            patch.object(services, "_create_parent_dvr_device", Mock()),
            patch.object(services, "_async_register_services", AsyncMock()),
            patch.object(services, "_register_stream_service", AsyncMock()),
        ):
            try:
                await services.async_setup_entry(c.hass, c.entry)
                self.xml[DEVICE] = t.DEVICE
                await c.async_request_refresh()
                self.xml[DEVICE] = t.DEVICE.replace("TEST", "OTHER")
                await c.async_request_refresh()
            except t.m.UpdateFailed:
                return
        self.assertNotEqual(c.data["nvr"]["serial_number"], "OTHER")

    async def test_control_after_offline_evidence(self):
        c = self.c
        self.xml[PROXY + "/status"] = (
            "<list><InputProxyChannelStatus><id>1</id><online>false</online></InputProxyChannelStatus></list>"
        )
        read = c._request_xml
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow_storage(method, path, **kwargs):
            if path == STORAGE:
                entered.set()
                await release.wait()
            return await read(method, path, **kwargs)

        c._request_xml = slow_storage
        c._send_put_xml = AsyncMock()
        poll = asyncio.create_task(c.async_request_refresh())
        await asyncio.wait_for(entered.wait(), 1)
        try:
            await c.focus("1", duration=1)
        except t.m.UpdateFailed:
            pass
        finally:
            release.set()
            await asyncio.wait_for(poll, 1)
        self.assertIs(c.get_camera("1")["online"], False)
        self.assertFalse(any("<focus>60</focus>" in call.args[1] for call in c._send_put_xml.await_args_list))

    async def test_score_on_unconfirmed_camera(self):
        c = self.c
        self.xml[PROXY] = proxy("<ipAddress>192.0.2.1</ipAddress><serialNumber>A</serialNumber>")
        await c.async_request_refresh()
        c.audio.set_enabled("1", True)
        await c.async_ingest_audio_samples("1", [0.99] * 50)
        score = t.sensor.HikvisionCameraAudioAnomalySensor(c, "TEST", "1")
        self.assertGreater(score.native_value, 1)
        self.xml[PROXY] = proxy("<ipAddress>192.0.2.2</ipAddress>")
        await c.async_request_refresh()
        self.assertIn(score.native_value if score.available else None, (None, 0))

    async def test_ipv6_playback_authority(self):
        from urllib.parse import urlsplit

        c = self.c
        c.host = "[2001:db8::1]"
        await c.async_request_refresh()
        self.assertEqual(urlsplit(c.url(DEVICE)).hostname, "2001:db8::1")
        self.assertEqual(urlsplit(await self.entity.stream_source()).hostname, "2001:db8::1")
        self.xml["/ISAPI/ContentMgmt/search"] = t.CLIP.format(hour="12", status="OK")
        try:
            result = await c.async_playback_seek("1", "2026-04-01T12:01:00Z")
            host = urlsplit(result["playback_uri"]).hostname
        except ValueError as exc:
            self.fail(f"Malformed playback authority: {exc}")
        self.assertEqual(host, "2001:db8::1")


if __name__ == "__main__":
    unittest.main()
