"""Run the native PCM pipeline without connecting to a camera or downloading a model."""

import asyncio
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

import test_integration as t
from test_video import load_video_modules

model, = load_video_modules(("audio_model",))


async def until(condition):
    async with asyncio.timeout(4):
        while not condition():
            await asyncio.sleep(0.005)


class SentinelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fixture = t.IntegrationTests()
        await fixture.asyncSetUp()
        c = self.c = fixture.c
        c.data["cameras"] = [
            {"id":str(i), "name":f"Garden {i}", "online":True, "identity_revision":f"rev{i}",
             "stream_profile_resolved":"sub", "stream_profile_map":{
                 "sub":{"stream_id":f"{i}02","audio_enabled":True},
                 "main":{"stream_id":f"{i}01","audio_enabled":True},
             }} for i in range(1,9)
        ]
        c.entry.async_create_background_task = lambda hass, coro, name: asyncio.create_task(coro)
        c.hass.config = NS(path=lambda *args:"unused")
        self.s = c.sentinel = t.m.AudioSentinel(c)
        self.classifier = NS(classify=Mock(return_value={"birdsong":0.94, "rain":0.1}))
        self.loader = self.enterContext(patch.dict(self.s._run.__globals__, load_model=lambda _:self.classifier))
        async def spawn(*args, **kwargs):
            return NS(returncode=None, stdout=asyncio.StreamReader(), stderr=None,
                      terminate=Mock(), kill=Mock(), communicate=AsyncMock(), wait=AsyncMock())
        self.enterContext(patch.object(asyncio,"create_subprocess_exec",side_effect=spawn))
        self.addAsyncCleanup(c.audio.async_stop_all_native_streams)
        self.addAsyncCleanup(self.s.stop)

    async def start(self, count=8):
        self.s.start()
        await until(lambda:len(self.c.audio._native_processes)==count)

    async def send(self, channels, samples=16000):
        for n in range(0, samples, 1600):
            for cam in channels:
                self.c.audio._native_processes[cam].stdout.feed_data(b"\x02\x00"*min(1600,samples-n))
            await asyncio.sleep(0.005)

    async def test_eight_quiet_inputs_publish_once_per_camera(self):
        await self.start()
        cams = list(self.s.sessions)
        await self.send(cams)
        await until(lambda:len(self.s.summary()["sentinel_listening"])==8)
        events = self.c.hass.bus.async_fire.call_args_list
        self.assertEqual(len(events),8)
        self.assertEqual({e.args[1]["channel"] for e in events},set(cams))
        for event in events:
            name, data = event.args
            self.assertEqual(name,"ha_hikvision_bridge_audio_detected")
            self.assertEqual(data["entry_id"], "A")
            self.assertEqual(data["label"], "birdsong")
            self.assertEqual(data["confidence"],0.94)
            self.assertNotIn("samples",data)
        await self.send(cams,8000)
        await until(lambda:self.classifier.classify.call_count>=16)
        self.assertEqual(len(events),8)
        await self.s.stop()
        self.assertFalse(self.c.audio._native_processes)
        self.assertFalse(self.s.summary()["sentinel_enabled"])
        self.assertFalse(self.s.pending)
        self.assertTrue(all(not self.c.audio.get_state(cam)["enabled"] for cam in cams))

    async def test_no_audio_offline_and_uncertain_are_not_coverage(self):
        a,b,c,d = self.c.data["cameras"][:4]
        for profile in a["stream_profile_map"].values():
            profile["audio_enabled"]=False
        b["online"]=False
        c["identity_uncertain"]=True
        d["stream_profile_map"]["sub"]["audio_enabled"]=False
        await self.start(5)
        self.assertEqual(self.c.audio.get_state("4")["native_stream_id"],"401")
        self.assertEqual(self.s.summary()["sentinel_listening"],[])
        await self.send(["4"])
        await until(lambda:self.s.summary()["sentinel_listening"]==["4"])
        self.assertEqual(len(self.s.summary()["sentinel_missing"]),7)

    async def test_stop_preserves_existing_levels_only_tap(self):
        await self.c.async_start_native_audio_stream("1", enable_classifier=False)
        owner = self.c.audio.native_owner("1")
        await self.start()
        self.assertTrue(self.c.audio.get_state("1")["classifier_enabled"])
        await self.s.stop()
        self.assertIs(self.c.audio.native_owner("1"), owner)
        self.assertFalse(self.c.audio.get_state("1")["classifier_enabled"])
        self.assertEqual(list(self.c.audio._native_processes),["1"])

    async def test_sound_cooldowns_are_independent_and_threshold_is_respected(self):
        await self.start()
        session = self.s.sessions["1"]
        self.s._publish("1",session,{"birdsong":0.8,"rain":0.4})
        self.s._publish("1",session,{"birdsong":0.95,"dog_bark":0.88})
        self.assertEqual([e.args[1]["label"] for e in self.c.hass.bus.async_fire.call_args_list],
                         ["birdsong","dog_bark"])

    async def test_stopped_channel_is_not_restarted_by_reconnect(self):
        await self.start()
        self.s.pause("2")
        await self.c.async_stop_native_audio_stream("2")
        await self.s._reconcile()
        self.assertNotIn("2",self.c.audio._native_tasks)
        self.assertFalse(self.c.audio.get_state("2")["enabled"])
        self.assertFalse(self.c.audio.get_state("2")["classifier_enabled"])

    async def test_reconnect_does_not_replay_old_or_duplicate_audio(self):
        await self.start()
        first = self.c.audio.native_owner("1")
        await self.send(["1"], 8000)
        await self.c.audio.async_stop_native_stream("1")
        await self.s._reconcile()
        await until(lambda:len(self.c.audio._native_processes)==8)
        self.assertIsNot(first,self.c.audio.native_owner("1"))
        await self.send(["1"], 8000)
        self.c.hass.bus.async_fire.assert_not_called()
        await self.send(["1"], 8000)
        await until(lambda:self.c.hass.bus.async_fire.called)
        self.c.hass.bus.async_fire.assert_called_once()

    async def test_unload_stops_sentinel_before_native_teardown(self):
        await self.start()
        self.c.entry_state="unloading"
        await self.c.async_stop_alarm_stream()
        self.assertFalse(self.s.enabled)
        self.assertFalse(self.c.audio._native_tasks)

    async def test_identity_change_during_inference_drops_event(self):
        await self.start()
        def replace(window):
            self.c.data["cameras"][0]["identity_revision"]="replacement"
            return {"birdsong":0.97}
        self.classifier.classify.side_effect=replace
        await self.send(["1"])
        await until(lambda:self.classifier.classify.called)
        await asyncio.sleep(0.03)
        self.c.hass.bus.async_fire.assert_not_called()

    async def test_model_failure_does_not_open_inputs(self):
        with patch.dict(self.s._run.__globals__,load_model=Mock(side_effect=ValueError)):
            with self.assertLogs(level="WARNING"):
                self.s.start()
                await until(lambda:self.s.status=="model_error")
            self.assertFalse(self.c.audio._native_processes)
            await self.s.stop()

    def test_incompatible_weights_rejected_before_inference(self):
        with self.assertRaises(ValueError):
            model._check(b"not the model")


class SentinelServices(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = t.release.ServiceTests.asyncSetUp

    async def test_recorder_scope_persistence_and_permissions(self):
        handler, schema = self.registered["audio_sentinel"]
        service = NS(lock=asyncio.Lock(), start=Mock(), stop=AsyncMock())
        self.coordinator.sentinel=service
        self.hass.config_entries=NS(async_update_entry=Mock())
        user=NS(is_admin=False,is_active=True)
        self.hass.auth=NS(async_get_user=AsyncMock(return_value=user))
        call=NS(context=NS(user_id="user"),service="audio_sentinel",data=schema({"enabled":True}))
        with self.assertRaises(PermissionError):
            await handler(call)
        user.is_admin=True
        self.hass.data[t.m.DOMAIN]["second"]=NS()
        with self.assertRaises(t.release.services.ServiceValidationError):
            await handler(call)
        call.data["entry_id"]="entry"
        await handler(call)
        service.start.assert_called_once()
        self.assertTrue(self.hass.config_entries.async_update_entry.call_args.kwargs["options"]["audio_sentinel_enabled"])
        call.data["enabled"]=False
        await handler(call)
        service.stop.assert_awaited_once()
