"""Offline integration boundaries. No camera, recorder, model or child process is used."""

import asyncio
import hashlib
import json
import re
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import test_release_readiness as release
import voluptuous as vol
import yaml
from test_video import load_video_modules

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "custom_components" / "ha_hikvision_bridge"
m, h, camera, sensor, binary, alarm, probe, flow, ws, digest, audio, debug = load_video_modules(
    (
        "coordinator",
        "helpers",
        "camera",
        "sensor",
        "binary_sensor",
        "alarm",
        "isapi_probe",
        "config_flow",
        "websocket",
        "digest",
        "audio",
        "debug",
    )
)
m.dt_util.utcnow = lambda: datetime.now(timezone.utc)
m.dt_util.as_utc = lambda v: v.astimezone(timezone.utc)
m.dt_util.parse_datetime = datetime.fromisoformat
m.dt_util.UTC = timezone.utc
DEVICE = "<DeviceInfo><serialNumber>TEST</serialNumber></DeviceInfo>"
STREAMS = """<StreamingChannelList xmlns="urn:test">
<StreamingChannel><id>101</id></StreamingChannel>
<StreamingChannel><id>102</id></StreamingChannel></StreamingChannelList>"""
PROXY = "<channels><InputProxyChannel><id>1</id><online>true</online></InputProxyChannel></channels>"
STORAGE = "<Storage><hdd><id>1</id><status>ok</status><capacity>1000</capacity><freeSpace>500</freeSpace></hdd></Storage>"
PARTIAL = "<Storage><hdd><id>1</id><hddType>SATA</hddType></hdd></Storage>"
CLIP = """<matches><responseStatusStrg>{status}</responseStatusStrg>
<searchMatchItem><startTime>2026-04-01T{hour}:00:00Z</startTime>
<endTime>2026-04-01T{hour}:30:00Z</endTime>
<playbackURI>rtsp://untrusted.invalid/channel?starttime=old</playbackURI>
</searchMatchItem></matches>"""


class IntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        c = self.c = m.HikvisionCoordinator.__new__(m.HikvisionCoordinator)
        c.entry = NS(title="demo", entry_id="A", data={}, options={}, async_on_unload=Mock())
        c.hass = NS(bus=NS(async_fire=Mock()), async_add_executor_job=asyncio.to_thread)
        c.host, c.port, c.rtsp_port, c.use_https = "demo.invalid", 443, 554, True
        c.username, c.password = "sentinel", "test@pass"
        c._ptz_capability_cache = {}
        c._stream_profile_by_camera = {}
        c._playback_debug_by_camera = {}
        c._alarm_states, c._alarm_inputs = {}, []
        c.last_motion_at = {}
        c._control_locks = {}
        c._debug_enabled = False
        c.async_update_listeners = Mock()
        c.audio, c.video = m.HikvisionAudioManager(c.hass, c), m.HikvisionVideoManager(c.hass, c)
        c.last_update_success = True
        c.data = None
        self.responses = {
            "/ISAPI/System/deviceInfo": DEVICE,
            "/ISAPI/ContentMgmt/InputProxy/channels": PROXY,
            "/ISAPI/Streaming/channels": STREAMS,
            "/ISAPI/ContentMgmt/Storage": STORAGE,
            "/ISAPI/ContentMgmt/Storage/hdd/capabilities": PARTIAL,
            "/ISAPI/System/IO/inputs": "<ports><IOInputPort><id>2</id></IOInputPort></ports>",
        }

        async def get(method, path, **kwargs):
            result = self.responses.get(path, "<ok/>")
            if isinstance(result, Exception):
                raise result
            return ET.fromstring(result)

        async def refresh():
            c.data = await c._async_fetch_state()

        c._request_xml = AsyncMock(side_effect=get)
        c.async_request_refresh = refresh
        await refresh()
        self.entity = camera.HikvisionCameraEntity(c, "TEST", "1")
        self.entity.async_write_ha_state = Mock()
        self.addAsyncCleanup(c.audio.async_stop_all_native_streams)
        self.addAsyncCleanup(c.video.async_stop_all_monitors)

    def test_stream_settings_choose_bitrate_for_the_active_rate_control(self):
        for mode, expected in (("CBR", "1024"), ("VBR", "512")):
            xml = ET.fromstring(f"""<StreamingChannelList>
                <StreamingChannel><id>302</id><Video>
                  <videoBitRateType>{mode}</videoBitRateType>
                  <constantBitRate>1024</constantBitRate><vbrUpperCap>512</vbrUpperCap>
                </Video></StreamingChannel></StreamingChannelList>""")
            stream = h.parse_streaming_channels(xml)["3"][0]
            self.assertEqual(stream["bitrate"], expected)
            self.assertEqual(stream["constant_bitrate"], expected)

    async def test_fullscreen_main_is_separate_and_opt_in(self):
        c = self.c
        self.assertEqual(len(camera._entities(c, c.entry, "TEST")), 1)
        c.entry.options["fullscreen_hd"] = True
        normal, main = camera._entities(c, c.entry, "TEST")
        self.assertEqual(main.extra_state_attributes["bridge_role"], "fullscreen_main")
        self.assertNotIn("channel", main.extra_state_attributes)
        self.assertFalse(main.extra_state_attributes["card_visible"])
        self.assertEqual(main.extra_state_attributes["identity_revision"], normal.extra_state_attributes["identity_revision"])
        self.assertIn("/Channels/101/", await main.stream_source())
        self.assertEqual(c.get_selected_stream_profile("1"), "sub")
        normal._playback_active = True
        normal._playback_uri = "recording"
        self.assertIn("/Channels/101/", await main.stream_source())
        self.assertEqual(await normal.stream_source(), "recording")
        c.entry.options["fullscreen_hd"] = False
        self.assertIsNone(await main.stream_source())

    async def test_fullscreen_refuses_changed_missing_and_offline_targets(self):
        c = self.c
        c.entry.options["fullscreen_hd"] = True
        main = camera.HikvisionMainStream(c, "TEST", "1")
        cam = c.get_camera("1")
        for key, value in (("identity_uncertain", True), ("online", False), ("stream_profile_map", {}),
                           ("stream_profile_map", {"main": {"stream_id": "201"}})):
            with patch.dict(cam, {key: value}):
                self.assertIsNone(await main.stream_source())
        c.last_update_success = False
        self.assertIsNone(await main.stream_source())

    async def test_fullscreen_stream_cleanup_on_mismatch_and_unload(self):
        c = self.c
        main = c.main_stream_entities["1"] = camera.HikvisionMainStream(c, "TEST", "1")
        for stop in (c._block_recorder, c.async_stop_alarm_stream):
            stream = main.stream = NS(stop=AsyncMock(), dynamic_stream_settings=NS(preload_stream=True))
            await stop()
            self.assertIsNone(main.stream)
            self.assertFalse(stream.dynamic_stream_settings.preload_stream)
            stream.stop.assert_awaited_once()
            c.entry_state = "unloading"

    async def test_stream_settings_are_limited_to_display_fields(self):
        c = self.c
        profile = c.get_stream_profiles("1")["main"]
        profile.update(width="2592", height="1944", max_frame_rate="1500", rtsp_url="private")
        attrs = self.entity.extra_state_attributes
        public = attrs["stream_settings"]
        self.assertEqual(set(public), {"main", "sub"})
        self.assertEqual(public["main"]["width"], "2592")
        self.assertEqual(public["main"]["max_frame_rate"], "1500")
        self.assertNotIn("private", str(public))
        self.assertNotIn("rtsp_url", public["main"])

    async def test_discovery_to_monitor_audio_and_profile(self):
        c = self.c
        self.assertEqual(c.get_stream_profiles("1")["main"]["id"], "101")
        c.video.set_enabled("1", True)
        c.video.set_classifier_enabled("1", True)
        c.snapshot_image = AsyncMock(return_value=b"frame")
        c.video_classifier = NS(
            classify_image=AsyncMock(return_value={"label": "person", "confidence": 0.95})
        )
        await c.async_run_video_detection_cycle("1")
        c.snapshot_image.assert_awaited_once_with("1", "102")
        self.assertEqual(c.hass.bus.async_fire.call_args.args[1]["camera_key"], "A:1")
        await c.async_set_stream_profile("1", "main")
        self.assertEqual(c.get_active_stream("1")["id"], "101")
        c.audio.async_start_native_stream = AsyncMock()
        await c.async_start_native_audio_stream("1", profile="sub")
        self.assertTrue(c.audio.async_start_native_stream.call_args.kwargs["stream_url"].endswith("/102"))

    async def test_disabled_stream_is_never_selected(self):
        self.responses["/ISAPI/Streaming/channels"] = STREAMS.replace(
            "<id>102</id>", "<id>102</id><enabled>false</enabled>"
        )
        await self.c.async_request_refresh()
        self.assertEqual(self.c.get_active_stream("1")["id"], "101")
        with self.assertRaises(m.UpdateFailed):
            await self.c.async_set_stream_profile("1", "sub")

    async def test_secrets_do_not_enter_state_or_diagnostics(self):
        c = self.c
        c._request_xml = AsyncMock(return_value=ET.fromstring(CLIP.format(status="OK", hour="12")))
        result = await c.async_playback_seek("1", "2026-04-01T12:10:00Z")
        self.assertIn("test%40pass@demo.invalid", result["playback_uri"])
        await self.entity.start_playback(result["playback_uri"])
        state = json.dumps(
            [
                self.entity.extra_state_attributes,
                sensor.HikvisionCameraStreamSensor(c, "TEST", "1").extra_state_attributes,
                c.get_playback_debug("1"),
                debug.sanitize_debug("open failed: " + result["playback_uri"]),
            ]
        )
        for secret in ["sentinel", "test@pass", "test%40pass", "rtsp://"]:
            self.assertNotIn(secret, state)
        self.assertEqual(
            h.inject_rtsp_credentials(result["playback_uri"], c.username, c.password), result["playback_uri"]
        )

    async def test_motion_fragmentation_clear_refresh_and_loss(self):
        c = self.c
        data = b'<EventNotificationAlert xmlns="urn:test"><dynChannelID>1</dynChannelID><eventType>VMD</eventType><eventState>active</eventState></EventNotificationAlert>'

        async def chunks(size):
            for part in (
                b"--boundary\r\n" + data[:10],
                data[10:] + b"\xff",
                data.replace(b">active", b">inactive"),
            ):
                yield part

        motion = binary.HikvisionCameraMotionBinary(c, "TEST", "1")
        self.assertFalse(motion.available)
        c._alarm_states["stream_connected"] = True
        events = [item async for item in alarm.iter_alerts(NS(iter_chunked=chunks))]
        self.assertEqual(len(events), 2)
        alarm.apply_alert(c, events[0])
        await c.async_request_refresh()
        self.assertTrue(motion.available and motion.is_on and c._camera_motion_active("1"))
        alarm.apply_alert(c, events[1])
        self.assertFalse(motion.is_on)
        c._alarm_states.clear()
        self.assertFalse(motion.available)
        self.assertEqual(c.data["alarm_inputs"][0]["id"], "2")

    async def test_alarm_disconnect_reconnect_and_cancel(self):
        c = self.c
        c.verify_ssl = True
        c.digest = NS(async_get_authorization=AsyncMock(return_value="fake"))
        c.session = MagicMock()
        response = c.session.get.return_value.__aenter__.return_value
        response.status = 200

        async def eof(n):
            yield b""

        response.content.iter_chunked = eof
        with patch.object(alarm.asyncio, "sleep", side_effect=[None, asyncio.CancelledError]):
            with self.assertRaises(asyncio.CancelledError):
                await alarm.listen(c)
        self.assertEqual(c.session.get.call_count, 2)
        self.assertFalse(c._alarm_states["stream_connected"])

    async def test_ptz_first_poll_and_recovery(self):
        c = self.c
        self.assertTrue(c.get_camera("1")["ptz_supported"])
        self.responses["/ISAPI/ContentMgmt/InputProxy/channels"] = PROXY.replace("true", "false")
        await c.async_request_refresh()
        self.assertFalse(c.get_camera("1")["ptz_supported"])
        self.responses["/ISAPI/ContentMgmt/InputProxy/channels"] = PROXY
        await c.async_request_refresh()
        self.assertTrue(c.get_camera("1")["ptz_supported"])

    async def test_lens_cancel_always_sends_zero(self):
        c = self.c
        c._send_put_xml = AsyncMock()
        task = asyncio.create_task(c.focus("1", duration=5000))
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(c._send_put_xml.await_count, 2)
        self.assertIn("<focus>0</focus>", c._send_put_xml.call_args.args[1])

    async def test_unavailable_removed_recovered(self):
        online = binary.HikvisionCameraOnlineBinary(self.c, "TEST", "1")
        self.assertTrue(online.is_on)
        self.c.last_update_success = False
        self.assertFalse(online.available or online.is_on or self.entity.available)
        self.c.last_update_success = True
        self.c.data["cameras"].clear()
        self.assertFalse(online.available or self.entity.available)
        await self.c.async_request_refresh()
        self.assertTrue(online.available and self.entity.available)

    async def test_unsupported_hdd_capabilities_do_not_block_camera_refresh(self):
        path = "/ISAPI/ContentMgmt/Storage/hdd/capabilities"
        self.responses[path] = m.HikvisionEndpointError(method="GET", path=path, status=403)
        await self.c.async_request_refresh()
        self.assertFalse(self.c.data["nvr"]["storage_hdd_caps_supported"])
        self.assertTrue(self.entity.extra_state_attributes["playback_supported"])
        self.responses["/ISAPI/ContentMgmt/Storage"] = "<empty/>"
        await self.c.async_request_refresh()
        self.assertEqual(self.c.get_camera("1")["stream_id"], "102")
        self.assertTrue(self.entity.available)
        self.assertFalse(self.entity.extra_state_attributes["playback_supported"])
        self.assertEqual(self.c.data["storage"]["storage_health"], "unknown")

    async def test_live_disk_overrides_capabilities(self):
        storage = self.c.data["storage"]
        self.assertEqual((storage["total_capacity_mb"], storage["failed_disks"]), (1000, 0))
        self.assertTrue(self.entity.extra_state_attributes["playback_supported"])
        self.assertEqual(h.parse_storage_capabilities_xml(ET.fromstring(PARTIAL))["failed_disks"], 0)

    async def test_dynamic_platform_discovery_and_optional_endpoints(self):
        c = self.c
        path = "/ISAPI/ContentMgmt/InputProxy/channels"
        self.responses[path] = m.HikvisionEndpointError(method="GET", path=path, status=404)
        self.responses["/ISAPI/ContentMgmt/Storage"] = "<empty/>"
        self.responses["/ISAPI/ContentMgmt/Storage/hdd/capabilities"] = "<empty/>"
        await c.async_request_refresh()
        self.assertEqual(c.get_camera("1")["stream_id"], "102")
        self.assertIsNone(c.get_camera("1")["online"])
        c.async_add_listener = Mock()
        entities = []
        c.hass.data = {m.DOMAIN: {"A": c}}
        for platform in (camera, sensor, binary):
            await platform.async_setup_entry(c.hass, c.entry, entities.extend)
        old_count = len(entities)
        self.responses["/ISAPI/ContentMgmt/Storage"] = STORAGE
        self.responses["/ISAPI/Streaming/channels"] = STREAMS.replace(
            "</StreamingChannelList>",
            "<StreamingChannel><id>201</id></StreamingChannel></StreamingChannelList>",
        )
        await c.async_request_refresh()
        for call in c.async_add_listener.call_args_list:
            call.args[0]()
            call.args[0]()
        ids = [e._attr_unique_id for e in entities]
        self.assertGreater(len(ids), old_count)
        self.assertEqual(ids.count("hikvision_TEST_nvr_hdd_1"), 1)
        self.assertEqual(ids.count("hikvision_TEST_camera_2"), 1)
        self.responses[path] = m.HikvisionEndpointError(method="GET", path=path, status=401)
        with self.assertRaises(m.HikvisionEndpointError):
            await c.async_request_refresh()

    async def test_probe_uses_real_transport_interface(self):
        c = self.c
        c._request_text = AsyncMock(
            return_value=("<DeviceInfo/>", {"status": 200, "content_type": "application/xml"})
        )
        result = await probe.async_run_probe(c, max_endpoints=1)
        self.assertEqual(result["totals"], {"supported": 1})
        self.assertEqual(c._request_text.await_count, 1)
        c._request_text.side_effect = AttributeError("programming error")
        with self.assertRaises(AttributeError):
            await probe.async_run_probe(c, max_endpoints=1)

    async def test_probe_does_not_infer_across_channels(self):
        self.c.data["cameras"].append({"id": "2"})
        catalog = [
            {
                "id": "cap",
                "group": "system",
                "label": "cap",
                "method": "GET",
                "probe": "read",
                "context": "channel",
                "path": "/{channel_id}",
            },
            {
                "id": "action",
                "group": "system",
                "label": "action",
                "method": "PUT",
                "probe": "dangerous",
                "context": "channel",
                "path": "/{channel_id}",
                "companions": ["cap"],
            },
        ]
        self.c._request_text = AsyncMock(side_effect=[("<ok/>", {"status": 200}), ("", {"status": 404})])
        with patch.object(probe, "CATALOG", catalog):
            result = await probe.async_run_probe(self.c, include_dangerous=True)
        self.assertEqual(result["totals"]["supported_via_capability"], 1)
        self.assertEqual(self.c._request_text.await_count, 2)

    async def test_seek_uses_local_wire_time_on_verified_model_only(self):
        c = self.c
        c.data["nvr"] = {"model":"DS-7608NXI-K2/8P(D)"}
        c._request_xml = AsyncMock(return_value=ET.fromstring(CLIP.format(status="OK", hour="19")))
        zone = timezone(timedelta(hours=2))
        with patch.object(m.dt_util, "as_local", lambda instant: instant.astimezone(zone), create=True):
            res = await c.async_playback_seek("1","2026-04-01T17:10:00Z")
            self.assertIn("starttime=20260401T191000Z",res["playback_uri"])
            self.assertIn("endtime=20260401T193000Z",res["playback_uri"])
            self.assertEqual(res["playback_clip_start_time"],"2026-04-01T17:00:00+00:00")
            self.assertEqual(res["playback_clip_end_time"],"2026-04-01T17:30:00+00:00")
            self.assertEqual(res["playback_requested_time"],"2026-04-01T17:10:00Z")
            self.assertIn("2026-04-01T07:10:00Z",c._request_xml.call_args.kwargs["body"])
            c.entry.options["playback_clock"]="utc"
            res = await c.async_playback_seek("1","2026-04-01T19:10:00Z")
            self.assertIn("starttime=20260401T191000Z",res["playback_uri"])

    async def test_local_playback_day_boundary_and_end_limit(self):
        c = self.c
        c.entry.options["playback_clock"]="local"
        c._request_xml = AsyncMock(return_value=ET.fromstring(CLIP.format(status="OK",hour="00")))
        zone = timezone(timedelta(hours=2))
        with patch.object(m.dt_util,"as_local",lambda d:d.astimezone(zone),create=True):
            res=await c.async_playback_seek("1","2026-03-31T22:02:00Z","2026-03-31T22:09:00Z")
            self.assertIn("starttime=20260401T000200Z",res["playback_uri"])
            self.assertIn("endtime=20260401T000900Z",res["playback_uri"])
            self.assertEqual(res["playback_clip_start_time"],"2026-03-31T22:00:00+00:00")

    async def test_seek_gap_bad_input_and_pagination(self):
        c = self.c
        older = ET.fromstring(CLIP.format(status="OK", hour="10"))
        c._request_xml = AsyncMock(return_value=older)
        with self.assertRaises(m.UpdateFailed):
            await c.async_playback_seek("1", "invalid")
        c._request_xml.assert_not_awaited()
        self.assertNotIn("playback_uri", await c.async_playback_seek("1", "2026-04-01T12:01:00Z"))
        c._request_xml.side_effect = [
            ET.fromstring(CLIP.format(status="MORE", hour="10")),
            ET.fromstring(CLIP.format(status="OK", hour="12")),
        ]
        result = await c.async_playback_seek("1", "2026-04-01T14:01:00+02:00")
        self.assertIn("starttime=20260401T120100Z", result["playback_uri"])
        self.assertIn("endtime=20260401T123000Z", result["playback_uri"])
        self.assertIn("<searchResultPosition>1", c._request_xml.call_args.kwargs["body"])

    async def test_existing_stream_tracks_playback_mode_and_profile(self):
        entity = self.entity
        live = await entity.stream_source()
        stream = entity.stream = NS(source=live, stop=AsyncMock())
        stream.update_source = Mock(side_effect=lambda url: setattr(stream, "source", url))
        await entity.start_playback("recording")
        self.assertEqual(stream.source, "recording")
        await entity.stop_playback()
        self.assertEqual(stream.source, live)
        await self.c.async_set_stream_profile("1", "main")
        entity._update_stream_source()
        self.assertNotEqual(stream.source, live)
        await entity.set_stream_mode("snapshot")
        stream.stop.assert_awaited_once()
        self.assertIsNone(entity.stream)

    async def test_video_transient_error_and_disable_during_fetch(self):
        c = self.c
        c.video.set_enabled("1", True)
        c.video.set_classifier_enabled("1", True)

        async def snap(*args):
            c.video.set_classifier_enabled("1", False)
            return b"jpeg"

        c.snapshot_image = AsyncMock(side_effect=[TimeoutError(), b"jpeg"])
        c.video_classifier = NS(classify_image=AsyncMock(return_value={"detections": []}))
        with patch.object(asyncio, "sleep", side_effect=[None, asyncio.CancelledError]):
            with self.assertRaises(asyncio.CancelledError):
                await c.video._monitor_loop("1")
        state = c.video.get_state("1")
        self.assertEqual((state["frames_processed"], state["skipped_frames"]), (1, 1))
        state["last_run_ts"] = 0
        c.snapshot_image = snap
        await c.async_run_video_detection_cycle("1")
        self.assertEqual(state["runtime_status"], "idle")

    async def test_audio_disable_during_inference_and_restart(self):
        c = self.c
        c.audio.set_enabled("1", True)
        c.audio.set_classifier_enabled("1", True)

        async def classify(*args, **kwargs):
            c.audio.set_classifier_enabled("1", False)
            return {"label": "impact", "confidence": 0.99}

        c.audio_classifier = NS(classify_clip=classify)
        await c.async_ingest_audio_samples("1", [0.9] * 30)
        c.hass.bus.async_fire.assert_not_called()
        c.audio.set_classifier_enabled("1", True)
        c.audio.async_start_native_stream = AsyncMock()
        await c.async_start_native_audio_stream("1", enable_classifier=False)
        self.assertFalse(c.audio.get_state("1")["classifier_enabled"])

    async def test_eof_cleanup_and_kill_after_timeout(self):
        proc = NS(
            stdout=NS(read=AsyncMock(return_value=b"")),
            stderr=None,
            returncode=None,
            terminate=Mock(),
            kill=Mock(),
            communicate=AsyncMock(side_effect=[TimeoutError(), (b"", b"")]),
            wait=AsyncMock(),
        )
        with patch.object(asyncio, "create_subprocess_exec", return_value=proc):
            await self.c.async_start_native_audio_stream("1")
            await self.c.audio._native_tasks["1"]
        proc.kill.assert_called_once()
        proc.wait.assert_awaited_once()
        self.assertFalse(self.c.audio._native_processes)
        self.assertFalse(self.c.audio.get_state("1")["native_stream_enabled"])

    async def test_routine_audio_publication_is_throttled(self):
        for _ in range(10):
            self.c.audio.ensure_camera("1")
            self.c.audio.get_state("1")["enabled"] = True
            await self.c.async_ingest_audio_samples("1", [0] * 20)
        self.c.async_update_listeners.assert_called_once()

    async def test_missing_ffmpeg_cleanup(self):
        with patch.object(asyncio, "create_subprocess_exec", side_effect=FileNotFoundError):
            await self.c.async_start_native_audio_stream("1")
            await self.c.audio._native_tasks["1"]
        state = self.c.audio.get_state("1")
        self.assertEqual(state["native_stream_status"], "error")
        self.assertFalse(state["native_stream_enabled"])
        self.assertFalse(self.c.audio._native_tasks)

    async def test_odd_pcm_reads_and_concurrent_stops(self):
        c = self.c
        chunks = asyncio.Queue()
        for chunk in [b"\x01\x00\x02", b"\x00\x03\x00"]:
            chunks.put_nowait(chunk)
        proc = NS(
            stdout=NS(read=lambda n: chunks.get()),
            stderr=None,
            returncode=None,
            terminate=Mock(),
            communicate=AsyncMock(),
            wait=AsyncMock(),
        )
        event = asyncio.Event()
        values = []

        async def record(cam, samples):
            values.extend(samples)
            if len(values) >= 3:
                event.set()

        c.async_ingest_audio_samples = record
        with patch.object(asyncio, "create_subprocess_exec", return_value=proc):
            await c.async_start_native_audio_stream("1")
            await asyncio.wait_for(event.wait(), 2)
            await asyncio.gather(*(c.async_stop_native_audio_stream("1") for _ in range(2)))
        self.assertEqual(values, [1, 2, 3])
        proc.terminate.assert_called_once()
        proc.wait.assert_awaited_once()
        self.assertFalse(c.audio._native_processes)

    async def test_oversize_labels_retained_only_in_attributes(self):
        labels = [{"label": "class_" + str(i)} for i in range(100)]
        self.c.video.update_detection_result("1", label="class_0", confidence=0.9, detections=labels)
        entity = sensor.HikvisionCameraVideoDetectedObjectsSensor(self.c, "TEST", "1")
        self.assertLessEqual(len(entity.native_value), 255)
        self.assertEqual(len(entity.extra_state_attributes["labels"]), 100)

    async def test_native_camera_reference_hides_credentials(self):
        c = self.c
        c.entities = {"camera.demo": self.entity}
        c.hass.data = {m.DOMAIN: {"A": c}}
        connection = Mock()
        msg = {"id": 1, "entity_id": "camera.demo"}
        connection.user.permissions.check_entity.return_value = False
        with self.assertRaises(PermissionError):
            await ws.async_handle_webrtc_url(c.hass, connection, msg)
        connection.user.permissions.check_entity.return_value = True
        await ws.async_handle_webrtc_url(c.hass, connection, msg)
        self.assertNotIn("rtsp", str(connection.send_result.call_args))


class ServiceBoundaryTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = release.ServiceTests.asyncSetUp
    call = release.ServiceTests.call

    async def test_ambiguous_unknown_and_explicit_recorder(self):
        self.coordinator.ptz = AsyncMock()
        second = NS(entry=NS(options={}), data={"cameras": [{"id": "1"}]}, ptz=AsyncMock())
        self.hass.data[m.DOMAIN]["other"] = second
        for data in ({}, {"channel": "99"}, {"entry_id": "bad"}, {"entry_id": "other", "channel": "99"}):
            with self.assertRaises(ValueError):
                await self.call("ptz", **data)
        self.coordinator.ptz.assert_not_awaited()
        second.ptz.assert_not_awaited()
        await self.call("ptz", entry_id="other")
        second.ptz.assert_awaited_once()

    async def test_stop_continuous_and_invalid_duration_rejected(self):
        for action in ["ptz", "focus", "iris", "zoom"]:
            for values in ({"stop": True}, {"continuous": True}, {"duration": 0}, {"duration": 5001}):
                with self.assertRaises(vol.Invalid):
                    await self.call(action, **values)

    async def test_permission_and_model_boundaries(self):
        self.coordinator.entities = {"camera.demo": NS(_cam_id="1", entity_id="camera.demo")}
        user = NS(is_active=True, is_admin=False, permissions=Mock())
        self.hass.auth = NS(async_get_user=AsyncMock(return_value=user))
        handler, schema = self.registered["video_set_threshold"]
        call = NS(service="video_set_threshold", context=NS(user_id="user"), data=schema({"channel": "1"}))
        user.permissions.check_entity.return_value = False
        with self.assertRaises(PermissionError):
            await handler(call)
        user.permissions.check_entity.return_value = True
        await handler(call)
        call.data = schema({"channel": "1", "model_source": "approved.pt"})
        with self.assertRaises(PermissionError):
            await handler(call)
        user.is_admin = True
        with self.assertRaises(ValueError):
            await handler(call)
        self.coordinator.entry = NS(options={"model_source": "approved.pt"})
        await handler(call)
        with self.assertRaises(ValueError):
            await self.call("audio_start_stream", ffmpeg_path="unapproved")
        self.assertEqual(self.manager.get_config("1")["model_source"], "approved.pt")

    async def test_repeated_video_starts_keep_settings(self):
        self.coordinator.entry = NS(options={"model_source": "local.pt"})
        await self.call(
            "video_set_threshold", object_threshold=0.88, motion_gated=False, model_source="local.pt"
        )
        for name in (
            "video_start_monitor",
            "video_start_monitor",
            "video_stop_monitor",
            "video_start_monitor",
        ):
            await self.call(name)
            cfg = self.manager.get_config("1")
            self.assertEqual(
                (cfg["object_threshold"], cfg["motion_gated"], cfg["model_source"]), (0.88, False, "local.pt")
            )

    async def test_audio_format_and_response(self):
        c = self.coordinator
        c.audio = m.HikvisionAudioManager(self.hass, c)
        c.async_ingest_audio_samples = AsyncMock(
            side_effect=lambda cam, samples, **kwargs: c.audio.ingest_samples(cam, samples)
        )
        await self.call(
            "audio_set_threshold",
            classifier_backend="heuristic",
            classifier_model_source="https://tfhub.dev/google/yamnet/1",
        )
        self.assertEqual(c.audio.get_config("1")["classifier_backend"], "heuristic")
        await self.call("audio_ingest_samples", samples=[1, -1], classifier=True)
        self.assertEqual(c.audio.get_clip("1")[0], [1 / 32768, -1 / 32768])
        self.assertFalse(c.audio.get_state("1")["classifier_enabled"])
        await self.call("audio_ingest_samples", samples=[0, 128, 255], sample_format="uint8")
        self.assertEqual(c.audio.get_clip("1")[1], [-1, 0, 127 / 128])
        result = await self.call("audio_capture_clip")
        self.assertEqual((result["frames"], result["samples"]), (2, 5))
        with self.assertRaises(vol.Invalid):
            await self.call("audio_ingest_samples", samples=[float("nan")])
        with self.assertRaises(ValueError):
            await self.call("audio_ingest_samples", samples=[256], sample_format="uint8")

    async def test_readme_actions_and_yaml_schemas(self):
        await release.services._register_stream_service(self.hass, m.DOMAIN)
        definitions = yaml.safe_load((SRC / "services.yaml").read_text(encoding="utf8"))
        self.assertEqual(set(self.registered), set(definitions))
        for name, (_, schema) in self.registered.items():
            keys = {str(key) for key in schema.schema}
            fields = set(definitions[name]["fields"])
            self.assertTrue(fields <= keys, (name, fields - keys))
            if "channel" in keys:
                self.assertIn("entry_id", fields)
        readme = (ROOT / "README.md").read_text(encoding="utf8")
        actions = 0
        for block in re.findall(r"```yaml\n(.*?)```", readme, re.S):
            example = yaml.safe_load(block)
            action = example.get("action", example.get("service"))
            if action:
                domain, name = action.split(".")
                self.assertEqual(domain, m.DOMAIN)
                self.registered[name][1]({**example.get("data", {}), **example.get("target", {})})
                actions += 1
        self.assertGreaterEqual(actions, 3)


