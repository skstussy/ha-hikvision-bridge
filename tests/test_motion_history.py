"""Offline motion archive, coverage, privacy and recording lookup checks."""

import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import test_integration as t


class MotionHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.zone = timezone(timedelta(hours=2))
        self.now = datetime(2026, 12, 15, 12, 0, tzinfo=self.zone)
        self.store = Mock(async_load=AsyncMock(return_value=None), async_save=AsyncMock())
        self.history = t.m.MotionHistory(self.store)
        await self.history.async_load()
        self.cams = {"1": {"serial_number": "camera-physical-id"}, "2": {"ip_address": "example.invalid"}}
        self.history.observe(self.cams, True, self.now)
        local = patch.object(t.m.dt_util, "as_local", lambda dt: dt.astimezone(self.zone), create=True)
        local.start()
        self.addCleanup(local.stop)

    def report(self, seconds, post=None, active=True, event_time=None):
        self.history.report("1", (self.now + timedelta(seconds=seconds)).isoformat(), active, post, event_time)

    def today(self):
        return self.history.summaries["1"]["motion_days"][0]["count"]

    def test_ongoing_posts_clear_and_missing_stop(self):
        self.report(0, 1)
        self.report(8, 2)
        self.report(60, 3)
        self.assertEqual(self.today(), 1)
        self.report(62, 1)
        self.report(64, 1)
        self.assertEqual(self.today(), 2)
        self.report(65, active=False)
        self.report(66)
        self.report(95)
        self.report(125)
        self.assertEqual(self.today(), 4)
        self.assertEqual(self.history.summaries["2"]["motion_days"][0]["count"], 0)

    def test_repeated_first_posts_from_walk_and_timeout(self):
        for sec in (0, 21, 22, 23):
            self.report(sec, 1)
        self.assertEqual(self.today(), 2)
        events = self.history.page("1", "2026-12-15", 0)["events"]
        self.assertEqual(events[0]["time"] - events[1]["time"], 21)
        self.history.close_event("1")
        self.report(55, 2)
        self.assertEqual(self.today(), 3)

    def test_midnight_retention_and_unobserved_days(self):
        self.report(0)
        self.history.observe(self.cams, True, self.now.replace(hour=23, minute=59) + timedelta(minutes=1))
        self.assertEqual(self.today(), 0)
        self.history.observe(self.cams, True, self.now + timedelta(days=29))
        rows = self.history.summaries["1"]["motion_days"]
        self.assertEqual(len(rows), 30)
        self.assertIsNone(rows[1]["count"])
        self.assertEqual(rows[-1]["count"], 1)
        self.history.observe(self.cams, True, self.now + timedelta(days=30))
        self.assertIsNone(self.history.page("1", "2026-12-15", 0))

    def test_local_day_and_replay_offset(self):
        self.now = self.now.replace(hour=0, minute=1)
        self.report(0, event_time="2026-12-14T21:59:30Z")
        self.report(31, event_time="2025-01-01T00:00:00Z")
        self.report(62, event_time="broken")
        rows = self.history.page("1", "2026-12-15", 0)["events"]
        self.assertEqual(rows[2]["playback"], rows[2]["time"] - 90)
        self.assertTrue(all(e["playback"] == e["time"] for e in rows[:2]))

    def test_baseline_needs_three_complete_same_weekdays_through_current_minute(self):
        for weeks in (4, 3, 2, 1):
            day = (self.now - timedelta(weeks=weeks)).date().isoformat()
            self.history.channels["1"]["days"][day] = {
                "coverage": (1 << (288 if weeks < 3 else 80)) - 1,
                "events": [int((self.now - timedelta(weeks=weeks) + timedelta(hours=h)).timestamp())
                           for h in (-2, -1, 1, 2, 3, 4, 5, 6)]}
        for i in range(4):
            self.report(i*31)
        self.assertIsNone(self.history.summaries["1"]["typical_by_now"])
        self.history.channels["1"]["days"]["2026-11-24"]["coverage"] = (1 << 288) - 1
        self.history.observe(self.cams, True, self.now + timedelta(minutes=2))
        result = self.history.summaries["1"]
        self.assertEqual((result["typical_by_now"], result["sample_days"], result["unusual_threshold"]), (2, 3, 5))
        self.assertFalse(result["more_than_usual"])
        self.report(130)
        self.assertTrue(self.history.summaries["1"]["more_than_usual"])

    async def test_reload_storage_and_identity_change(self):
        self.report(2)
        self.store.async_delay_save.assert_called_once()
        await self.history.async_flush()
        saved = self.store.async_save.call_args.args[0]
        self.assertIsInstance(saved["channels"]["1"]["days"]["2026-12-15"]["coverage"], str)
        self.assertNotIn("camera-physical-id", str(saved))
        self.assertNotIn("example.invalid", str(saved))
        self.report(45)
        self.store.async_load.return_value = saved
        restored = t.m.MotionHistory(self.store)
        await restored.async_load()
        restored.observe(self.cams, False, self.now)
        self.assertEqual(restored.summaries["1"]["motion_days"][0]["count"], 1)
        self.assertFalse(restored.summaries["1"]["monitoring"])
        self.cams["1"]["serial_number"] = "replacement"
        restored.observe(self.cams, True, self.now)
        self.assertEqual(restored.summaries["1"]["motion_days"][0]["count"], 0)
        self.assertIsNone(restored.summaries["1"]["last_motion_at"])

    async def test_entity_scoped_read_permission_and_paging(self):
        for n in range(16):
            self.report(31*n)
        c = NS(entities={"camera.demo": NS(_cam_id="1")}, recorder_mismatch=False,
               observed_camera=lambda ch:self.cams[ch], motion_history=self.history, get_debug_events=Mock())
        hass = NS(data={t.m.DOMAIN: {"entry": c}})
        connection = Mock()
        msg = {"id": 7, "entity_id": "camera.demo", "day": "2026-12-15"}
        connection.user.permissions.check_entity.return_value = False
        with self.assertRaises(PermissionError):
            await t.ws.async_handle_motion_history(hass, connection, msg)
        connection.user.permissions.check_entity.return_value = True
        await t.ws.async_handle_motion_history(hass, connection, msg)
        first = connection.send_result.call_args.args[1]
        await t.ws.async_handle_motion_history(hass, connection, dict(msg, offset=12))
        second = connection.send_result.call_args.args[1]
        self.assertEqual((first["total"],len(first["events"]),len(second["events"])),(16,12,4))
        self.assertGreater(first["events"][-1]["time"], second["events"][0]["time"])
        c.recorder_mismatch = True
        await t.ws.async_handle_motion_history(hass, connection, msg)
        connection.send_error.assert_called_once()

    async def test_live_alert_updates_new_sensor_and_rejects_unverified_events(self):
        c = NS(entry=NS(entry_id="A"), observed_camera=lambda ch:self.cams[ch],
               motion_history=self.history, _motion_timers={}, _alarm_states={"stream_connected":True}, video=Mock(),
               entry_state="ready", recorder_mismatch=False, last_motion_at={}, async_update_listeners=Mock())
        c.data = {"alarm_states":c._alarm_states}
        motion = t.sensor.HikvisionMotionTodaySensor(c, "demo", "1")
        xml = ET.fromstring("<a><eventType>VMD</eventType><eventState>active</eventState>"
                            "<channelID>1</channelID><activePostCount>1</activePostCount></a>")
        self.cams["1"]["identity_uncertain"] = True
        t.alarm.apply_alert(c, xml)
        self.assertEqual(motion.native_value, 0)
        self.cams["1"]["identity_uncertain"] = False
        with patch.object(t.alarm, "datetime") as clock:
            clock.now.return_value = self.now
            t.alarm.apply_alert(c, xml)
        self.assertEqual(motion.native_value, 1)
        self.assertEqual(c._alarm_states["alarm_recent_messages"][0]["post"], 1)
        self.assertEqual(motion.extra_state_attributes["bridge_role"], "motion_today")
        self.assertNotIn("events", str(motion.extra_state_attributes))
