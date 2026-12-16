"""Speaker playback with real decoding, offline HA and simulated NVR sockets."""
import asyncio
from io import BytesIO
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock
import wave

import test_integration as t
import test_talk as talk
from test_video import load_video_modules

mp, audio = load_video_modules(("media_player", "announcements"))
audio.FFMPEG = os.environ.get("TEST_FFMPEG", "ffmpeg")


def wav(seconds=1):
    f = BytesIO()
    with wave.open(f, "wb") as file:
        file.setnchannels(2)
        file.setsampwidth(2)
        file.setframerate(16000)
        file.writeframes(struct.pack("<hh", 5000, 5000) * (16000 * seconds))
    return f.getvalue()


async def wait_for(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


class ClipTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which(audio.FFMPEG), "Install FFmpeg for codec tests")
    def test_wav_resampling_duration_and_bad_data(self):
        self.assertEqual(len(audio.decode("wav", wav())), 16000)
        for data in (b"", wav(46), b"x" * (audio.MAX_BYTES + 1)):
            with self.assertRaises(ValueError):
                audio.decode("wav", data)

    @unittest.skipUnless(shutil.which(audio.FFMPEG), "Install FFmpeg for codec tests")
    def test_mp3(self):
        dst = subprocess.run([audio.FFMPEG, "-v", "error", "-i", "pipe:0", "-f", "mp3", "pipe:1"],
                             input=wav(), stdout=subprocess.PIPE, check=True)
        self.assertGreater(len(audio.decode("mp3", dst.stdout)), 14500)

    def test_g711_matches_card_and_pads_the_last_packet(self):
        pcm = struct.pack("<hhhhh", -32768, -16384, 0, 16384, 32767)
        for codec, samples in (("g.711ulaw", [0, 15, 255, 143, 128]),
                               ("g.711alaw", [42, 58, 213, 165, 170])):
            self.assertEqual(audio.encode(pcm, codec, 1), bytes(samples) + bytes([samples[2]]) * 1019)
            self.assertEqual(audio.encode(pcm, codec, 0), bytes([samples[2]]) * 1024)
        self.assertEqual(len(audio.chime()), 8192)

    def test_media_directory_is_enforced(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "media"
            root.mkdir()
            file = Path(d) / "private.wav"
            file.write_bytes(wav())
            with self.assertRaises(ValueError):
                audio.read_local(file, (root,))


class SpeakerTests(unittest.IsolatedAsyncioTestCase):
    cleanup_session = talk.TalkTests.cleanup_session
    send = talk.TalkTests.send

    async def asyncSetUp(self):
        await talk.TalkTests.asyncSetUp(self)
        c = self.c
        c.entry.async_create_background_task = lambda hass, coro, name: asyncio.create_task(coro)
        c.speaker_queue = self.q = audio.SpeakerQueue(c)
        self.addAsyncCleanup(self.q.stop)
        self.s = self.speaker(self.entity)
        self.s.load = AsyncMock(return_value=audio.chime())
        self.responses[talk.talk.PATH] = talk.inventory(talk.output(1001, 1), talk.output(1002, 2))

    def speaker(self, camera):
        s = mp.CameraSpeaker(self.c, "TEST", self.c.get_camera(camera._cam_id))
        s.entity_id = "media_player.test_" + s.channel
        s.hass = self.c.hass
        s.async_write_ha_state = Mock()
        return s

    async def play(self, s=None):
        await (s or self.s).async_play_media("music", audio.TEST_SOUND)

    async def test_late_discovery_and_missing_route(self):
        c = self.c
        c.async_add_listener = Mock()
        route = c.get_camera("1").pop("talk_route")
        found = []
        await mp.async_setup_entry(c.hass, c.entry, found.extend)
        self.assertFalse(found)
        discover = c.async_add_listener.call_args.args[0]
        c.get_camera("1")["talk_route"] = route
        discover()
        self.assertEqual(len(found), 1)
        self.assertTrue(found[0].available)
        c.get_camera("1").pop("talk_route")
        discover()
        self.assertFalse(found[0].available)
        c.get_camera("1")["talk_route"] = route
        discover()
        self.assertEqual(len(found), 1)

    @unittest.skipUnless(shutil.which(audio.FFMPEG), "Install FFmpeg for codec tests")
    async def test_tts_and_local_media_without_http(self):
        s = self.speaker(self.entity)
        mp.tts.async_get_media_source_audio = AsyncMock(return_value=("wav", wav()))
        self.assertEqual(len(await s.load(audio.TTS + "demo")), 16000)
        with tempfile.TemporaryDirectory() as d:
            self.c.hass.config = NS(media_dirs={"local": d})
            f = Path(d) / "demo.wav"
            f.write_bytes(wav())
            mp.media_source.async_resolve_media = AsyncMock(return_value=NS(path=f))
            self.assertEqual(len(await s.load(audio.LOCAL + "local/demo.wav")), 16000)
        for source in ("https://example.org/file", "/config/secrets.yaml", "file:///tmp/clip"):
            with self.assertRaises(ValueError):
                await s.async_play_media("music", source)
        self.dial.assert_not_awaited()

    async def test_real_packets_sentinel_and_stop(self):
        s = self.s
        await s.async_set_volume_level(0)
        await self.play()
        await self.play()
        await wait_for(lambda: s.state == "playing")
        self.assertEqual(s.extra_state_attributes["queued"], 1)
        self.writer.write.assert_called_with(b"\xff" * 1024)
        await s.async_set_volume_level(1)
        await wait_for(lambda: self.writer.write.call_count >= 3)
        self.assertNotEqual(self.writer.write.call_args.args[0], b"\xff" * 1024)
        self.assertTrue(self.c.sentinel._guard_speech("1", self.msg["revision"]))
        self.assertFalse(self.c.sentinel.enabled)
        await s.async_media_stop()
        self.assertEqual(s.state, "idle")
        self.assertFalse(self.q.pending)
        self.assertIsNone(self.c.talk_session)

    async def test_group_sequential_and_stop_only_target(self):
        self.c.data["cameras"].append({**self.c.get_camera("1"), "id": "2", "talk_route": ("1002", "g.711ulaw", "1002")})
        cam = self.c.entities["camera.other"] = t.camera.HikvisionCameraEntity(self.c, "TEST", "2")
        other = self.speaker(cam)
        other.load = AsyncMock(return_value=bytes(2048))
        await self.play()
        await self.play(other)
        await self.play()
        await wait_for(lambda: self.s.state == "playing")
        await self.s.async_media_stop()
        await wait_for(lambda: other.state == "playing")
        await wait_for(lambda: not self.q.current)
        self.assertEqual([c.args[0].split("/")[-2:] for c in self.c._send_put_xml.await_args_list],
                         [["1001","open"],["1001","close"],["1002","open"],["1002","close"]])

    async def test_talk_interrupts_and_releases_for_next_job(self):
        await self.play()
        await self.play()
        await wait_for(lambda: self.s.state == "playing")
        await self.send("start")
        self.assertIs(self.c.talk_session.owner, self.conn)
        self.assertTrue(self.s.extra_state_attributes["talk_active"])
        self.assertEqual(self.s.load.await_count, 1)
        await self.send("stop")
        await wait_for(lambda: self.s.state == "playing")
        self.assertEqual(self.s.load.await_count, 2)

    async def test_chime_checks_proxy_and_recovers_from_mapping_error(self):
        self.responses[talk.PROXY_PATH] = talk.PROXY.replace(">1001<", ">2<")
        await self.c.async_request_refresh()
        path = talk.talk.PATH + "/2"
        self.responses[path] = talk.output(1001, 8)
        await self.play()
        await wait_for(lambda: not self.q.current)
        self.assertEqual(self.s.error, talk.talk.TalkError.messages["talk_mapping"])
        self.c._send_put_xml.assert_not_awaited()
        self.responses[path] = talk.output(1001, 1)
        await self.play()
        await wait_for(lambda: self.s.state == "playing")
        self.assertIsNone(self.s.error)
        self.assertEqual(self.c._send_put_xml.await_args.args[0], path + "/open")
        await self.s.async_media_stop()
        self.assertEqual(self.c._send_put_xml.await_args.args[0], path + "/close")

    async def test_stale_route_and_removed_camera_never_play(self):
        for change in ("revision", "route", "removed"):
            original = self.c.get_camera("1")
            old = original.copy()
            await self.play()
            if change == "revision":
                original["identity_revision"] = "changed"
            elif change == "route":
                original["talk_route"] = ("777", "g.711ulaw")
            else:
                self.c.entities.clear()
            await wait_for(lambda: not self.q.current)
            self.assertTrue(self.s.error)
            original.update(old)
        self.dial.assert_not_awaited()

    async def test_queue_limits_and_shutdown(self):
        await self.send("start")
        for _ in range(audio.MAX_QUEUE):
            await self.play()
        with self.assertRaises(ValueError):
            await self.play()
        self.c.entry_state = "unloading"
        await self.c.async_stop_alarm_stream()
        self.assertFalse(self.q.pending)
        self.assertIsNone(self.q.current)
        self.s.load.assert_not_awaited()

    async def test_playback_and_expired_messages_never_open_intercom(self):
        self.entity._playback_active = True
        with self.assertRaises(ValueError):
            await self.play()
        self.entity._playback_active = False
        await self.send("start")
        await self.play()
        self.q.pending[0].expires = 0
        await self.send("stop")
        await wait_for(lambda: not self.q.current)
        self.s.load.assert_not_awaited()
        self.assertTrue(self.s.error)

    async def test_speaker_stop_does_not_end_live_talk(self):
        await self.send("start")
        await self.play()
        await self.s.async_media_stop()
        self.assertIs(self.c.talk_session.owner, self.conn)
        self.assertFalse(self.q.pending)
        self.writer.close.assert_not_called()

    async def test_stop_during_tts_preparation(self):
        started = asyncio.Event()

        async def delay(_):
            started.set()
            await asyncio.Event().wait()

        self.s.load.side_effect = delay
        await self.s.async_play_media("music", audio.TTS + "demo")
        await asyncio.wait_for(started.wait(), 2)
        await self.s.async_media_stop()
        self.assertIsNone(self.q.current)
        self.dial.assert_not_awaited()

    async def test_failed_audio_stays_private_and_worker_recovers(self):
        self.s.load.side_effect = RuntimeError("private message")
        await self.play()
        await wait_for(lambda: not self.q.current)
        self.assertTrue(self.s.error)
        self.assertNotIn("private", self.s.error)
        self.s.load.side_effect = None
        await self.play()
        await wait_for(lambda: self.s.state == "playing")
        self.assertIsNone(self.s.error)
