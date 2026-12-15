"""Release regressions: real integration logic with HA, cameras and ML stubbed.

Install requirements-test.txt. These are not Home Assistant or hardware tests.
"""

import asyncio
import json
import os
import threading
import time
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import test_video
import voluptuous as vol
import yaml
from PIL import Image

video, coordinator_module, sensor, binary, classifier, audio_classifier, services = (
    test_video.load_video_modules(
        (
            "video",
            "coordinator",
            "sensor",
            "binary_sensor",
            "video_classifier",
            "audio_classifier",
            "__init__",
        )
    )
)
ROOT = Path(__file__).resolve().parents[1]


class CoordinatorTests(unittest.IsolatedAsyncioTestCase):
    setUp = test_video.VideoMonitoringTests.setUp

    async def test_cooldown_suppresses_events_but_updates_observations(self):
        self.coordinator.video_classifier.classify_image.return_value = {
            "label": "person",
            "confidence": 0.9,
            "detections": [{"label": "person", "confidence": 0.9}],
        }
        for timestamp, events in ((1000, 1), (1002.5, 1), (1010, 2)):
            self.now = timestamp
            await self.coordinator.async_analyze_video_snapshot("1", b"image")
            self.assertEqual(self.coordinator.hass.bus.async_fire.call_count, events)
            self.assertEqual(self.state["detected_labels"], ["person"])
        self.assertEqual(self.state["frames_processed"], 3)

    async def test_disabled_snapshot_never_invokes_inference(self):
        self.manager.set_classifier_enabled("1", False)
        await self.coordinator.async_analyze_video_snapshot("1", b"image")
        self.coordinator.video_classifier.classify_image.assert_not_awaited()

    async def test_disable_during_inference_discards_result(self):
        async def inference(*args, **kwargs):
            self.manager.set_classifier_enabled("1", False)
            return {"label": "person", "confidence": 0.9}

        self.coordinator.video_classifier.classify_image.side_effect = inference
        await self.coordinator.async_analyze_video_snapshot("1", b"image")
        self.coordinator.hass.bus.async_fire.assert_not_called()
        self.assertEqual(self.state["runtime_status"], "idle")

    async def test_shutdown_uses_real_monitor_cleanup(self):
        self.coordinator._alarm_stream_task = None
        self.coordinator.audio = SimpleNamespace(async_stop_all_native_streams=AsyncMock())
        await self.manager.async_start_monitor("1")
        task = self.manager._monitor_tasks["1"]
        await self.coordinator.async_stop_alarm_stream()
        self.assertTrue(task.done())
        self.assertFalse(self.manager._monitor_tasks)

    async def test_zero_threshold_and_cooldown_are_honored(self):
        self.manager.set_options("1", object_threshold=0.0, cooldown_seconds=0.0)
        self.coordinator.video_classifier.classify_image.return_value = {
            "label": "person",
            "confidence": 0.2,
        }
        for _ in range(2):
            await self.coordinator.async_analyze_video_snapshot("1", b"image")
        self.assertEqual(self.coordinator.hass.bus.async_fire.call_count, 2)
        self.assertEqual(self.coordinator.video_classifier.classify_image.call_args.kwargs["confidence"], 0.0)

    async def test_no_result_clears_running_state(self):
        self.coordinator.video_classifier.classify_image.return_value = None
        await self.coordinator.async_run_video_detection_cycle("1")
        self.assertEqual(self.state["runtime_status"], "error")
        self.assertEqual(self.state["runtime_error"], "classifier_no_result")


class ClassifierTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.classifier = classifier.HikvisionVideoClassifier()
        self.hass = SimpleNamespace(async_add_executor_job=asyncio.to_thread)
        image = BytesIO()
        Image.new("RGB", (4, 4)).save(image, format="JPEG")
        self.jpeg = image.getvalue()

    async def test_missing_dependency_is_actionable(self):
        with patch.object(
            classifier.importlib,
            "import_module",
            side_effect=ModuleNotFoundError("No module named 'ultralytics'"),
        ):
            result = await self.classifier.classify_image(
                self.hass, "1", self.jpeg, model_source="yolov8n.pt"
            )
        self.assertIn("HACS does not install it", result["error"])
        self.assertEqual(result["detections"], [])

    async def test_invalid_image_is_reported(self):
        self.classifier._ensure_model = Mock(return_value=Mock())
        result = await self.classifier.classify_image(self.hass, "1", b"not a JPEG", model_source="local.pt")
        self.assertIn("error", result)

    async def test_detection_filter_sort_and_device(self):
        boxes = SimpleNamespace(
            xyxy=[SimpleNamespace(tolist=lambda: [1, 2, 3, 4])] * 3, conf=[0.6, 0.99, 0.9], cls=[0, 1, 0]
        )
        model = Mock()
        model.predict.return_value = [SimpleNamespace(names={0: "person", 1: "cat"}, boxes=boxes)]
        self.classifier._ensure_model = Mock(return_value=model)
        result = await self.classifier.classify_image(
            self.hass,
            "1",
            self.jpeg,
            model_source="local.pt",
            device="cpu",
            target_labels=["PERSON"],
            confidence=0.0,
            max_detections=1,
        )
        self.assertEqual(result["label"], "person")
        self.assertEqual(result["confidence"], 0.9)
        self.assertEqual(len(result["detections"]), 1)
        self.assertEqual(model.predict.call_args.kwargs["device"], "cpu")
        self.assertEqual(model.predict.call_args.kwargs["conf"], 0.0)
        self.assertEqual(model.predict.call_args.args[0].mode, "RGB")

    async def test_empty_predictions_are_successful_empty_result(self):
        model = Mock(predict=Mock(return_value=[]))
        self.classifier._ensure_model = Mock(return_value=model)
        result = await self.classifier.classify_image(self.hass, "1", self.jpeg, model_source="local.pt")
        self.assertNotIn("error", result)
        self.assertEqual(result["detections"], [])
        self.assertNotIn("device", model.predict.call_args.kwargs)

    async def test_inference_is_serialized_across_cameras(self):
        active = 0
        maximum = 0
        guard = threading.Lock()

        def infer(*args):
            nonlocal active, maximum
            with guard:
                active += 1
                maximum = max(maximum, active)
            time.sleep(0.02)
            with guard:
                active -= 1
            return {"detections": []}

        with patch.object(self.classifier, "_classify_image_locked", side_effect=infer):
            await asyncio.gather(
                *(
                    self.classifier.classify_image(self.hass, str(i), self.jpeg, model_source="local.pt")
                    for i in range(4)
                )
            )
        self.assertEqual(maximum, 1)

    def test_model_cache_changes_with_source(self):
        backend = SimpleNamespace(YOLO=Mock(side_effect=[object(), object()]))
        with patch.object(classifier.importlib, "import_module", return_value=backend):
            first = self.classifier._ensure_model("a.pt")
            self.assertIs(self.classifier._ensure_model("a.pt"), first)
            self.assertIsNot(self.classifier._ensure_model("b.pt"), first)
        self.assertEqual(backend.YOLO.call_count, 2)

    async def test_audio_fallback_exposes_failure_and_backend(self):
        audio = audio_classifier.HikvisionAudioClassifier()
        with patch.object(
            audio_classifier.importlib, "import_module", side_effect=ModuleNotFoundError("tensorflow missing")
        ):
            result = await audio.classify_clip(self.hass, "1", [[0.1] * 10])
        self.assertEqual(result["backend"], "signal_heuristic")
        self.assertEqual(result["error"], "tensorflow missing")
        self.assertEqual(result["metrics"]["fallback_reason"], result["error"])

    def test_audio_runtime_cache_is_keyed_by_source(self):
        audio = audio_classifier.HikvisionAudioClassifier()
        first = object()
        audio._runtime, audio._runtime_source = first, "a"
        with patch.object(
            audio_classifier.importlib,
            "import_module",
            side_effect=ModuleNotFoundError("new source attempted"),
        ) as imports:
            self.assertIs(audio._ensure_yamnet_runtime("a"), first)
            imports.assert_not_called()
            with self.assertRaisesRegex(ModuleNotFoundError, "new source attempted"):
                audio._ensure_yamnet_runtime("b")


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.registered = {}
        registry = SimpleNamespace(
            has_service=lambda domain, name: name in self.registered,
            async_register=lambda domain, name, handler, schema=None, **kwargs: self.registered.update(
                {name: (handler, schema)}
            ),
        )
        self.coordinator = SimpleNamespace(
            entry=SimpleNamespace(entry_id="entry", options={}),
            data={"cameras": [{"id": "1"}], "alarm_states": {}},
            async_update_listeners=Mock(),
            _push_debug_event=Mock(),
            snapshot_image=AsyncMock(return_value=b"image"),
            async_analyze_video_snapshot=AsyncMock(),
        )
        self.hass = SimpleNamespace(services=registry, data={services.DOMAIN: {"entry": self.coordinator}})
        self.manager = video.HikvisionVideoManager(self.hass, self.coordinator)
        self.coordinator.video = self.manager
        self.coordinator.async_start_video_monitor = AsyncMock(side_effect=self.manager.async_start_monitor)
        self.coordinator.async_stop_video_monitor = AsyncMock(side_effect=self.manager.async_stop_monitor)
        self.coordinator.async_run_video_detection_cycle = AsyncMock()
        await services._async_register_services(self.hass, services.DOMAIN)
        self.addAsyncCleanup(self.manager.async_stop_all_monitors)

    async def call(self, name, **data):
        handler, schema = self.registered[name]
        return await handler(
            SimpleNamespace(
                service=name, context=SimpleNamespace(user_id=None), data=schema({"channel": "1", **data})
            )
        )

    async def test_all_eight_services_registered_and_documented(self):
        names = {name for name in self.registered if name.startswith("video_")}
        docs = yaml.safe_load((ROOT / "custom_components/ha_hikvision_bridge/services.yaml").read_text())
        self.assertEqual(len(names), 8)
        self.assertTrue(names <= docs.keys())

    async def test_enable_disable_and_classifier_services(self):
        for service, key, expected in (
            ("video_enable", "enabled", True),
            ("video_enable_classifier", "classifier_enabled", True),
            ("video_disable_classifier", "classifier_enabled", False),
            ("video_disable", "enabled", False),
        ):
            await self.call(service)
            self.assertEqual(self.manager.get_state("1")[key], expected)

    async def test_start_twice_stop_and_disable(self):
        await self.call("video_start_monitor")
        await asyncio.sleep(0)
        task = self.manager._monitor_tasks["1"]
        await self.call("video_start_monitor")
        self.assertIs(self.manager._monitor_tasks["1"], task)
        self.assertEqual(self.manager.get_state("1")["loop_status"], "running")
        self.assertIn("person", self.manager.get_config("1")["target_labels"])
        await self.call("video_stop_monitor")
        self.assertTrue(task.done())
        self.assertEqual(self.manager.get_state("1")["loop_status"], "stopped")
        await self.call("video_start_monitor")
        await self.call("video_disable")
        self.assertFalse(self.manager._monitor_tasks)

    async def test_snapshot_classifier_false_does_not_fetch_or_infer(self):
        await self.call("video_enable_classifier")
        await self.call("video_analyze_snapshot", classifier=False)
        self.coordinator.snapshot_image.assert_not_awaited()
        self.coordinator.async_analyze_video_snapshot.assert_not_awaited()
        await self.call("video_analyze_snapshot", motion_active=True)
        self.coordinator.async_analyze_video_snapshot.assert_awaited_once_with(
            "1", b"image", motion_active=True, source="service_snapshot"
        )

    async def test_threshold_configuration_and_invalid_inputs(self):
        await self.call(
            "video_set_threshold",
            object_threshold=0,
            cooldown_seconds=0,
            motion_gated=False,
            target_labels=["Person"],
        )
        config = self.manager.get_config("1")
        self.assertEqual(config["object_threshold"], 0)
        self.assertEqual(config["target_labels"], ["person"])
        for name in ("video_set_threshold", "video_start_monitor"):
            for field, value in (
                ("object_threshold", -1),
                ("object_threshold", 1.1),
                ("frame_interval_seconds", 0),
                ("idle_interval_seconds", -1),
                ("cooldown_seconds", -1),
                ("image_size", 0),
                ("max_detections", -1),
                ("runtime_backend", "unsupported"),
                ("object_threshold", float("nan")),
                ("frame_interval_seconds", float("inf")),
            ):
                with self.subTest(name=name, field=field, value=value):
                    with self.assertRaises(vol.Invalid):
                        await self.call(name, **{field: value})

    async def test_unload_stops_monitors_and_removes_services(self):
        await self.call("video_start_monitor")
        task = self.manager._monitor_tasks["1"]
        self.coordinator.async_stop_alarm_stream = AsyncMock(side_effect=self.manager.async_stop_all_monitors)
        self.hass.config_entries = SimpleNamespace(async_unload_platforms=AsyncMock(return_value=True))
        self.hass.services.async_remove = lambda domain, name: self.registered.pop(name)
        self.assertTrue(await services.async_unload_entry(self.hass, SimpleNamespace(entry_id="entry")))
        self.assertTrue(task.done())
        self.assertFalse(self.registered)


