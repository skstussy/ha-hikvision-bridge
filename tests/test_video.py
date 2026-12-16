"""Video accounting regressions. Install requirements-test.txt, then run
python -m unittest discover -s tests.

Only framework imports, camera I/O and inference are stubbed; the real monitor,
coordinator detection methods and sensor attributes run without Home Assistant.
"""

import asyncio
import importlib
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch


def load_video_modules(names=("video", "coordinator", "sensor")):
    """Load the integration without running its Home Assistant setup entrypoint."""
    modules = {}

    def module(name, **attributes):
        result = ModuleType(name)
        result.__dict__.update(attributes)
        modules[name] = result
        return result

    class CoordinatorEntity:
        def __init__(self, coordinator):
            self.coordinator = coordinator

    module("yarl", URL=Mock())

    class ClientError(Exception):
        pass

    class ConfigFlow:
        def __init_subclass__(cls, **kwargs):
            pass

    class OptionsFlowWithReload:
        @property
        def config_entry(self):
            return self.entry

    module(
        "aiohttp",
        ClientError=ClientError,
        ClientResponseError=type("ClientResponseError", (ClientError,), {}),
        ClientTimeout=Mock(),
    )
    module("homeassistant")
    module(
        "homeassistant.core",
        HomeAssistant=Mock(),
        ServiceCall=Mock(),
        callback=lambda f: f,
        SupportsResponse=SimpleNamespace(OPTIONAL="optional"),
    )
    module("homeassistant.auth")
    module("homeassistant.auth.permissions")
    module("homeassistant.auth.permissions.const", POLICY_READ="read", POLICY_CONTROL="control")
    module("homeassistant.exceptions", Unauthorized=PermissionError, ServiceValidationError=ValueError)
    module(
        "homeassistant.config_entries",
        ConfigEntry=Mock(),
        ConfigFlow=ConfigFlow,
        OptionsFlowWithReload=OptionsFlowWithReload,
    )
    module("homeassistant.helpers")
    module("homeassistant.helpers.storage", Store=Mock())
    module("homeassistant.helpers.aiohttp_client", async_get_clientsession=Mock())
    module(
        "homeassistant.helpers.update_coordinator",
        DataUpdateCoordinator=type("DataUpdateCoordinator", (), {}),
        UpdateFailed=type("UpdateFailed", (Exception,), {}),
        CoordinatorEntity=CoordinatorEntity,
    )
    module("homeassistant.helpers.device_registry", DeviceInfo=dict)
    module("homeassistant.components", media_source=Mock(), tts=Mock())
    module(
        "homeassistant.components.media_player",
        MediaPlayerDeviceClass=SimpleNamespace(SPEAKER="speaker"),
        MediaPlayerEntity=type("MediaPlayerEntity", (), {}),
        MediaPlayerState=SimpleNamespace(PLAYING="playing", BUFFERING="buffering", IDLE="idle"),
        MediaPlayerEntityFeature=SimpleNamespace(PLAY_MEDIA=1, STOP=2, VOLUME_SET=4,
                                                 BROWSE_MEDIA=8, MEDIA_ANNOUNCE=16),
    )
    module("homeassistant.components.sensor", SensorEntity=type("SensorEntity", (), {}))
    module(
        "homeassistant.components.binary_sensor",
        BinarySensorEntity=type("BinarySensorEntity", (), {}),
        BinarySensorDeviceClass=SimpleNamespace(
            OPENING="opening",
            MOTION="motion",
            SOUND="sound",
            CONNECTIVITY="connectivity",
            PROBLEM="problem",
            SAFETY="safety",
            OCCUPANCY="occupancy",
        ),
    )
    module(
        "homeassistant.components.camera",
        Camera=type("Camera", (), {"stream": None}),
        CameraEntityFeature=SimpleNamespace(STREAM=1),
    )
    module(
        "homeassistant.components.websocket_api",
        async_register_command=Mock(),
        async_response=lambda f: f,
        websocket_command=lambda schema: lambda f: f,
        require_admin=lambda f: f,
    )
    module(
        "homeassistant.helpers.config_validation",
        string=str,
        entity_id=str,
        boolean=bool,
        ensure_list=lambda value: value if isinstance(value, list) else [value],
    )
    module("homeassistant.util", dt=SimpleNamespace(utcnow=Mock()))
    package = module("_video_tests_bridge")
    package.__path__ = [
        str(Path(__file__).resolve().parents[1] / "custom_components" / "ha_hikvision_bridge")
    ]
    with patch.dict(sys.modules, modules):
        return tuple(importlib.import_module(f"{package.__name__}.{name}") for name in names)


