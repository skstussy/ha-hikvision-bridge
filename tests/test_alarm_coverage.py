"""Alarm stream coverage using only synthetic XML and a simulated recorder."""

import asyncio
import unittest
import xml.etree.ElementTree as ET
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

import test_integration as t


def message(event, state="active", port=1):
    return (
        f'<EventNotificationAlert xmlns="urn:test"><eventType>{event}</eventType>'
        f'<eventState>{state}</eventState><channelID>1</channelID>'
        f'<inputIOPortID>{port}</inputIOPortID></EventNotificationAlert>'
    ).encode()


class AlarmCoverageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fixture = t.IntegrationTests()
        await fixture.asyncSetUp()
        c = self.c = fixture.c
        self.addAsyncCleanup(c.audio.async_stop_all_native_streams)
        self.addAsyncCleanup(c.video.async_stop_all_monitors)
        fixture.responses["/ISAPI/System/IO/inputs"] = "<ports>" + "".join(
            f"<IOInputPort><id>{port}</id></IOInputPort>" for port in range(1, 5)
        ) + "</ports>"
        await c.async_request_refresh()
        self.stream = t.binary.HikvisionNVRAlarmStreamBinary(c, c.entry, "TEST")

    async def test_motion_history_is_independent_of_current_connection(self):
        c = self.c
        binary = t.binary.HikvisionCameraMotionBinary(c, "TEST", 1)
        today = t.sensor.HikvisionMotionTodaySensor(c, "TEST", 1)
        c.motion_history = MagicMock()
        c.motion_history.summaries = {"1": {"motion_days": [{"count": 9}], "monitoring": True}}
        def status():
            return today.extra_state_attributes["motion_report_status"]

        self.assertEqual(status(), "disconnected")
        c._alarm_states["stream_connected"] = True
        self.assertFalse(binary.available)
        self.assertEqual(status(), "awaiting_report")
        self.assertEqual(today.native_value, 9)
        c.observed_camera("1")["online"] = False
        self.assertEqual(status(), "offline")
        c.observed_camera("1")["online"] = True
        t.alarm.apply_alert(c, ET.fromstring(message("VMD", "inactive")))
        self.assertTrue(binary.available)
        self.assertFalse(binary.is_on)
        self.assertEqual(status(), "reported")
        c._alarm_states.clear()
        c._alarm_states["stream_connected"] = True
        self.assertEqual(status(), "awaiting_report")
        self.assertFalse(binary.available)

    async def test_channel_zero_is_opt_in_and_never_a_physical_camera(self):
        fixture = t.IntegrationTests()
        await fixture.asyncSetUp()
        c = fixture.c
        self.addAsyncCleanup(c.audio.async_stop_all_native_streams)
        self.addAsyncCleanup(c.video.async_stop_all_monitors)
        fixture.responses["/ISAPI/Streaming/channels"] = t.STREAMS.replace(
            "</StreamingChannelList>", "<StreamingChannel><id>001</id></StreamingChannel></StreamingChannelList>"
        )
        await c.async_request_refresh()
        self.assertEqual([cam["id"] for cam in c.data["cameras"]], ["1"])
        self.assertFalse(c.observed_camera("0"))
        self.assertEqual(len(t.camera._entities(c, c.entry, "TEST")), 1)
        c.entry.options["channel_zero"] = True
        camera, mosaic = t.camera._entities(c, c.entry, "TEST")
        self.assertIsInstance(camera, t.camera.HikvisionCameraEntity)
        self.assertNotIn("channel", mosaic.extra_state_attributes)
        self.assertEqual(mosaic.extra_state_attributes["bridge_role"], "channel_zero")
        self.assertEqual(mosaic.extra_state_attributes["entry_id"], "A")
        self.assertEqual(mosaic._attr_device_info["identifiers"], {(t.m.DOMAIN, "TEST")})
        c.username, c.password = "example", "hidden@:/"
        self.assertTrue((await mosaic.stream_source()).endswith("/Streaming/Channels/001"))
        self.assertNotIn("hidden", str(mosaic.extra_state_attributes))
        c.last_update_success = False
        self.assertIsNone(await mosaic.stream_source())
        c.last_update_success = True
        c.recorder_mismatch = True
        self.assertIsNone(await mosaic.stream_source())
        c.recorder_mismatch = False
        c.entry.options["channel_zero"] = False
        self.assertIsNone(await mosaic.stream_source())

    async def test_channel_zero_is_stopped_on_recorder_mismatch(self):
        c = self.c
        c.entry.options["channel_zero"] = True
        mosaic = t.camera.HikvisionChannelZero(c, c.entry, "TEST")
        c.channel_zero_entity = mosaic
        stream = mosaic.stream = NS(stop=AsyncMock(), dynamic_stream_settings=NS(preload_stream=True))
        await c._block_recorder()
        self.assertIsNone(mosaic.stream)
        self.assertFalse(stream.dynamic_stream_settings.preload_stream)
        stream.stop.assert_awaited_once()
        self.assertIsNone(await mosaic.stream_source())

    async def test_channel_zero_heartbeats_do_not_overwrite_alarm_history(self):
        def send(state, channel):
            raw = message("videoLoss", state).replace(b"<channelID>1", f"<channelID>{channel}".encode())
            t.alarm.apply_alert(self.c, ET.fromstring(raw))

        send("active", 1)
        for _ in range(75):
            send("inactive", 0)
        state = self.stream.extra_state_attributes
        self.assertEqual(state["alarm_messages_received"], 76)
        self.assertEqual(state["alarm_heartbeats"], 75)
        self.assertIsNotNone(state["alarm_last_heartbeat"])
        self.assertEqual(len(state["alarm_recent_messages"]), 1)
        self.assertEqual(state["last_event_channel"], "1")
        self.assertTrue(self.c._alarm_states["video_loss_1"])
        send("inactive", 1)
        self.assertFalse(self.c._alarm_states["video_loss_1"])
        send("active", 0)
        send("inactive", 99)
        state = self.stream.extra_state_attributes
        self.assertEqual(state["alarm_events_ignored"], 2)
        self.assertEqual(state["alarm_events_applied"], 2)
        self.assertEqual(state["alarm_heartbeats"], 75)
        self.assertEqual(state["alarm_messages_received"], 79)
        self.assertEqual(len(state["alarm_recent_messages"]), 4)

    async def test_truncated_section_does_not_consume_next_event(self):
        async def chunks(size):
            yield b"<EventNotificationAlert><broken>"
            yield b"--boundary\r\n" + message("VMD")[:11]
            yield message("VMD")[11:] + message("videoLoss")

        frames = [xml async for xml in t.alarm.iter_alerts(NS(iter_chunked=chunks))]
        self.assertEqual([t.h.safe_find_text(xml, "eventType") for xml in frames], ["VMD", "videoLoss"])

    async def test_each_report_only_changes_its_own_sensor(self):
        c = self.c
        c._alarm_states["stream_connected"] = True
        alarms = [e for e in t.binary._entities(c, c.entry, "TEST") if isinstance(e, (
            t.binary.BaseCameraAlarmBinary, t.binary.HikvisionNVRDiskErrorBinary,
            t.binary.HikvisionNVRDiskFullBinary, t.binary.HikvisionNVRAlarmInputBinary,
        ))]
        self.assertEqual(len(alarms), 11)
        self.assertTrue(self.stream.is_on)
        self.assertFalse(any(e.available for e in alarms))
        events = [(kind, 1) for kind in (
            "VMD", "videoLoss", "fieldDetection", "lineDetection", "shelteralarm", "diskFull", "diskError"
        )] + [("IO", port) for port in range(1, 5)]
        for state in ("active", "inactive"):
            for index, (kind, port) in enumerate(events, 1):
                t.alarm.apply_alert(c, ET.fromstring(message(kind, state, port)))
                self.assertEqual(sum(e.available for e in alarms), index if state == "active" else 11)
                self.assertEqual(sum(e.is_on for e in alarms), index if state == "active" else 11-index)
        self.assertEqual(self.stream.extra_state_attributes["alarm_events_applied"], 22)
        self.assertIsNotNone(self.stream.extra_state_attributes["last_event_at"])

    async def test_last_motion_tracks_repeated_active_reports_per_channel(self):
        c = self.c
        c._alarm_states["stream_connected"] = True
        c.data["cameras"].append({**c.data["cameras"][0], "id": "2"})
        first, second = (t.binary.HikvisionCameraMotionBinary(c, "TEST", i) for i in (1, 2))
        self.assertIsNone(first.extra_state_attributes["last_motion_at"])
        with patch.object(t.alarm, "datetime") as clock, patch.object(c.video, "signal_motion") as signal:
            for sec in ("01", "02"):
                stamp = f"2026-12-15T12:00:{sec}+00:00"
                clock.now.return_value.isoformat.return_value = stamp
                t.alarm.apply_alert(c, ET.fromstring(message("VMD")))
                self.assertEqual(first.extra_state_attributes["last_motion_at"], stamp)
            signal.assert_called_once_with("1")
        self.assertIsNone(second.extra_state_attributes["last_motion_at"])
        t.alarm.apply_alert(c, ET.fromstring(message("motion").replace(b"1</channelID>", b"2</channelID>")))
        self.assertIsNotNone(second.extra_state_attributes["last_motion_at"])
        t.alarm.apply_alert(c, ET.fromstring(message("VMD", "inactive")))
        t.alarm.apply_alert(c, ET.fromstring(message("diskFull")))
        self.assertFalse(first.is_on)
        self.assertEqual(first.extra_state_attributes["last_motion_at"], stamp)

    async def test_motion_timeout_refresh_is_per_channel_and_not_a_recorder_event(self):
        c = self.c
        c._alarm_states["stream_connected"] = True
        c.data["cameras"].append({**c.data["cameras"][0], "id": "2"})
        first = t.binary.HikvisionCameraMotionBinary(c, "TEST", 1)
        second = t.binary.HikvisionCameraMotionBinary(c, "TEST", 2)
        vmd = ET.fromstring(message("VMD"))
        other = ET.fromstring(message("VMD").replace(b"1</channelID>", b"2</channelID>"))
        with patch.object(t.alarm, "QUIET_SECONDS", 0.04), patch.object(c, "async_update_listeners") as notify:
            t.alarm.apply_alert(c, vmd)
            original = c._motion_timers["1"]
            t.alarm.apply_alert(c, other)
            t.alarm.apply_alert(c, vmd)
            self.assertTrue(original.cancelled())
            self.assertTrue(first.is_on and second.is_on)
            t.alarm.apply_alert(c, ET.fromstring(message("VMD", "inactive")))
            self.assertFalse(first.is_on)
            self.assertTrue(second.is_on)
            self.assertNotIn("1", c._motion_timers)
            last = second.extra_state_attributes["last_motion_at"]
            await asyncio.sleep(0.08)
            self.assertFalse(second.is_on)
            self.assertFalse(first.extra_state_attributes["cleared_by_timeout"])
            self.assertTrue(second.extra_state_attributes["cleared_by_timeout"])
            self.assertEqual(second.extra_state_attributes["last_motion_at"], last)
            self.assertEqual(c._alarm_states["alarm_events_applied"], 4)
            self.assertEqual(len(c._alarm_states["alarm_recent_messages"]), 4)
            self.assertEqual(notify.call_count, 5)
            t.alarm.apply_alert(c, other)
            self.assertTrue(second.is_on)
            self.assertFalse(second.extra_state_attributes["cleared_by_timeout"])
            t.alarm.cancel_motion_timeouts(c)

    async def test_motion_timeout_cleanup(self):
        c = self.c
        for cleanup in (lambda: c._mark_offline("1", c.observed_camera("1")),
                        lambda: c._invalidate_observations("1"), lambda: t.alarm.cancel_motion_timeouts(c)):
            c.observed_camera("1")["control_offline"] = False
            t.alarm.apply_alert(c, ET.fromstring(message("VMD")))
            handle = c._motion_timers["1"]
            cleanup()
            self.assertTrue(handle.cancelled())
            self.assertFalse(c._motion_timers)
        t.alarm.apply_alert(c, ET.fromstring(message("VMD")))
        handle = c._motion_timers["1"]
        await c._stop_alert_listener()
        self.assertTrue(handle.cancelled())

    async def test_motion_history_outlives_stream_but_not_camera_identity(self):
        c = self.c
        motion = t.binary.HikvisionCameraMotionBinary(c, "TEST", 1)
        for state in ("inactive", "invalid"):
            t.alarm.apply_alert(c, ET.fromstring(message("VMD", state)))
        self.assertIsNone(motion.extra_state_attributes["last_motion_at"])
        t.alarm.apply_alert(c, ET.fromstring(message("VMD")))
        stamp = motion.extra_state_attributes["last_motion_at"]
        self.assertTrue(stamp)
        c._alarm_states.clear()
        self.assertFalse(motion.available)
        self.assertEqual(motion.extra_state_attributes["last_motion_at"], stamp)
        c._invalidate_observations("1")
        self.assertIsNone(motion.extra_state_attributes["last_motion_at"])
        c.observed_camera("1")["online"] = False
        t.alarm.apply_alert(c, ET.fromstring(message("VMD")))
        self.assertIsNone(motion.extra_state_attributes["last_motion_at"])

    async def test_history_bounds_and_snapshots(self):
        for n in range(56):
            t.alarm.apply_alert(self.c, ET.fromstring(message(f"Notice{n}")))
            if n == 0:
                first = self.stream.extra_state_attributes
        current = self.stream.extra_state_attributes
        history = current["alarm_recent_messages"]
        self.assertEqual(current["alarm_messages_received"], 56)
        self.assertEqual(current["alarm_events_applied"], 0)
        self.assertEqual(len(history), 50)
        self.assertEqual([history[0]["type"], history[-1]["type"]], ["Notice55", "Notice6"])
        self.assertEqual(len(first["alarm_recent_messages"]), 1)
        self.assertEqual(first["alarm_recent_messages"][0]["result"], "unsupported_type")
        self.assertIn("alarm_recent_messages", self.stream._unrecorded_attributes)

    async def test_history_only_contains_bounded_fields_and_no_raw_payload(self):
        xml = ET.fromstring("""
            <EventNotificationAlert>
              <eventType>rtsp://secret@example.org</eventType>
              <channelID>999999999999999</channelID><eventState>secret</eventState>
              <eventDescription>private text</eventDescription>
            </EventNotificationAlert>""")
        t.alarm.apply_alert(self.c, xml)
        item = self.stream.extra_state_attributes["alarm_recent_messages"][0]
        self.assertEqual(set(item), {"received", "type", "state", "channel", "result"})
        self.assertEqual(item["type"], "Unknown")
        self.assertIsNone(item["state"])
        self.assertIsNone(item["channel"])
        self.assertNotIn("secret", str(item))
        self.assertNotIn("private", str(item))

    async def test_rejected_messages_explain_why_without_changing_alarm_states(self):
        for raw in [message("VMD", "pending"), message("IO", port="bad"),
                    message("VMD").replace(b">1</channelID>", b">99</channelID>")]:
            t.alarm.apply_alert(self.c, ET.fromstring(raw))
        attrs = self.stream.extra_state_attributes
        self.assertEqual([m["result"] for m in attrs["alarm_recent_messages"]],
                         ["unknown_channel", "invalid_input", "invalid_state"])
        self.assertEqual(attrs["alarm_events_applied"], 0)
        self.assertIsNone(attrs["last_event_type"])

    async def test_history_respects_recorder_mismatch(self):
        self.c.recorder_mismatch = True
        t.alarm.apply_alert(self.c, ET.fromstring(message("VMD")))
        self.assertEqual(self.stream.extra_state_attributes["alarm_recent_messages"], [])

    async def test_connection_counts_ignore_unknown_messages_and_reset_at_disconnect(self):
        c = self.c
        c.verify_ssl = True
        c.digest = NS(async_get_authorization=AsyncMock(return_value="fake"))
        c.session = MagicMock()
        response = c.session.get.return_value.__aenter__.return_value
        response.status = 200
        observed = []

        async def chunks(size):
            yield message("unknown") + message("VMD") + message("IO", port=3)
            observed.append(self.stream.extra_state_attributes)

        response.content.iter_chunked = chunks
        with patch.object(t.alarm.asyncio, "sleep", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await t.alarm.listen(c)
        history = observed[0]["alarm_recent_messages"]
        self.assertEqual([m["type"] for m in history], ["IO", "VMD", "unknown"])
        self.assertEqual([m["result"] for m in history], ["applied", "applied", "unsupported_type"])
        self.assertEqual(history[0]["channel"], "3")
        self.assertEqual(history[0]["received"], observed[0]["last_event_at"])
        self.assertEqual(self.stream.extra_state_attributes["alarm_recent_messages"], [])
        self.assertEqual(observed[0]["alarm_messages_received"], 3)
        self.assertEqual(observed[0]["alarm_events_applied"], 2)
        self.assertEqual(observed[0]["last_event_channel"], "3")
        self.assertIsNotNone(observed[0]["stream_connected_at"])
        self.assertFalse(self.stream.is_on)
        self.assertIsNone(self.stream.extra_state_attributes["last_event_at"])
        self.assertEqual(self.stream.extra_state_attributes["alarm_events_applied"], 0)
        self.assertNotIn("motion_1", c._alarm_states)