class EntityAndMetadataTests(unittest.TestCase):
    def test_signed_pcm16_and_normalized_float_inputs(self):
        manager = coordinator_module.HikvisionAudioManager(None, None)
        for sample in (-32768, -1, 0, 1, 32767):
            self.assertEqual(manager._normalize_waveform_sample(sample), sample / 32768.0)
        for sample in (-1.0, -0.5, 0.0, 0.5, 1.0):
            self.assertEqual(manager._normalize_waveform_sample(sample), sample)

    def test_audio_video_entity_ids_do_not_collide(self):
        coordinator = SimpleNamespace()
        for module, prefix in ((sensor, "HikvisionCamera"), (binary, "HikvisionCamera")):
            ids = []
            for name, cls in vars(module).items():
                if name.startswith(prefix) and ("Audio" in name or "Video" in name):
                    if name in {"HikvisionCameraAudioLabelBinary", "HikvisionCameraVideoLabelBinary"}:
                        continue
                    ids.append(cls(coordinator, "serial", "1")._attr_unique_id)
            self.assertEqual(len(ids), len(set(ids)), ids)
        self.assertEqual(
            binary.HikvisionCameraAudioEnabledBinary(coordinator, "serial", "1")._attr_unique_id,
            "hikvision_serial_camera_1_enabled",
        )

    def test_manifest_and_hacs_metadata(self):
        manifest = json.loads((ROOT / "custom_components/ha_hikvision_bridge/manifest.json").read_text())
        self.assertRegex(manifest["version"], r"^\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?$")
        if os.environ.get("GITHUB_REF_TYPE") == "tag":
            self.assertEqual(manifest["version"], os.environ["GITHUB_REF_NAME"].removeprefix("v"))
        for field in ("documentation", "issue_tracker"):
            self.assertTrue(manifest[field].startswith("https://github.com/skstussy/ha-hikvision-bridge"))
        hacs = json.loads((ROOT / "hacs.json").read_text())
        self.assertEqual(set(hacs), {"name", "content_in_root"})


if __name__ == "__main__":
    unittest.main()
