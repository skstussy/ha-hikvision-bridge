"""Sound notifications, persisted daily summaries, controls and access checks."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

import test_integration as t
from test_video import load_video_modules

model, = load_video_modules(("audio_model",))


class SoundHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.zone = timezone(timedelta(hours=2))
        self.now = datetime(2026, 12, 15, 12, 0, tzinfo=self.zone)
        self.enterContext(patch.object(t.m.dt_util, "as_local", lambda d: d.astimezone(self.zone), create=True))
        self.store = Mock(async_load=AsyncMock(return_value=None), async_save=AsyncMock())
        self.history = t.m.SentinelHistory(self.store)
        await self.history.async_load()
        self.cams = {"1": {"serial_number": "private-id"}, "2": {"serial_number": "second"}}
        self.history.observe(self.cams, ["1"], self.now)

    def record(self, label="speech", seconds=0):
        self.history.record("1", self.now.timestamp()+seconds, label, 0.8721)

    async def test_quiet_excluded_and_simultaneous_sounds(self):
        stats = self.history.summaries
        self.assertEqual(stats["1"]["sentinel_days"][0]["count"], 0)
        self.assertIsNone(stats["2"]["sentinel_days"][0]["count"])
        self.record()
        self.record("birdsong")
        self.assertEqual(stats["1"]["sound_counts"], {"speech":1, "birdsong":1})
        self.assertEqual(stats["1"]["sentinel_days"][0]["count"], 2)
        page = self.history.page("1","2026-12-15",0)
        self.assertEqual(page["events"][0], dict(label="birdsong", confidence=0.8721,
            playback=int(self.now.timestamp()), time=int(self.now.timestamp())))

    async def test_restart_rollover_expiry_and_replacement(self):
        self.record()
        await self.history.async_flush()
        saved = self.store.async_save.call_args.args[0]
        self.assertNotIn("private-id", str(saved))
        self.record("cough", 20)
        self.store.async_load.return_value = saved
        history = t.m.SentinelHistory(self.store)
        await history.async_load()
        history.observe(self.cams, [], self.now+timedelta(hours=12))
        self.assertEqual(history.page("1","2026-12-15",0)["total"], 1)
        self.assertEqual(history.summaries["1"]["sound_counts"], {})
        history.observe(self.cams, [], self.now+timedelta(days=30))
        self.assertIsNone(history.page("1","2026-12-15",0))
        self.history.observe({"1":{"serial_number":"new"}}, ["1"], self.now)
        self.assertEqual(self.history.page("1","2026-12-15",0)["total"], 0)

    async def test_details_are_bounded_without_losing_daily_counts(self):
        self.history.detail_limit = 15
        for n in range(18):
            self.record(seconds=n*12)
        page = self.history.page("1","2026-12-15",12)
        self.assertEqual((page["retained"],page["total"],len(page["events"])),(15,18,3))
        self.assertEqual(page["sound_counts"], {"speech":18})
        self.assertEqual(page["events"][-1]["time"], self.now.timestamp()+36)

    async def test_sensor_and_history_permission(self):
        c = NS(entities={"camera.test":NS(_cam_id="1")}, recorder_mismatch=False,
               sentinel_history=self.history, get_debug_events=Mock(),
               observed_camera=lambda ch:self.cams[ch], entry=NS(entry_id="entry"),
               sentinel=NS(listening=lambda:["1"]))
        self.record()
        sensor = t.sensor.HikvisionSentinelTodaySensor(c,"demo","1")
        self.assertEqual(sensor.native_value,1)
        self.assertTrue(sensor.extra_state_attributes["monitoring"])
        hass = NS(data={t.m.DOMAIN:{"entry":c}})
        msg = dict(id=1,entity_id="camera.test",day="2026-12-15")
        conn = Mock()
        conn.user.permissions.check_entity.return_value=False
        with self.assertRaises(PermissionError):
            await t.ws.async_handle_sentinel_history(hass,conn,msg)
        conn.user.permissions.check_entity.return_value=True
        await t.ws.async_handle_sentinel_history(hass,conn,msg)
        self.assertEqual(conn.send_result.call_args.args[1]["events"][0]["label"],"speech")
        self.cams["1"]["identity_uncertain"]=True
        await t.ws.async_handle_sentinel_history(hass,conn,msg)
        conn.send_error.assert_called_once()

    async def test_filter_precedes_notification_and_cooldown(self):
        fixture = t.IntegrationTests()
        await fixture.asyncSetUp()
        c = fixture.c
        c.data["cameras"]=[{"id":"1","name":"Garden"}]
        c.sentinel_history=self.history
        c.entry.options["audio_sentinel_sounds"]=["cough"]
        s=t.m.AudioSentinel(c)
        c.audio.ensure_camera("1")
        state = c.audio.get_state("1")
        session = {"state":state, "cooldown":{}}
        s.sessions["1"]=session
        self.addCleanup(s._cancel_expiry,session)
        self.enterContext(patch("time.time",return_value=self.now.timestamp()))
        for _ in range(2):
            s._publish("1",session,{"speech":1.0,"cough":0.96})
        self.assertEqual(self.history.summaries["1"]["sound_counts"],{"cough":1})
        self.assertEqual(state["classifier_label"],"cough")
        s.select_sounds(["dog_bark"])
        self.assertFalse(state["classifier_current"])
        self.assertFalse(s.last)
        s._publish("1",session,{"speech":1.0})
        self.assertEqual(self.history.summaries["1"]["sound_counts"],{"cough":1})

    async def test_catalog_and_default_template(self):
        self.assertEqual(len(model.DEFAULT_SOUNDS),30)
        self.assertEqual(len(model.SOUNDS),60)
        self.assertNotIn("helicopter",model.DEFAULT_SOUNDS)
        self.assertTrue(all(0<=i<521 for group in model.SOUNDS.values() for i in group))


class SoundSettingsTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = t.release.ServiceTests.asyncSetUp

    async def test_sound_only_changes_do_not_start_or_stop_monitoring(self):
        handler, schema = self.registered["audio_sentinel"]
        service = NS(lock=asyncio.Lock(), start=Mock(), stop=AsyncMock(), select_sounds=Mock())
        self.coordinator.sentinel = service
        self.hass.config_entries=NS(async_update_entry=Mock())
        self.hass.auth=NS(async_get_user=AsyncMock(return_value=NS(is_admin=True,is_active=True)))
        async def save(value):
            await handler(NS(context=NS(user_id="user"), service="audio_sentinel",data=schema({"sounds":value})))
        for bad in ([],["not_a_sound"]):
            with self.assertRaises(t.release.services.ServiceValidationError):
                await save(bad)
        update = self.hass.config_entries.async_update_entry
        update.assert_not_called()
        await save(["speech","cough","speech"])
        self.assertEqual(update.call_args.kwargs["options"]["audio_sentinel_sounds"],["cough","speech"])
        await save("default")
        self.assertNotIn("audio_sentinel_sounds",update.call_args.kwargs["options"])
        service.select_sounds.assert_called_with(model.DEFAULT_SOUNDS)
        service.start.assert_not_called()
        service.stop.assert_not_awaited()