class ContractTests(unittest.IsolatedAsyncioTestCase):
    def test_imports(self):
        names = [path.stem for path in SRC.glob("*.py")]
        self.assertEqual(len(load_video_modules(names)), len(names))

    def test_digest_sha256_and_unsupported(self):
        auth = digest.DigestAuth("tester", "dummy")
        auth.parse('Digest realm="a,b", nonce="xyz", qop="auth,auth-int", algorithm=SHA-256')
        header = auth.build("GET", "/demo")
        cnonce = re.search(r'cnonce="([^"]+)"', header).group(1)

        def sha(text):
            return hashlib.sha256(text.encode()).hexdigest()

        expected = sha(f"{sha('tester:a,b:dummy')}:xyz:00000001:{cnonce}:auth:{sha('GET:/demo')}")
        self.assertIn(expected, header)
        with self.assertRaises(ValueError):
            auth.parse('Digest realm="test", nonce="x", algorithm=unknown')

    async def test_options_property_and_reload_data(self):
        options = flow.HikvisionFlow.async_get_options_flow(None)
        options.entry = NS(options={"stream_profile_by_camera": {"1": "sub"}})
        options.async_create_entry = lambda **kwargs: kwargs
        saved = await options.async_step_init({"debug_enabled": True, "debug_categories": "audio, PTZ"})
        self.assertEqual(saved["data"]["debug_categories"], ["audio", "ptz"])
        self.assertIn("stream_profile_by_camera", saved["data"])

    async def test_config_rejects_html_and_reconfigures_identity(self):
        f = flow.HikvisionFlow()
        entries = NS(async_update_entry=Mock(), async_reload=AsyncMock())
        f.hass = NS(data={}, config_entries=entries)
        data = flow._build_connection_schema()(
            {"host": "new.invalid", "username": "user", "password": "dummy"}
        )
        self.assertTrue(data["verify_ssl"])
        session = MagicMock()
        response = session.get.return_value.__aenter__.return_value
        challenge = MagicMock(status=401, headers={"WWW-Authenticate": 'Digest realm="demo", nonce="token"'})
        session.get.return_value.__aenter__.side_effect = [challenge, response, challenge, response]
        response.status = 200
        response.read = AsyncMock(side_effect=[b"<html/>", DEVICE.encode()])
        with patch.object(flow, "async_get_clientsession", return_value=session):
            self.assertIsNone(await f._test_connection(data))
            self.assertEqual(await f._test_connection(data), "TEST")
        entry = NS(data={"recorder_serial": "TEST"}, entry_id="A", options={})
        f._get_reconfigure_entry = lambda: entry
        f.async_abort = lambda reason: reason
        f._async_current_entries = lambda: [entry]
        f._test_connection = AsyncMock(side_effect=["other", "TEST", "TEST"])
        self.assertEqual(await f.async_step_reconfigure(data), "wrong_recorder")
        self.assertEqual(await f.async_step_reconfigure(data), "reconfigure_successful")
        self.assertEqual(entries.async_update_entry.call_args.kwargs["unique_id"], "new.invalid:443")
        f._async_current_entries = lambda: [NS(entry_id="B", unique_id="new.invalid:443", data={})]
        self.assertEqual(await f.async_step_reconfigure(data), "already_configured")

    async def test_class_filter_passed_to_inference_before_cap(self):
        classifier = m.HikvisionVideoClassifier()
        model = Mock(names={0: "cat", 1: "person"})
        model.predict.return_value = []
        with (
            patch.object(classifier, "_ensure_model", return_value=model),
            patch.object(classifier, "_load_pil_image"),
        ):
            classifier._classify_image_sync(b"image", "model", 0.5, 640, 1, None, ["person"])
        self.assertEqual(model.predict.call_args.kwargs["classes"], [1])

    async def test_heuristic_is_off_loop(self):
        classifier = m.HikvisionAudioClassifier()
        hass = NS(async_add_executor_job=AsyncMock(return_value={"label": "ambient"}))
        await classifier.classify_clip(hass, "1", [[0.1] * 100], preferred_backend="heuristic")
        hass.async_add_executor_job.assert_awaited_once()
