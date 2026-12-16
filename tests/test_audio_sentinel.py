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

    async def test_intercom_only_filters_speech_on_the_talking_camera(self):
        await self.s.select_channels(["1", "4"])
        await self.start(2)
        owners = {cam: self.c.audio.native_owner(cam) for cam in ("1", "4")}
        self.classifier.classify.return_value = {"speech": 0.95, "birdsong": 0.9}
        self.c.sentinel_history = Mock()
        self.s.note_talk("1", "rev1")
        await self.send(["1", "4"])
        await until(lambda: len(self.s.listening()) == 2)
        detected = {(a.args[1]["channel"], a.args[1]["label"]) for a in self.c.hass.bus.async_fire.call_args_list}
        self.assertEqual(detected, {("1", "birdsong"), ("4", "speech"), ("4", "birdsong")})
        self.assertEqual(self.c.sentinel_history.record.call_count, 3)
        self.assertEqual(self.c.audio.get_state("1")["classifier_label"], "birdsong")
        self.assertEqual(owners, {cam: self.c.audio.native_owner(cam) for cam in owners})
        self.assertFalse(self.s._guard_speech("1", "replacement"))
        self.assertEqual(self.s.dropped, 0)

    async def test_delayed_intercom_window_and_speech_recovery(self):
        await self.s.select_channels(["1"])
        await self.start(1)
        self.classifier.classify.return_value = {"speech": 0.91}
        self.s.note_talk("1", "rev1")
        self.s.feed("1", [0]*model.WINDOW)
        # Expire before the worker starts. Only the queued window is protected.
        self.s._speech_until["1"] = ("rev1", 0)
        await until(lambda: self.s.analysed == 1)
        self.c.hass.bus.async_fire.assert_not_called()
        self.assertFalse(self.c.audio.get_state("1")["classifier_current"])
        self.s.feed("1", [0]*self.s._hop)
        await until(lambda: self.s.analysed == 2)
        self.assertEqual(self.s.last["label"], "speech")
        self.c.hass.bus.async_fire.assert_called_once()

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

    async def test_slow_model_reduces_overlap_and_recovers(self):
        await self.start()
        # Only two of eight microphones have supplied audio. At 300 ms per
        # inference the existing 480 ms cadence overloads a single worker.
        for cam in ("1", "4"):
            self.s.sessions[cam]["fed"] = 100
        for _ in range(8):
            self.s._record_timing(100, 100, 100, 100.30, 100.30)
        self.assertEqual(self.s.summary()["sentinel_diagnostics"]["step_ms"], 660)
        self.assertGreaterEqual(self.s._hop, 2 * 4800)
        self.assertLessEqual(self.s._hop, model.WINDOW)
        self.s.feed("1", list(range(model.WINDOW)))
        first = self.s.pending.pop("1")[2]
        self.s.feed("1", list(range(model.WINDOW, model.WINDOW + self.s._hop)))
        second = self.s.pending.pop("1")[2]
        self.assertEqual(first[self.s._hop:], second[:-self.s._hop])
        self.assertEqual(self.s.dropped, 0)
        for _ in range(32):
            self.s._record_timing(103, 103, 103, 103.01, 103.01)
        self.assertEqual(self.s._hop, model.HOP)

    async def test_two_microphones_keep_up_with_a_sudden_slowdown(self):
        await self.start()
        # Deliver 20 ms blocks to two synchronized taps. Drive the single
        # worker with a virtual clock so CPU speed cannot affect this test.
        clock = 0
        work = None
        counts = {"1": 0, "4": 0}
        with patch.dict(self.s.feed.__globals__, time=NS(perf_counter=lambda: clock / 1000)):
            for clock in range(0, 32000, 10):
                if work and clock >= work[1]:
                    start, end, queued = work
                    self.s._record_timing(queued, start / 1000, start / 1000, end / 1000, end / 1000)
                    work = None
                if clock % 20 == 0:
                    for cam in counts:
                        self.s.feed(cam, [0] * 320)
                if work is None and self.s.pending:
                    cam = next(iter(self.s.pending))
                    _, _, _, queued = self.s.pending.pop(cam)
                    counts[cam] += 1
                    cost = 450 if 10000 <= clock < 20000 else 180
                    work = clock, clock + cost, queued
        self.assertLessEqual(self.s.dropped, 2)
        self.assertLessEqual(abs(counts["1"] - counts["4"]), 1)
        self.assertGreaterEqual(min(counts.values()), 48)
        self.assertEqual(self.s._hop, model.HOP)

    async def test_step_increase_trims_only_previously_queued_audio(self):
        await self.start()
        self.s.feed("1", list(range(model.WINDOW + 100)))
        first = self.s.pending.pop("1")[2]
        self.s._hop = model.WINDOW
        self.s.feed("1", list(range(model.WINDOW + 100, 2 * model.WINDOW)))
        second = self.s.pending.pop("1")[2]
        self.assertEqual(first + second, list(range(2 * model.WINDOW)))

        self.s._hop = model.HOP
        self.s.feed("1", [1] * model.WINDOW)
        self.s.pending.pop("1")
        self.s.capture_gap("1")
        self.s.feed("1", [2] * 100)
        self.s._hop = model.WINDOW
        self.s.feed("1", [3] * (model.WINDOW - 100))
        self.assertEqual(self.s.pending.pop("1")[2], [2] * 100 + [3] * (model.WINDOW - 100))

    async def test_no_gaps_even_when_worker_cannot_keep_up(self):
        await self.start()
        for session in self.s.sessions.values():
            session["fed"] = 0
        for _ in range(8):
            self.s._record_timing(0, 0, 0, .4, .4)
        self.assertEqual(self.s._hop, model.WINDOW)
        self.s.feed("1", [0] * (model.WINDOW * 2))
        self.assertEqual(self.s.dropped, 1)
        await self.s.stop()
        await self.start()
        self.assertEqual(self.s._hop, model.HOP)

    async def test_capture_gap_never_stitches_discontinuous_samples(self):
        await self.start()
        self.s.feed("1", [1] * (model.WINDOW - 1))
        self.s.capture_gap("1")
        self.s.feed("1", [2])
        self.assertFalse(self.s.pending)
        self.s.feed("1", [2] * (model.WINDOW - 1))
        self.assertEqual(self.s.pending["1"][2], [2] * model.WINDOW)

    async def test_audio_only_rtsp_request_and_buffered_startup(self):
        await self.start()
        args = asyncio.create_subprocess_exec.call_args.args
        self.assertLess(args.index("-allowed_media_types"), args.index("-i"))
        self.assertEqual(args[args.index("-allowed_media_types") + 1], "audio")
        self.assertEqual(args[args.index("-map") + 1], "0:a:0")
        audio = self.c.audio
        state = audio.get_state("1")
        size = audio.get_config("1")["native_chunk_size"]
        # All twelve reads complete in one event loop turn unless capture yields.
        audio._native_processes["1"].stdout.feed_data(b"\x02\x00" * (6 * size))
        await until(lambda: state["native_stream_frames"] >= 12)
        await asyncio.sleep(0)
        self.assertEqual(state["native_stream_dropped_chunks"], 0)
        self.assertEqual(state["sample_count"], 6 * size)

    async def test_blocked_consumer_still_bounds_latency_and_reports_capture_loss(self):
        await self.start()
        audio = self.c.audio
        state = audio.get_state("1")
        size = audio.get_config("1")["native_chunk_size"]
        blocked = asyncio.Event()
        async def slow(*args, **kwargs):
            await blocked.wait()
        with patch.object(self.c, "async_ingest_audio_samples", side_effect=slow):
            audio._native_processes["1"].stdout.feed_data(b"\x01\x00" * (8 * size))
            await until(lambda: state["native_stream_frames"] >= 16)
            self.assertEqual(state["native_stream_dropped_chunks"], 7)
            await asyncio.wait_for(self.s.stop(), 2)
        self.assertFalse(audio._native_processes)

    async def test_setup_warning_redacts_recorder_details(self):
        await self.start()
        audio = self.c.audio
        stderr = asyncio.StreamReader()
        stderr.feed_data(b"rtsp://secret@camera method SETUP failed: 461 Unsupported Transport\n")
        stderr.feed_eof()
        await audio._consume_ffmpeg_stderr("1", NS(stderr=stderr))
        self.assertEqual(audio.get_state("1")["native_stream_error"], "RTSP setup failed")

    async def test_shared_refresh_preserves_both_binary_edges(self):
        await self.start()
        seen = []
        entity = t.binary.HikvisionCameraAudioClippingBinary(self.c, "TEST", "1")
        entity.async_on_remove = Mock()
        entity.async_write_ha_state = lambda: seen.append(entity.is_on)
        with patch.object(t.binary.BaseCameraBinary, "async_added_to_hass", AsyncMock(), create=True):
            await entity.async_added_to_hass()
        remove, = entity.async_on_remove.call_args.args
        self.c.async_update_listeners.reset_mock()
        for cam in self.s.sessions:
            await self.c.async_ingest_audio_samples(cam, [0] * 16)
        for sample in (32767, 0):
            await self.c.async_ingest_audio_samples("1", [sample] * 16)
        self.assertEqual(seen, [True, False])
        self.c.async_update_listeners.assert_called_once()
        remove()
        await self.c.async_ingest_audio_samples("1", [32767] * 16)
        self.assertEqual(seen, [True, False])

    async def test_native_pcm_matches_signed_service_samples(self):
        audio = self.c.audio
        audio.set_enabled("1", True)
        audio.set_enabled("2", True)
        native = audio._decode_pcm16le(b"\x00\x80\xff\xff\x01\x00\xff\x7f\x01")
        self.assertEqual(list(native), [-32768, -1, 1, 32767])
        a = audio.ingest_samples("1", native)
        b = audio.ingest_samples("2", list(native))
        for key in ("level", "peak", "baseline", "voice_detected", "clipping", "sample_count"):
            self.assertEqual(a[key], b[key])

    async def test_ffmpeg_recovery_requires_audio_and_retains_safe_diagnostics(self):
        await self.start()
        audio = self.c.audio
        state = audio.get_state("1")
        self.c._push_debug_event = Mock()
        stderr = asyncio.StreamReader(limit=64)
        stderr.feed_data(b"secret" * 20 + b"\nrtsp://secret@camera invalid data\nRTP: missed 5 packets\n")
        stderr.feed_eof()
        await audio._consume_ffmpeg_stderr("1", NS(stderr=stderr))
        self.assertEqual(state["native_stream_error"], "Missing or damaged stream packets")
        self.assertNotIn("secret", str(self.c._push_debug_event.call_args_list))
        await self.send(["1"], 78400)
        self.assertTrue(state["native_stream_error"])
        await self.send(["1"], 1600)
        await until(lambda: state["native_stream_error"] is None)
        attrs = t.sensor.HikvisionCameraAudioStreamStatusSensor(self.c, "TEST", "1").extra_state_attributes
        self.assertEqual(attrs["native_stream_warning_count"], 3)
        self.assertTrue(attrs["native_stream_last_warning_at"])
        self.assertEqual(attrs["native_stream_last_warning"], "Missing or damaged stream packets")
        self.assertNotIn("secret", str(attrs))
        await self.s.stop()
        await self.start()
        self.assertEqual(state["native_stream_warning_count"], 0)

    async def test_ffmpeg_warning_cannot_replace_terminal_failure(self):
        await self.start()
        state = self.c.audio.get_state("1")
        state.update(native_stream_status="error", native_stream_error="Audio stream ended")
        stderr = asyncio.StreamReader()
        stderr.feed_data(b"401 Unauthorized rtsp://secret@camera\n")
        stderr.feed_eof()
        await self.c.audio._consume_ffmpeg_stderr("1", NS(stderr=stderr))
        self.assertEqual(state["native_stream_error"], "Audio stream ended")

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

    async def test_diagnostics_count_replaced_windows_and_reset_on_restart(self):
        await self.start()
        self.s.feed("1", [0] * (model.WINDOW + 2 * model.HOP))
        snapshot = self.s.summary()
        info = snapshot["sentinel_diagnostics"]
        self.assertEqual(snapshot["sentinel_dropped"], 2)
        self.assertEqual(info, {"windows": 3, "analysed": 0, "pending": 1, "timing_samples": 0})
        await until(lambda: self.s.summary()["sentinel_diagnostics"]["analysed"] == 1)
        done = self.s.summary()["sentinel_diagnostics"]
        self.assertEqual(done["pending"], 0)
        self.assertEqual(done["timing_samples"], 1)
        for name in ("model_ms", "executor_wait_ms", "resume_ms", "queue_ms"):
            self.assertGreaterEqual(done[name], 0)
        await self.s.stop()
        await self.start()
        reset = self.s.summary()["sentinel_diagnostics"]
        self.assertEqual(reset, {"windows": 0, "analysed": 0, "pending": 0, "timing_samples": 0})
        self.assertEqual(self.s.summary()["sentinel_dropped"], 0)

    async def test_diagnostics_separate_scheduling_from_model_time(self):
        self.s._record_timing(0, 1, 2, 3, 4)
        for _ in range(32):
            self.s._record_timing(0, .1, .102, .134, .14)
        info = self.s.summary()["sentinel_diagnostics"]
        self.assertEqual(info["timing_samples"], 32)
        self.assertEqual(info["analysed"], 33)
        self.assertEqual(info["queue_ms"], 100)
        self.assertEqual(info["executor_wait_ms"], 2)
        self.assertEqual(info["model_ms"], 32)
        self.assertEqual(info["resume_ms"], 6)

    async def test_subset_survives_restart_and_ignores_new_channels(self):
        self.c.entry.options["audio_sentinel_channels"] = ["2", "7"]
        self.s = self.c.sentinel = t.m.AudioSentinel(self.c)
        self.addAsyncCleanup(self.s.stop)
        await self.start(2)
        self.assertEqual(set(self.s.sessions), {"2", "7"})
        self.assertEqual(self.s.summary()["sentinel_total"], 2)
        self.assertEqual(self.s.summary()["sentinel_missing"], ["2", "7"])
        await self.send(["2"])
        await until(lambda: self.s.summary()["sentinel_listening"] == ["2"])
        self.assertEqual(self.s.summary()["sentinel_missing"], ["7"])
        await self.s.select_channels("all")
        await until(lambda: len(self.s.sessions) == 8)
        self.assertEqual(self.s.summary()["sentinel_channels"], "all")

    async def test_changing_subset_keeps_shared_taps_and_releases_removed_ones(self):
        await self.c.async_start_native_audio_stream("1", enable_classifier=False)
        await self.start()
        original = self.c.audio.native_owner("1")
        retained = self.c.audio.native_owner("4")
        await self.s.select_channels(["4"])
        self.assertEqual(list(self.s.sessions), ["4"])
        self.assertEqual(set(self.c.audio._native_tasks), {"1", "4"})
        self.assertIs(original, self.c.audio.native_owner("1"))
        self.assertFalse(self.c.audio.get_state("1")["classifier_enabled"])
        self.assertIs(retained, self.c.audio.native_owner("4"))
        await self.s._reconcile()
        self.assertEqual(list(self.s.sessions), ["4"])

    async def test_removed_camera_cannot_publish_inflight_result(self):
        await self.start()
        gate = asyncio.Event()
        entered = asyncio.Event()
        async def hold(fn, *args):
            entered.set()
            await gate.wait()
            return fn(*args)
        self.c.hass.async_add_executor_job = hold
        self.s.feed("1", [0] * model.WINDOW)
        await asyncio.wait_for(entered.wait(), 2)
        await self.s.select_channels(["2"])
        gate.set()
        self.s.feed("2", [0] * model.WINDOW)
        await until(lambda: self.classifier.classify.call_count == 2)
        self.assertEqual([call.args[1]["channel"] for call in self.c.hass.bus.async_fire.call_args_list], ["2"])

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

    async def test_subset_validates_before_writing_and_deduplicates(self):
        handler, schema = self.registered["audio_sentinel"]
        service = NS(lock=asyncio.Lock(), start=Mock(), stop=AsyncMock(), select_channels=AsyncMock())
        self.coordinator.sentinel = service
        self.hass.config_entries = NS(async_update_entry=Mock())
        self.hass.auth = NS(async_get_user=AsyncMock(return_value=NS(is_admin=True, is_active=True)))
        async def apply(channels):
            await handler(NS(context=NS(user_id="user"), service="audio_sentinel",
                             data=schema({"enabled": True, "channels": channels})))
        for bad in ([], ["42"], ["1", "42"]):
            with self.assertRaises(t.release.services.ServiceValidationError):
                await apply(bad)
        self.hass.config_entries.async_update_entry.assert_not_called()
        service.start.assert_not_called()
        await apply([1, "1"])
        service.select_channels.assert_awaited_once_with(["1"])
        self.assertEqual(self.hass.config_entries.async_update_entry.call_args.kwargs["options"]
                         ["audio_sentinel_channels"], ["1"])
        await apply("all")
        service.select_channels.assert_awaited_with("all")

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
