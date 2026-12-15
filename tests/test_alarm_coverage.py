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
