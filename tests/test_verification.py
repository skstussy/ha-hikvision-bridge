"""Offline regression coverage for the additional verification findings."""

import asyncio
import unittest
import xml.etree.ElementTree as ET
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import test_integration as t

PROXY = "/ISAPI/ContentMgmt/InputProxy/channels"
STREAMS = "/ISAPI/Streaming/channels"
INPUTS = "/ISAPI/System/IO/inputs"


class VerificationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = t.IntegrationTests()
        await self.fixture.asyncSetUp()
        self.c = self.fixture.c
        self.xml = self.fixture.responses
        self.addAsyncCleanup(self.c.video.async_stop_all_monitors)
        self.addAsyncCleanup(self.c.audio.async_stop_all_native_streams)

    async def test_playback_request_and_response_tracks(self):
        c = self.c
        c.data["cameras"] = [{"id": channel} for channel in ("1", "99", "100", "101")]
        for channel in ("1", "99", "100", "101"):
            expected = channel + "01"
            root = ET.Element("matches")
            for track, path in [
                ("201", "demo.invalid/clip"),
                (expected, "demo.invalid:bad/clip"),
                (expected, "demo.invalid/Streaming/tracks/201"),
                (expected, "demo.invalid/clip?trackID=201"),
                (expected, f"demo.invalid/Streaming/tracks/{expected}"),
            ]:
                item = ET.fromstring(t.CLIP.format(status="OK", hour="12"))[1]
                ET.SubElement(item, "trackID").text = track
                item.find("playbackURI").text = "rtsp://" + path
                root.append(item)
            c._request_xml = AsyncMock(return_value=root)
            result = await c.async_playback_seek(channel, "2026-04-01T12:05:00Z")
            body = ET.fromstring(c._request_xml.call_args.kwargs["body"])
            self.assertEqual(body.findtext(".//{*}trackID"), expected)
            self.assertIn(f"/tracks/{expected}?", result["playback_uri"])
            self.assertEqual(c._request_xml.await_count, 1)

    async def test_namespaced_enable_flags(self):
        for body, expected in (
            ("<Audio><enabled>false</enabled></Audio><Video/>", True),
            ("<enabled>false</enabled><Video><enabled>true</enabled></Video>", False),
            ("<enabled>true</enabled><Video><enabled>false</enabled></Video>", False),
        ):
            xml = ET.fromstring(f'<StreamingChannel xmlns="urn:test"><id>101</id>{body}</StreamingChannel>')
            self.assertEqual(t.h.parse_streaming_channels(xml)["1"][0]["video_enabled"], expected)

    async def test_optional_failure_retries_and_auth_is_fatal(self):
        c = self.c
        self.xml[INPUTS] = TimeoutError()
        await c.async_request_refresh()
        self.assertTrue(c.get_camera("1"))
        self.assertFalse(c.data["alarm_inventory_available"])
        self.xml[INPUTS] = "<ports><IOInputPort><id>4</id></IOInputPort></ports>"
        await c.async_request_refresh()
        self.assertTrue(c.data["alarm_inventory_available"])
        self.assertEqual(c.data["alarm_inputs"][0]["id"], "4")
        for code in (401, 403):
            self.xml[INPUTS] = t.m.HikvisionEndpointError(method="GET", path=INPUTS, status=code)
            with self.assertRaises(t.m.HikvisionEndpointError):
                await c.async_request_refresh()

    async def test_removed_monitor_stops_and_cleanup_still_resolves(self):
        c = self.c
        c.snapshot_image = AsyncMock(return_value=None)
        await c.async_start_video_monitor("1")
        task = c.video._monitor_tasks["1"]
        await asyncio.sleep(0)
        self.xml[PROXY] = self.xml[STREAMS] = "<channels/>"
        await c.async_request_refresh()
        self.assertTrue(task.done())
        self.assertIsNone(c.video.get_state("1"))
        self.assertIsNone(await t.m.HikvisionCoordinator.snapshot_image(c, "1"))
        services = t.ServiceBoundaryTests()
        await services.asyncSetUp()
        services.hass.data[t.m.DOMAIN] = {"A": c}
        await services.call("video_stop_monitor", entry_id="A")
        await services.call("audio_stop_stream", entry_id="A")
        with self.assertRaises(ValueError):
            await services.call("video_start_monitor", entry_id="A")
        with self.assertRaises(ValueError):
            await services.call("video_stop_monitor", entry_id="B")

    async def test_audio_result_after_replacement_is_ignored(self):
        c = self.c
        c.audio.set_enabled("1", True)
        c.audio.set_classifier_enabled("1", True)

        async def replace_camera(*args, **kwargs):
            self.xml[PROXY] = t.PROXY.replace("<id>1</id>", "<id>1</id><serialNumber>NEW</serialNumber>")
            await c.async_request_refresh()
            c.audio.set_enabled("1", True)
            c.audio.set_classifier_enabled("1", True)
            return {"label": "impact", "confidence": 0.99}

        c.audio_classifier = NS(classify_clip=AsyncMock(side_effect=replace_camera))
        await c.async_ingest_audio_samples("1", [0.99] * 50)
        c.audio_classifier.classify_clip.assert_awaited_once()
        c.hass.bus.async_fire.assert_not_called()
        self.assertEqual(c.audio.get_classifier_clip("1"), [])

    async def test_alarm_edges_without_classifier(self):
        c = self.c
        c.audio.set_enabled("1", True)
        keys = ("clipping", "abnormal", "voice_detected", "silence")
        seen = []
        c.async_update_listeners = lambda: seen.append(tuple(c.audio.get_state("1")[k] for k in keys))
        for samples in ([0.0] * 50, [1.0, 0.0] * 25, [0.0] * 50):
            await c.async_ingest_audio_samples("1", samples)
        self.assertEqual(
            seen, [(False, False, False, True), (True, True, True, False), (False, False, False, True)]
        )

    async def test_short_motion_pulse_wakes_idle_monitor(self):
        c = self.c
        observed = asyncio.Queue()

        async def observe(cam, *, motion_active):
            observed.put_nowait(motion_active)

        c.async_run_video_detection_cycle = observe
        await c.async_start_video_monitor("1", idle_interval_seconds=60)
        self.assertFalse(await asyncio.wait_for(observed.get(), 1))
        for state in ("active", "inactive"):
            t.alarm.apply_alert(
                c,
                ET.fromstring(
                    f"<event><channelID>1</channelID><eventType>VMD</eventType><eventState>{state}</eventState></event>"
                ),
            )
        self.assertTrue(await asyncio.wait_for(observed.get(), 1))

    async def test_snapshot_mode_invalidates_seek_and_stops_preload(self):
        entity = self.fixture.entity
        settings = NS(preload_stream=True)
        stream = NS(dynamic_stream_settings=settings, stop=AsyncMock())
        entity.stream = stream
        first = entity.begin_seek()
        second = entity.begin_seek()
        self.assertFalse(entity.seek_is_current(first))
        await entity.set_stream_mode("snapshot")
        self.assertFalse(entity.seek_is_current(second))
        self.assertFalse(settings.preload_stream)
        stream.stop.assert_awaited_once()
        self.assertIsNone(entity.stream)

    async def test_stop_during_ffmpeg_cleanup_waits_for_exit(self):
        c = self.c
        started, release = asyncio.Event(), asyncio.Event()

        async def communicate():
            started.set()
            await release.wait()

        proc = NS(
            stdout=NS(read=AsyncMock(return_value=b"")),
            stderr=None,
            returncode=None,
            terminate=Mock(),
            wait=AsyncMock(),
            communicate=communicate,
        )
        with patch.object(asyncio, "create_subprocess_exec", return_value=proc):
            await c.async_start_native_audio_stream("1")
            await asyncio.wait_for(started.wait(), 1)
            stop = asyncio.create_task(c.async_stop_native_audio_stream("1"))
            await asyncio.sleep(0)
            self.assertIn("1", c.audio._native_processes)
            release.set()
            await asyncio.wait_for(stop, 1)
        proc.wait.assert_awaited_once()
        self.assertFalse(c.audio._native_processes)

    async def test_failed_poll_and_offline_block_controls(self):
        c = self.c
        c._send_put_xml = AsyncMock()
        for success, online in ((True, False), (False, True)):
            c.last_update_success = success
            c.get_camera("1")["online"] = online
            with self.assertRaises(t.m.UpdateFailed):
                await c.focus("1", duration=1)
            with self.assertRaises(t.m.UpdateFailed):
                await c.goto_preset("1", 1)
        c._send_put_xml.assert_not_awaited()

    async def test_probe_counts_digest_challenge_and_retry(self):
        c = self.c
        c.verify_ssl = True
        c.session = MagicMock()
        c.digest = t.digest.DigestAuth("demo", "dummy")
        challenge = NS(
            status=401,
            headers={"WWW-Authenticate": 'Digest realm="demo", nonce="test"'},
            text=AsyncMock(return_value=""),
        )
        success = NS(status=200, headers={}, text=AsyncMock(return_value="<ok/>"))
        c.session.request.return_value.__aenter__.side_effect = [challenge, challenge, success]
        result = await t.probe.async_run_probe(c, max_endpoints=1)
        self.assertEqual(result["endpoint_count"], 1)
        self.assertEqual(result["request_count"], 3)
        self.assertEqual(c.session.request.call_count, 3)


class LegacyRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        flow = self.flow = t.flow.HikvisionFlow()
        self.entries = NS(async_update_entry=Mock(), async_reload=AsyncMock())
        flow.hass = NS(data={}, config_entries=self.entries)
        self.data = t.flow._build_connection_schema()(
            {"host": "new.invalid", "username": "demo", "password": "dummy"}
        )
        entry = NS(entry_id="A", data=dict(self.data, host="old.invalid"), options={})
        flow._get_reconfigure_entry = lambda: entry
        flow._async_current_entries = lambda: [entry]
        flow.async_abort = lambda reason: reason
        flow.async_show_form = lambda **kwargs: kwargs
        self.registry = NS(async_get=Mock(), async_entries_for_config_entry=Mock(return_value=[]))
        self.enterContext(patch.object(t.flow, "dr", self.registry))

    async def test_registry_identity_wins_even_if_old_host_is_down(self):
        self.registry.async_entries_for_config_entry.return_value = [
            NS(serial_number="TEST", via_device_id=None, identifiers={(t.m.DOMAIN, "TEST")}),
            NS(serial_number="CAM", via_device_id="parent", identifiers={(t.m.DOMAIN, "TEST_cam_1")}),
        ]
        self.flow._test_connection = AsyncMock(side_effect=["OTHER", "TEST"])
        self.assertEqual(await self.flow.async_step_reconfigure(self.data), "wrong_recorder")
        self.entries.async_update_entry.assert_not_called()
        self.assertEqual(await self.flow.async_step_reconfigure(self.data), "reconfigure_successful")

    async def test_unreachable_legacy_address_needs_independent_serial(self):
        self.flow._test_connection = AsyncMock(side_effect=["TEST", None] * 3)
        form = await self.flow.async_step_reconfigure(self.data)
        self.assertEqual(form["errors"]["base"], "identity_unverified")
        for serial, expected in (("OTHER", "wrong_recorder"), ("TEST", "reconfigure_successful")):
            self.entries.async_update_entry.assert_not_called()
            data = form["data_schema"](dict(self.data, recorder_serial=serial))
            self.assertEqual(await self.flow.async_step_reconfigure(data), expected)
        self.assertEqual(self.entries.async_update_entry.call_args.kwargs["data"]["recorder_serial"], "TEST")
