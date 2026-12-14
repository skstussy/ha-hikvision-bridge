"""Recovery paths for the consolidated review. No physical devices are contacted."""

import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from urllib.parse import urlsplit

import test_integration as t

PROXY = "/ISAPI/ContentMgmt/InputProxy/channels"
STREAMS = "/ISAPI/Streaming/channels"
STORAGE = "/ISAPI/ContentMgmt/Storage"
DEVICE = "/ISAPI/System/deviceInfo"


class ConsolidatedRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fixture = t.IntegrationTests()
        await fixture.asyncSetUp()
        self.c, self.xml, self.entity = fixture.c, fixture.responses, fixture.entity
        self.addAsyncCleanup(self.c.audio.async_stop_all_native_streams)
        self.addAsyncCleanup(self.c.video.async_stop_all_monitors)

    async def test_cancel_control_after_auth_and_allow_recovery(self):
        c = self.c
        c.verify_ssl = True
        c.session = MagicMock()
        response = NS(status=200, headers={}, text=AsyncMock(return_value="<ok/>"))
        c.session.request.return_value.__aenter__.return_value = response

        async def auth(*args, **kwargs):
            c.last_update_success = False
            return "example"

        c.digest = NS(async_get_authorization=auth)
        with self.assertRaises(t.m.UpdateFailed):
            await c.goto_preset("1", 1)
        c.session.request.assert_not_called()
        c.last_update_success = True
        c.digest.async_get_authorization = AsyncMock(return_value="example")
        await c.goto_preset("1", 1)
        c.session.request.assert_called_once()

    async def test_offline_evidence_survives_incomplete_poll(self):
        c = self.c
        c._send_put_xml = AsyncMock()
        status = "<InputProxyChannelStatus><id>1</id><online>false</online></InputProxyChannelStatus>"
        self.xml[PROXY + "/status"] = status
        self.xml[STREAMS] = TimeoutError()
        with self.assertRaises(TimeoutError):
            await c.async_request_refresh()
        self.xml[STREAMS] = t.STREAMS
        self.xml[PROXY + "/status"] = TimeoutError()
        await c.async_request_refresh()
        with self.assertRaises(t.m.UpdateFailed):
            await c.iris("1", duration=1)
        c._send_put_xml.assert_not_awaited()
        self.xml[PROXY + "/status"] = status.replace("false", "true")
        await c.async_request_refresh()
        await c.iris("1", duration=1)
        self.assertEqual(c._send_put_xml.await_count, 2)

    async def test_legacy_registry_identity_survives_missing_and_changed_serial(self):
        c = self.c
        c.entry.data = {"host": "demo.invalid"}
        with self.assertRaises(t.m.UpdateFailed):
            c.prepare_legacy_entry([])
        parent = NS(serial_number="TEST", via_device_id=None, identifiers={(t.m.DOMAIN, "TEST")})
        c.prepare_legacy_entry([parent])
        self.xml[DEVICE] = "<DeviceInfo/>"
        with self.assertRaises(t.m.UpdateFailed):
            await c.async_request_refresh()
        self.assertIsNone(await self.entity.stream_source())
        self.xml[DEVICE] = t.DEVICE
        await c.async_request_refresh()
        self.assertTrue(await self.entity.stream_source())
        self.xml[DEVICE] = t.DEVICE.replace("TEST", "OTHER")
        with self.assertRaises(t.m.UpdateFailed):
            await c.async_request_refresh()
        self.assertIsNone(await self.entity.stream_source())

    async def test_same_host_reconfiguration_needs_confirmation(self):
        flow = t.flow.HikvisionFlow()
        config = NS(async_update_entry=Mock(), async_reload=AsyncMock())
        flow.hass = NS(data={}, config_entries=config)
        data = t.flow._build_connection_schema()({"host": "[2001:db8::1]"})
        entry = NS(entry_id="A", data=dict(data, host="2001:0db8:0:0:0:0:0:1"), options={})
        flow._get_reconfigure_entry = lambda: entry
        flow._async_current_entries = lambda: [entry]
        flow.async_abort = lambda reason: reason
        flow.async_show_form = lambda **kwargs: kwargs
        flow._registered_serial = Mock(return_value=None)
        flow._test_connection = AsyncMock(return_value="TEST")
        form = await flow.async_step_reconfigure(data)
        self.assertEqual(form["errors"]["base"], "identity_unverified")
        flow._test_connection.assert_awaited_once()
        config.async_update_entry.assert_not_called()
        result = await flow.async_step_reconfigure(dict(data, recorder_serial="TEST"))
        self.assertEqual(result, "reconfigure_successful")
        self.assertEqual(config.async_update_entry.call_args.kwargs["data"]["recorder_serial"], "TEST")

    async def test_audio_profile_changes_during_shutdown(self):
        c = self.c
        c.audio.set_enabled("1", False)
        c.audio.set_classifier_enabled("1", False)

        async def changed(cam):
            disabled = "<Audio><enabled>false</enabled></Audio>"
            self.xml[STREAMS] = t.STREAMS.replace("<id>102</id>", "<id>102</id>" + disabled)
            await c.async_request_refresh()

        with (
            patch.object(c.audio, "_stop_locked", side_effect=changed),
            patch.object(c.audio, "_start_locked", new_callable=AsyncMock) as start,
        ):
            with self.assertRaises(t.m.UpdateFailed):
                await c.async_start_native_audio_stream("1", profile="sub")
            start.assert_not_awaited()
        state = c.audio.get_state("1")
        self.assertFalse(state["enabled"] or state["classifier_enabled"])

    async def test_fresh_audio_can_trigger_again_without_replaying_old_sample(self):
        c = self.c
        c.audio.set_enabled("1", True)
        c.audio.set_classifier_enabled("1", True)
        c.audio.set_thresholds("1", classifier_min_interval_seconds=0, classifier_rearm_seconds=0)
        c.audio_classifier = NS(classify_clip=AsyncMock(return_value={"label": "impact", "confidence": 0.99}))
        sensor = t.binary.HikvisionCameraAudioImpactDetectedBinary(c, "TEST", "1")
        await c.async_ingest_audio_samples("1", [0.99] * 50)
        self.assertTrue(sensor.is_on)
        c.audio.set_enabled("1", False)
        c.audio.set_enabled("1", True)
        self.assertFalse(sensor.is_on)
        self.assertEqual(c.audio.get_classifier_clip("1"), [])
        self.assertEqual(c.audio.get_state("1")["classifier_label"], "impact")
        await c.async_ingest_audio_samples("1", [0.99] * 50)
        self.assertTrue(sensor.is_on)

    async def test_newer_result_supersedes_inference_already_running(self):
        c = self.c
        c.video.set_enabled("1", True)
        c.video.set_classifier_enabled("1", True)
        started, release = asyncio.Event(), asyncio.Event()

        async def predict(hass, channel, frame, **kwargs):
            if frame == b"first":
                started.set()
                await release.wait()
                return {"label": "person", "confidence": 0.99}
            return {"label": "car", "confidence": 0.99}

        c.video_classifier = NS(classify_image=predict)
        pending = asyncio.create_task(c.async_analyze_video_snapshot("1", b"first"))
        await asyncio.wait_for(started.wait(), 1)
        await c.async_analyze_video_snapshot("1", b"second")
        release.set()
        await asyncio.wait_for(pending, 1)
        self.assertEqual(c.video.get_state("1")["top_label"], "car")
        c.hass.bus.async_fire.assert_called_once()

    async def test_capability_failure_is_not_a_live_failure(self):
        c = self.c
        self.xml[STORAGE] = TimeoutError()
        self.xml[STORAGE + "/hdd/capabilities"] = t.STORAGE.replace(">ok<", ">failed<")
        await c.async_request_refresh()
        self.assertEqual(c.data["storage"]["failed_disks"], 0)
        self.assertEqual(c.data["storage"]["storage_health"], "unknown")
        self.xml[STORAGE] = t.STORAGE
        await c.async_request_refresh()
        self.assertEqual(c.data["storage"]["storage_health"], "ok")
        self.assertTrue(c.data["storage"]["playback_supported"])

    async def test_bare_ipv6_across_sources(self):
        c = self.c
        c.host = "2001:db8::2"
        await c.async_request_refresh()
        c.audio.async_start_native_stream = AsyncMock()
        await c.async_start_native_audio_stream("1")
        self.xml["/ISAPI/ContentMgmt/search"] = t.CLIP.format(hour="12", status="OK")
        clip = await c.async_playback_seek("1", "2026-04-01T12:01:00Z")
        for url in (
            c.url(DEVICE),
            await self.entity.stream_source(),
            c.get_camera("1")["rtsp_direct_url"],
            c.audio.async_start_native_stream.await_args.kwargs["stream_url"],
            clip["playback_uri"],
        ):
            self.assertEqual(urlsplit(url).hostname, c.host)
