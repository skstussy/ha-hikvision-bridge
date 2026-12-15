"""Release readiness checks with simulated streams and an offline model cache."""

import hashlib
import inspect
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image
import test_audio_sentinel as fixtures
import test_integration as integration


class SentinelReleaseTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.SentinelTests.asyncSetUp
    start = fixtures.SentinelTests.start
    send = fixtures.SentinelTests.send

    async def test_failed_removal_does_not_block_later_channels(self):
        await self.start()
        audio = self.c.audio
        target = audio._native_processes["1"]
        terminate = audio._terminate
        retained = audio.native_owner("8")

        async def fail_first(proc):
            if proc is target:
                raise TimeoutError
            await terminate(proc)

        async with self.s.lock:
            with patch.object(audio, "_terminate", side_effect=fail_first):
                with self.assertRaises(TimeoutError):
                    await self.s.select_channels(["8"])
            self.assertEqual(set(audio._native_processes), {"1", "8"})
            self.assertEqual(set(self.s.sessions), {"8"})
            self.assertEqual(self.s.summary()["sentinel_cleanup_pending"], ["1"])
            await self.s._reconcile()
        self.assertEqual(set(audio._native_processes), {"8"})
        self.assertIs(audio.native_owner("8"), retained)
        self.assertFalse(self.s.summary()["sentinel_cleanup_pending"])

    async def test_reconcile_removes_excluded_session_even_after_interrupted_selection(self):
        await self.start()
        async with self.s.lock:
            self.s.channels = frozenset(["2"])
            await self.s._reconcile()
        self.assertEqual(set(self.c.audio._native_processes), {"2"})

    async def fail_stop(self):
        await self.s.select_channels(["1"])
        await self.start(1)
        with patch.object(self.c.audio, "_terminate", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                await self.s.stop()
        self.assertEqual(self.s.summary()["sentinel_status"], "cleanup_failed")
        self.assertIsNotNone(self.c.audio.native_owner("1"))

    async def test_failed_stop_can_be_retried(self):
        await self.fail_stop()
        await self.s.stop()
        self.assertEqual(self.s.summary()["sentinel_status"], "off")
        self.assertFalse(self.c.audio._native_processes)
        self.assertIsNone(self.c.audio.native_owner("1"))

    async def test_failed_stop_retries_without_killing_independent_replacement(self):
        await self.fail_stop()
        await self.c.async_start_native_audio_stream("1", enable_classifier=False)
        replacement = self.c.audio.native_owner("1")
        await self.s.stop()
        self.assertIs(self.c.audio.native_owner("1"), replacement)
        self.assertFalse(self.s.summary()["sentinel_cleanup_pending"])

    async def test_restart_drains_failed_stop_before_reattaching(self):
        await self.fail_stop()
        previous = self.c.audio.native_owner("1")
        self.s.start()
        await fixtures.until(lambda: "1" in self.s.sessions)
        self.assertIsNot(self.c.audio.native_owner("1"), previous)
        self.assertFalse(self.s.summary()["sentinel_cleanup_pending"])

    async def test_failed_stop_is_drained_on_unload(self):
        await self.fail_stop()
        self.c.entry_state = "unloading"
        await self.c.async_stop_alarm_stream()
        self.assertFalse(self.c.audio._native_processes)
        self.assertFalse(self.s.summary()["sentinel_cleanup_pending"])

    async def test_stalled_classifier_expires_and_recovers_without_losing_history(self):
        await self.start()
        session = self.s.sessions["1"]
        signal = integration.binary.HikvisionCameraAudioImpactDetectedBinary(self.c, "rec", "1")
        self.s._publish("1", session, {"impact": 0.95})
        self.assertTrue(signal.is_on)
        session["analysed"] -= 60
        await self.s._reconcile()
        self.assertIn("1", self.s.summary()["sentinel_missing"])
        self.assertFalse(signal.is_on)
        self.assertEqual(self.s.last["label"], "impact")
        self.s._publish("1", session, {"impact": 0.96})
        self.assertTrue(signal.is_on)

    async def test_expiry_runs_even_when_inference_is_blocked(self):
        await self.start()
        session = self.s.sessions["1"]
        with patch.dict(self.s._publish.__globals__, FRESH_SECONDS=0.03):
            self.s._publish("1", session, {"impact": 0.95})
            await fixtures.until(lambda: not session["state"]["classifier_current"])
        self.assertEqual(session["state"]["classifier_label"], "impact")
        self.assertNotIn("expiry", session)

    async def test_repeated_positive_observations_refresh_the_deadline(self):
        await self.start()
        session = self.s.sessions["1"]
        self.s._publish("1", session, {"impact": 0.95})
        first = session["expiry"]
        self.s._publish("1", session, {"impact": 0.99})
        self.s._expire("1", session)
        self.assertTrue(first.cancelled())
        self.assertTrue(session["state"]["classifier_current"])
        second = session["expiry"]
        await self.s.stop()
        self.assertTrue(second.cancelled())

    async def test_only_status_attributes_change_with_raw_counters(self):
        await self.start()
        sensors = [
            cls(self.c, "rec", str(channel))
            for name, cls in inspect.getmembers(integration.sensor, inspect.isclass)
            if name.startswith("HikvisionCameraAudio") for channel in range(1, 9)
        ]
        self.assertEqual(len(sensors), 72)
        await self.send(list(self.s.sessions), 3200)
        await fixtures.until(lambda: all(s["state"]["frames_ingested"] >= 2 for s in self.s.sessions.values()))
        before = [x.extra_state_attributes for x in sensors]
        await self.send(list(self.s.sessions), 3200)
        await fixtures.until(lambda: all(s["state"]["frames_ingested"] >= 4 for s in self.s.sessions.values()))
        changed = [x.extra_state_attributes for x, old in zip(sensors, before, strict=True)
                   if x.extra_state_attributes != old]
        self.assertEqual(len(changed), 8)
        for attrs in changed:
            self.assertEqual(attrs["bridge_role"], "audio_native_stream_status")
            self.assertTrue(attrs["native_stream_last_audio"])
            self.assertGreater(attrs["sample_count"], 0)
            self.assertGreater(attrs["frames_ingested"], 0)


class DistributionTests(unittest.TestCase):
    def test_brand_icons(self):
        brand = Path(__file__).resolve().parents[1] / "custom_components/ha_hikvision_bridge/brand"
        for filename, size in (("icon.png", 256), ("icon@2x.png", 512)):
            with Image.open(brand / filename) as image:
                self.assertEqual(image.format, "PNG")
                self.assertEqual(image.size, (size, size))
                self.assertEqual(image.mode, "RGBA")
                self.assertEqual(image.getbbox(), (0, 0, size, size))

    def test_invalid_cache_is_replaced_once_after_verification(self):
        payload = b"verified model"
        download = Mock(return_value=BytesIO(payload))
        with tempfile.TemporaryDirectory() as folder, patch.dict(
            fixtures.model.load_model.__globals__, SIZE=len(payload),
            SHA256=hashlib.sha256(payload).hexdigest(), Yamnet=bytes, urlopen=download
        ):
            path = Path(folder) / "yamnet-v1.h5"
            path.write_bytes(b"truncated")
            for _ in range(2):
                self.assertEqual(fixtures.model.load_model(folder), payload)
            download.assert_called_once()
            self.assertEqual(path.read_bytes(), payload)

    def test_corrupt_download_does_not_overwrite_cache(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(
            fixtures.model.load_model.__globals__, urlopen=Mock(return_value=BytesIO(b"bad download"))
        ):
            path = Path(folder) / "yamnet-v1.h5"
            path.write_bytes(b"corrupt cache")
            with self.assertRaises(ValueError):
                fixtures.model.load_model(folder)
            self.assertEqual(path.read_bytes(), b"corrupt cache")