video, coordinator_module, sensor_module = load_video_modules()


class VideoMonitoringTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 1000.0
        self.coordinator = coordinator_module.HikvisionCoordinator.__new__(
            coordinator_module.HikvisionCoordinator
        )
        self.coordinator.hass = SimpleNamespace(bus=SimpleNamespace(async_fire=Mock()))
        self.coordinator.entry = SimpleNamespace(entry_id="recorder")
        self.coordinator.data = {"alarm_states": {"motion_1": True}}
        self.coordinator.async_update_listeners = Mock()
        self.coordinator._push_debug_event = Mock()
        self.coordinator.get_stream_profiles = Mock(return_value={"sub": {"stream_id": "102"}})
        self.coordinator.snapshot_image = AsyncMock(return_value=b"snapshot")
        self.coordinator.video_classifier = SimpleNamespace(
            classify_image=AsyncMock(return_value={"label": None, "confidence": 0.0, "detections": []})
        )
        self.manager = video.HikvisionVideoManager(self.coordinator.hass, self.coordinator)
        self.coordinator.video = self.manager
        self.manager.set_enabled("1", True)
        self.manager.set_classifier_enabled("1", True)
        self.state = self.manager.get_state("1")
        self.addCleanup(patch.stopall)
        patch.object(video.time, "time", side_effect=lambda: self.now).start()
        patch.object(
            coordinator_module.dt_util,
            "utcnow",
            side_effect=lambda: datetime.fromtimestamp(self.now, timezone.utc),
        ).start()

    def assert_counts(self, processed, skipped, gated):
        expected = {
            "frames_processed": processed,
            "skipped_frames": skipped,
            "motion_gated_skips": gated,
        }
        sensor = sensor_module.BaseCameraVideoSensor(
            self.coordinator, "serial", "1", "Video", "runtime_status"
        )
        for key, value in expected.items():
            self.assertEqual(self.state[key], value, key)
            self.assertEqual(sensor.extra_state_attributes[key], value, key)

    async def run_monitor(self, iterations=1):
        sleeps = []

        async def sleep(interval):
            sleeps.append(interval)
            self.now += interval
            if len(sleeps) == iterations:
                raise asyncio.CancelledError

        with patch.object(video.asyncio, "sleep", side_effect=sleep):
            with self.assertRaises(asyncio.CancelledError):
                await self.manager._monitor_loop("1")
        return sleeps

    async def test_active_motion_processes_at_frame_interval(self):
        self.assertEqual(await self.run_monitor(3), [2.5] * 3)
        self.assert_counts(3, 0, 0)
        self.assertEqual(self.coordinator.video_classifier.classify_image.await_count, 3)

    async def test_idle_analysis_is_processed_not_motion_gated_skip(self):
        self.coordinator.data["alarm_states"]["motion_1"] = False
        self.assertEqual(await self.run_monitor(3), [15.0] * 3)
        self.assert_counts(3, 0, 0)
        self.assertFalse(self.state["last_motion_active"])
        self.assertEqual(self.coordinator.snapshot_image.await_count, 3)

    async def test_disabled_classification_counts_one_skip_per_iteration(self):
        self.coordinator.data["alarm_states"]["motion_1"] = False
        self.manager.set_classifier_enabled("1", False)
        self.assertEqual(await self.run_monitor(3), [15.0] * 3)
        self.assert_counts(0, 3, 0)
        self.coordinator.snapshot_image.assert_not_awaited()
        self.coordinator.video_classifier.classify_image.assert_not_awaited()
        self.assertEqual(self.coordinator.async_update_listeners.call_count, 4)

    async def test_disabled_monitor_counts_skip(self):
        self.manager.set_enabled("1", False)
        self.assertEqual(await self.run_monitor(), [2.5])
        self.assert_counts(0, 1, 0)
        self.coordinator.snapshot_image.assert_not_awaited()

    async def test_interval_skips_are_counted_once_and_only_idle_delay_is_gated(self):
        for motion, gated, elapsed, expected_gated in (
            (True, True, 1.0, 0),
            (False, True, 1.0, 0),
            (False, True, 2.5, 1),
            (False, True, 14.9, 1),
            (False, False, 1.0, 0),
        ):
            with self.subTest(motion=motion, gated=gated, elapsed=elapsed):
                self.state.update(frames_processed=0, skipped_frames=0, motion_gated_skips=0)
                self.state["last_run_ts"] = self.now - elapsed
                self.coordinator.data["alarm_states"]["motion_1"] = motion
                self.manager.set_options("1", motion_gated=gated)
                self.coordinator.async_update_listeners.reset_mock()
                await self.run_monitor()
                self.assert_counts(0, 1, expected_gated)
                self.coordinator.snapshot_image.assert_not_awaited()
                self.assertEqual(self.coordinator.async_update_listeners.call_count, 2)

    async def test_gating_disabled_allows_analysis_before_idle_interval(self):
        self.coordinator.data["alarm_states"]["motion_1"] = False
        self.manager.set_options("1", motion_gated=False)
        self.state["last_run_ts"] = self.now - 2.5
        # With motion gating disabled, keep the configured frame cadence.
        self.assertEqual(await self.run_monitor(), [2.5])
        self.assert_counts(1, 0, 0)

    async def test_motion_to_idle_transition_counts_skip_then_resumes_analysis(self):
        await self.run_monitor()
        self.assert_counts(1, 0, 0)
        self.coordinator.data["alarm_states"]["motion_1"] = False
        self.assertEqual(await self.run_monitor(), [15.0])
        self.assert_counts(1, 1, 1)
        # The skipped cycle must not advance last_run_ts or defer the next frame.
        self.assertEqual(self.state["last_run_ts"], 1000.0)
        self.assertEqual(await self.run_monitor(), [15.0])
        self.assert_counts(2, 1, 1)
        self.assertEqual(self.coordinator.snapshot_image.await_count, 2)

    async def test_shorter_idle_interval_does_not_create_motion_gated_skips(self):
        self.coordinator.data["alarm_states"]["motion_1"] = False
        self.manager.set_options("1", idle_interval_seconds=1.0)
        self.state["last_run_ts"] = self.now - 0.5
        self.assertEqual(await self.run_monitor(), [1.0])
        self.assert_counts(0, 1, 0)
        await self.run_monitor()
        self.assert_counts(1, 1, 0)

    async def test_direct_disabled_cycle_counts_skip(self):
        self.manager.set_classifier_enabled("1", False)
        await self.coordinator.async_run_video_detection_cycle("1", motion_active=False)
        self.assert_counts(0, 1, 0)
        self.coordinator.snapshot_image.assert_not_awaited()

    async def test_missing_snapshot_is_not_processed(self):
        self.coordinator.snapshot_image.return_value = None
        self.assertEqual(await self.run_monitor(), [2.5])
        self.assert_counts(0, 1, 0)
        self.assertEqual(self.state["runtime_error"], "snapshot_unavailable")
        self.assertEqual(self.state["last_run_ts"], 1000.0)
        self.coordinator.video_classifier.classify_image.assert_not_awaited()

    async def test_classifier_error_is_not_processed(self):
        self.coordinator.video_classifier.classify_image.return_value = {"error": "model_unavailable"}
        await self.run_monitor()
        self.assert_counts(0, 1, 0)
        self.assertEqual(self.state["runtime_error"], "model_unavailable")

    async def test_no_classifier_result_is_not_processed(self):
        self.coordinator.video_classifier.classify_image.return_value = None
        await self.run_monitor()
        self.assert_counts(0, 1, 0)


if __name__ == "__main__":
    unittest.main()
