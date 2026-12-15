from __future__ import annotations

import asyncio
import contextlib
from array import array
import sys
import time
from collections import deque
from typing import Any

from homeassistant.helpers.update_coordinator import UpdateFailed

from .helpers import async_finish_cleanup


def _stream_warning(line: bytes) -> str:
    """Only fixed descriptions may leave this function. FFmpeg can print credentials."""
    line = line.lower()
    for tokens, description in (
        ((b"401 unauthorized", b"403 forbidden", b"authentication failed"), "Recorder rejected audio access"),
        ((b"matches no streams", b"does not contain any stream", b"no streams found"), "No audio track found"),
        ((b"could not find codec parameters", b"unknown decoder", b"unsupported codec"), "Audio codec unavailable"),
        ((b"method setup failed", b"unsupported transport", b"method describe failed"), "RTSP setup failed"),
        ((b"non monoton", b"non-monoton", b"invalid dts", b"invalid pts"), "Irregular stream timestamps"),
        ((b"queue input is backward", b"queue blocking", b"buffer overflow"), "Stream buffer overrun"),
        ((b"timed out", b"connection reset", b"connection refused", b"broken pipe"), "Recorder connection interrupted"),
        ((b"missed ", b"packet loss", b"corrupt", b"bad cseq"), "Missing or damaged stream packets"),
        ((b"decod", b"invalid data"), "Stream decoder warning"),
    ):
        if any(token in line for token in tokens):
            return description
    return "FFmpeg reported a stream error"


class HikvisionAudioManager:
    def __init__(self, hass, coordinator) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self._state: dict[str, dict[str, Any]] = {}
        self._indicator_listeners = {}
        self.last_sentinel_publish = -float("inf")
        self._classifier_buffers: dict[str, deque] = {}
        self._config: dict[str, dict[str, Any]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._stream_permits: dict[tuple[str, str], object] = {}
        self._native_tasks: dict[str, asyncio.Task] = {}
        self._stopping: set[str] = set()
        self._native_processes: dict[str, asyncio.subprocess.Process] = {}
        # A failed termination can outlive its reader task. Keep the same
        # ownership identity until that particular process has been reaped.
        self._process_owners: dict[str, asyncio.Task] = {}

        self._defaults = {
            "enabled": False,
            "classifier_enabled": False,
            "abnormal_multiplier": 2.5,
            "silence_threshold": 0.02,
            "clipping_threshold": 0.98,
            "voice_threshold": 0.04,
            "classifier_threshold": 0.70,
            "classifier_backend": "yamnet",
            "classifier_model_source": "https://tfhub.dev/google/yamnet/1",
            "classifier_min_interval_seconds": 4.0,
            "cooldown_seconds": 8.0,
            "clip_frames": 100,
            "classifier_rearm_seconds": 12.0,
            "native_stream_enabled": False,
            "native_stream_profile": "active",
            "native_stream_ffmpeg_path": "ffmpeg",
            "native_sample_rate": 16000,
            "native_chunk_size": 3200,
        }

    def ensure_camera(self, camera_id: str) -> None:
        cam = str(camera_id)
        if cam in self._state:
            return

        self._state[cam] = {
            "generation": 0,
            "capture_generation": 0,
            "classifier_epoch": 0,
            "last_publish": 0.0,
            "inference_pending": False,
            "enabled": False,
            "classifier_enabled": False,
            "level": 0.0,
            "baseline": 0.01,
            "peak": 0.0,
            "anomaly_score": 0.0,
            "silence": False,
            "clipping": False,
            "abnormal": False,
            "voice_detected": False,
            "classifier_current": False,
            "classifier_label": None,
            "classifier_confidence": 0.0,
            "classifier_metrics": {},
            "classifier_runtime_status": "idle",
            "classifier_runtime_backend": "yamnet",
            "classifier_runtime_error": None,
            "last_event": None,
            "last_event_ts": 0.0,
            "last_classifier_ts": 0.0,
            "last_classifier_source": None,
            "last_classifier_accepted": False,
            "last_gunshot_ts": 0.0,
            "sample_count": 0,
            "frames_ingested": 0,
            "native_stream_enabled": False,
            "native_stream_status": "idle",
            "native_stream_profile": "active",
            "native_stream_source": None,
            "native_stream_error": None,
            "native_stream_warning_count": 0,
            "native_stream_last_warning": None,
            "native_stream_last_warning_ts": 0.0,
            "native_stream_dropped_chunks": 0,
            "native_stream_started_ts": 0.0,
            "native_stream_last_audio_ts": 0.0,
            "native_stream_restart_count": 0,
            "native_stream_bytes": 0,
            "native_stream_frames": 0,
            "native_stream_ffmpeg_path": "ffmpeg",
            "native_stream_audio_codec": None,
            "native_stream_url": None,
            "calibration_score": 0.0,
            "calibration_profile": "default",
        }
        self._config[cam] = dict(self._defaults)
        clip_frames = max(8, int(self._defaults["clip_frames"]))
        self._classifier_buffers[cam] = deque(maxlen=clip_frames)

    def get_state(self, camera_id: str) -> dict | None:
        return self._state.get(str(camera_id))

    def subscribe_indicator(self, cam, key, callback):
        """Let short audio pulses update just their HA binary sensor."""
        pair = (str(cam), key)
        listeners = self._indicator_listeners.setdefault(pair, set())
        listeners.add(callback)

        def remove():
            listeners.discard(callback)
            if not listeners and self._indicator_listeners.get(pair) is listeners:
                del self._indicator_listeners[pair]

        return remove

    def publish_indicator(self, cam, key):
        for callback in tuple(self._indicator_listeners.get((str(cam), key), ())):
            callback()

    def get_config(self, camera_id: str) -> dict[str, Any]:
        self.ensure_camera(camera_id)
        return dict(self._config[str(camera_id)])

    def invalidate_observations(self, cam: str) -> None:
        state = self._state.get(cam)
        if state is not None:
            self._classifier_buffers[cam].clear()
            state.update(
                generation=state["generation"] + 1,
                capture_generation=state["capture_generation"] + 1,
                classifier_runtime_status="idle",
                classifier_current=False,
                classifier_label=None,
                classifier_runtime_error=None,
                last_classifier_source=None,
                native_stream_last_audio_ts=0.0,
                anomaly_score=0.0,
                calibration_score=0.0,
                classifier_confidence=0.0,
                classifier_metrics={},
                last_classifier_ts=0.0,
                last_classifier_accepted=False,
                last_event=None,
                last_event_ts=0.0,
                last_gunshot_ts=0.0,
                level=0.0,
                peak=0.0,
                baseline=0.01,
                abnormal=False,
                clipping=False,
                silence=False,
                voice_detected=False,
            )

    @staticmethod
    def _clear_live_indicators(state):
        # Keep historical labels and metrics, but never replay them as alarms.
        state.update(
            abnormal=False, clipping=False, silence=False, voice_detected=False, classifier_current=False
        )

    def set_enabled(self, camera_id: str, enabled: bool) -> None:
        self.ensure_camera(camera_id)
        state = self._state[str(camera_id)]
        if state["enabled"] != bool(enabled):
            state["capture_generation"] += 1
        state["enabled"] = bool(enabled)
        if not enabled:
            self._clear_live_indicators(state)
            self._classifier_buffers[str(camera_id)].clear()
        state["generation"] += 1
        state["classifier_runtime_status"] = "idle"

    def set_classifier_enabled(self, camera_id: str, enabled: bool) -> None:
        self.ensure_camera(camera_id)
        state = self._state[str(camera_id)]
        if state["classifier_enabled"] != bool(enabled):
            state["classifier_epoch"] += 1
        state["classifier_enabled"] = bool(enabled)
        if not enabled:
            state["classifier_current"] = False
        state["generation"] += 1
        state["classifier_runtime_status"] = "idle"

    def set_classifier_runtime_state(
        self,
        camera_id: str,
        *,
        status: str | None = None,
        backend: str | None = None,
        error: str | None = None,
    ) -> None:
        self.ensure_camera(camera_id)
        state = self._state[str(camera_id)]
        if status is not None:
            state["classifier_runtime_status"] = status
        if backend is not None:
            state["classifier_runtime_backend"] = backend
        state["classifier_runtime_error"] = error

    def recalibrate(self, camera_id: str) -> None:
        self.ensure_camera(camera_id)
        state = self._state[str(camera_id)]
        state["baseline"] = max(state["level"], 0.01)
        state["calibration_score"] = round(min(1.0, max(0.05, state["baseline"] * 8.0)), 3)

    def set_thresholds(self, camera_id: str, **kwargs) -> None:
        self.ensure_camera(camera_id)
        cam = str(camera_id)
        conf = self._config[cam]
        self._state[cam]["generation"] += 1
        self._state[cam]["classifier_runtime_status"] = "idle"
        for key, value in kwargs.items():
            if value is None or key not in conf:
                continue
            conf[key] = value
            if key in {"native_stream_profile", "native_stream_ffmpeg_path"}:
                self._state[cam][key] = value
        clip_frames = max(8, int(conf.get("clip_frames") or self._defaults["clip_frames"]))
        if self._classifier_buffers[cam].maxlen != clip_frames:
            self._classifier_buffers[cam] = deque(self._classifier_buffers[cam], maxlen=clip_frames)

    def get_clip(self, camera_id: str) -> list[list[float]]:
        self.ensure_camera(camera_id)
        return [frame for _, frame in self._classifier_buffers[str(camera_id)]]

    def get_classifier_clip(self, camera_id: str) -> list[list[float]]:
        self.ensure_camera(camera_id)
        cam = str(camera_id)
        epoch = self._state[cam]["classifier_epoch"]
        return [frame for captured, frame in self._classifier_buffers[cam] if captured == epoch]

    def get_classifier_sample_rate(self, camera_id: str) -> int:
        self.ensure_camera(camera_id)
        conf = self._config[str(camera_id)]
        return max(4000, int(conf.get("native_sample_rate") or 16000))

    def ingest_samples(
        self, camera_id: str, samples: list[int | float], *, classifier_eligible=True
    ) -> dict[str, Any] | None:
        self.ensure_camera(camera_id)
        cam = str(camera_id)
        state = self._state[cam]
        conf = self._config[cam]

        if not state["enabled"] or not samples:
            return None

        # Native PCM already has a bounded signed range. Keep mixed service
        # input on the original validation path.
        if isinstance(samples, array) and samples.typecode == "h":
            signed_values = [sample / 32768.0 for sample in samples]
        else:
            signed_values = [self._normalize_waveform_sample(value) for value in samples]
        values = [abs(sample) for sample in signed_values]
        level = sum(values) / len(values)
        peak = max(values)
        baseline = (state["baseline"] * 0.98) + (level * 0.02)
        anomaly = level / max(baseline, 0.0001)

        silence = level < conf["silence_threshold"]
        clipping = peak > conf["clipping_threshold"]
        abnormal = anomaly >= conf["abnormal_multiplier"]
        voice_detected = self._detect_voice(values, level, conf["voice_threshold"])

        state.update(
            {
                "level": level,
                "baseline": baseline,
                "peak": peak,
                "anomaly_score": anomaly,
                "silence": silence,
                "clipping": clipping,
                "abnormal": abnormal,
                "voice_detected": voice_detected,
                "sample_count": state.get("sample_count", 0) + len(values),
                "frames_ingested": state.get("frames_ingested", 0) + 1,
                "native_stream_last_audio_ts": time.time(),
            }
        )

        # Retain raw history for clip summaries, including levels-only blocks.
        epoch = state["classifier_epoch"] if classifier_eligible else None
        self._classifier_buffers[cam].append((epoch, signed_values))
        self._emit_detection_events(cam)
        return state

    def update_classifier_result(
        self,
        camera_id: str,
        *,
        label: str | None,
        confidence: float,
        accepted: bool,
        source: str = "classifier",
        metrics: dict[str, Any] | None = None,
        backend: str | None = None,
        error: str | None = None,
    ) -> None:
        self.ensure_camera(camera_id)
        state = self._state[str(camera_id)]
        state["classifier_current"] = bool(accepted)
        state["classifier_label"] = label
        state["classifier_confidence"] = float(confidence or 0.0)
        state["classifier_metrics"] = dict(metrics or {})
        state["last_classifier_ts"] = time.time()
        state["last_classifier_source"] = source
        state["last_classifier_accepted"] = bool(accepted)
        if backend is not None:
            state["classifier_runtime_backend"] = backend
        state["classifier_runtime_status"] = "ready" if error is None else "error"
        state["classifier_runtime_error"] = error
        if accepted and label:
            state["last_event"] = f"audio_classifier_{label}"
            if label == "gunshot":
                state["last_gunshot_ts"] = state["last_classifier_ts"]

    async def async_start_native_stream(
        self, camera_id: str, *, identity_revision=None, selected_stream_id=None, **options
    ):
        cam = str(camera_id)

        key = (cam, selected_stream_id)
        permit = self._stream_permits.setdefault(key, object()) if selected_stream_id else None

        def check_target():
            if identity_revision is None:
                return
            if self._stream_permits.get(key) is not permit:
                raise UpdateFailed("Audio stream was revoked during startup")
            camera = self.coordinator.media_camera(cam)
            if camera.get("identity_revision") != identity_revision:
                raise UpdateFailed("Camera changed while audio startup was pending")
            profile = options.get("profile", "active")
            if profile == "active":
                profile = camera.get("stream_profile_resolved")
            stream = self.coordinator.get_stream_profiles(cam).get(profile, {})
            if (
                not stream
                or stream.get("audio_enabled") is False
                or (stream.get("stream_id") or stream.get("id")) != selected_stream_id
            ):
                raise UpdateFailed("Audio profile changed while startup was pending")

        async with self._locks.setdefault(cam, asyncio.Lock()):
            check_target()
            await self._stop_locked(cam)
            check_target()
            await self._start_locked(cam, check_target=check_target, stream_id=selected_stream_id, **options)

    async def _start_locked(
        self,
        camera_id: str,
        *,
        check_target,
        stream_id: str | None,
        stream_url: str,
        ffmpeg_path: str = "ffmpeg",
        sample_rate: int = 16000,
        chunk_size: int = 3200,
        source: str | None = None,
        profile: str = "active",
        audio_codec: str | None = None,
    ) -> None:
        self.ensure_camera(camera_id)
        cam = str(camera_id)
        self._classifier_buffers[cam].clear()
        self.set_enabled(cam, True)
        state = self._state[cam]
        state.update(
            {
                "native_stream_enabled": True,
                "native_stream_id": stream_id,
                "native_stream_revoked": False,
                "native_stream_status": "starting",
                "native_stream_error": None,
                "native_stream_warning_count": 0,
                "native_stream_last_warning": None,
                "native_stream_last_warning_ts": 0.0,
                "native_stream_dropped_chunks": 0,
                "native_stream_source": source or "rtsp",
                "native_stream_profile": str(profile or "active"),
                "native_stream_started_ts": time.time(),
                "native_stream_ffmpeg_path": ffmpeg_path,
                "native_stream_audio_codec": audio_codec,
                "native_stream_url": stream_url,
            }
        )
        self._config[cam]["native_stream_enabled"] = True
        self._config[cam]["native_stream_profile"] = str(profile or "active")
        self._config[cam]["native_stream_ffmpeg_path"] = str(ffmpeg_path or "ffmpeg")
        self._config[cam]["native_sample_rate"] = max(4000, int(sample_rate or 16000))
        self._config[cam]["native_chunk_size"] = max(512, int(chunk_size or 3200))

        task = asyncio.create_task(self._native_stream_loop(cam, check_target))
        self._native_tasks[cam] = task

    def native_owner(self, cam: str):
        return self._native_tasks.get(cam) or self._process_owners.get(cam) or self._native_processes.get(cam)

    def reconcile_streams(self, cam: str, allowed: set[str]) -> None:
        """Revoke by actual stream ID, even after a profile has been remapped."""
        for key in tuple(self._stream_permits):
            if key[0] == cam and key[1] not in allowed:
                del self._stream_permits[key]
        state = self._state.get(cam)
        task = self._native_tasks.get(cam)
        if not state or task is None or not state.get("native_stream_id") or state["native_stream_id"] in allowed:
            return
        # Re-enabling the profile in a later poll cannot revive this worker.
        state["native_stream_revoked"] = True
        # Startup rechecks the profile after process creation. Let it acquire
        # the process handle before attempting shutdown.
        if state["native_stream_status"] == "running" and cam not in self._stopping:
            state["generation"] += 1
            state["capture_generation"] += 1
            state["native_stream_status"] = "stopping"
            self._stopping.add(cam)
            task.cancel()

    async def async_stop_native_stream(self, camera_id: str, *, only_current=False) -> None:
        cam = str(camera_id)
        owner = self.native_owner(cam)
        async with self._locks.setdefault(cam, asyncio.Lock()):
            # A service Stop must not cancel a replacement started while waiting.
            # Internal shutdown always drains the current owner.
            if only_current and owner is not self.native_owner(cam):
                return
            await self._stop_locked(cam)

    async def _stop_locked(self, cam):
        task = self._native_tasks.get(cam)
        if task is not None:
            if cam not in self._stopping and not task.done():
                self._stopping.add(cam)
                task.cancel()
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if not task.cancelled():
                    raise
            if cam in self._native_tasks:
                self._finish(cam)
        # Retry a previous unconfirmed termination before allowing a restart.
        if cam in self._native_processes:
            await self._terminate(self._native_processes[cam])
            self._native_processes.pop(cam)
            self._process_owners.pop(cam, None)
            if cam in self._state:
                self._state[cam].update(native_stream_status="stopped", native_stream_error=None)
                self.coordinator.async_update_listeners()

    def _finish(self, cam):
        self._native_tasks.pop(cam, None)
        self._stopping.discard(cam)
        state = self._state.get(cam)
        if state is None:
            return
        state["generation"] += 1
        self._clear_live_indicators(state)
        state["native_stream_enabled"] = False
        state["sentinel"] = False
        state["native_stream_url"] = None
        if state["classifier_runtime_status"] == "running":
            state["classifier_runtime_status"] = "idle"
        if state.get("native_stream_status") != "error":
            state["native_stream_status"] = "stopped"
            state["native_stream_error"] = None
        self._config[cam]["native_stream_enabled"] = False
        self.coordinator.async_update_listeners()

    async def async_forget_camera(self, cam: str) -> None:
        self.reconcile_streams(cam, set())
        if cam in self._state:
            self.set_enabled(cam, False)
        await self.async_stop_native_stream(cam)
        self._state.pop(cam, None)
        self._config.pop(cam, None)
        self._classifier_buffers.pop(cam, None)

    async def async_stop_all_native_streams(self) -> None:
        cameras = set(self._native_tasks) | set(self._native_processes)
        await async_finish_cleanup(*(self.async_stop_native_stream(cam) for cam in cameras))

    async def _await_entry_ready(self):
        if getattr(self.coordinator, "entry_state", "ready") == "unloading":
            decision = getattr(self.coordinator, "unload_decision", None)
            if decision is not None:
                await decision.wait()
        return getattr(self.coordinator, "entry_state", "ready") == "ready"

    async def _native_stream_loop(self, cam: str, check_target):
        state = self._state[cam]
        conf = self._config[cam]
        ffmpeg_path = conf["native_stream_ffmpeg_path"]
        stream_url = state["native_stream_url"]
        args = [
            ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-rtsp_transport",
            "tcp",
            # Request audio during RTSP setup. Output-only -vn still allows
            # FFmpeg to receive and probe unrelated video on every microphone.
            "-allowed_media_types",
            "audio",
            "-i",
            stream_url,
            "-map",
            "0:a:0",
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(int(conf.get("native_sample_rate") or 16000)),
            "-f",
            "s16le",
            "pipe:1",
        ]

        tasks = []
        proc = None
        try:
            if not await self._await_entry_ready() or state["native_stream_revoked"]:
                return
            # A completed poll can invalidate the selection between scheduling
            # this worker and its first turn on the event loop.
            check_target()
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            self._native_processes[cam] = proc
            self._process_owners[cam] = asyncio.current_task()
            if not await self._await_entry_ready() or state["native_stream_revoked"]:
                return
            check_target()
            state["native_stream_status"] = "running"
            state["native_stream_restart_count"] += 1
            self.coordinator.async_update_listeners()
            queue = asyncio.Queue(maxsize=8)
            tasks.append(asyncio.create_task(self._consume_ffmpeg_stderr(cam, proc)))
            tasks.append(asyncio.create_task(self._consume_audio(cam, queue)))
            remainder = b""
            generation = state["capture_generation"]
            epoch = state["classifier_epoch"]
            while chunk := await proc.stdout.read(conf["native_chunk_size"]):
                if tasks[-1].done():
                    tasks[-1].result()
                state["native_stream_bytes"] += len(chunk)
                # Keep PCM16 byte alignment, but do not join a split sample
                # across two periods of enabled capture.
                if generation != state["capture_generation"]:
                    generation = state["capture_generation"]
                    if remainder:
                        chunk = chunk[1:]
                        remainder = b""
                # A classifier-only toggle keeps capture continuous. A sample
                # spanning the toggle still contributes to raw levels.
                boundary = bool(remainder) and epoch != state["classifier_epoch"]
                epoch = state["classifier_epoch"]
                chunk = remainder + chunk
                remainder = chunk[-1:] if len(chunk) % 2 else b""
                if not state["enabled"]:
                    continue
                samples = self._decode_pcm16le(chunk)
                if samples:
                    state["native_stream_frames"] += 1
                    if queue.full():
                        queue.get_nowait()
                        queue.task_done()
                        state["native_stream_dropped_chunks"] += 1
                        state["warning_recovery_samples"] = 0
                        if state.get("sentinel"):
                            self.coordinator.sentinel.capture_gap(cam)
                    queue.put_nowait((generation, epoch, samples, boundary))
                    if queue.full():
                        # A buffered stdout.read can complete synchronously
                        # throughout FFmpeg's startup burst. Give the consumer
                        # a turn before discarding audio. A blocked consumer
                        # still uses the bounded oldest-first drop path above.
                        await asyncio.sleep(0)
            # Only natural EOF drains the bounded queue. An explicit Stop
            # cancels capture and inference immediately.
            state.update(native_stream_status="error", native_stream_error="Audio stream ended")
            await asyncio.wait_for(queue.join(), timeout=2)
            if tasks[-1].done():
                tasks[-1].result()
        except FileNotFoundError:
            state.update(native_stream_status="error", native_stream_error="FFmpeg executable not found")
        except Exception as err:
            state.update(native_stream_status="error", native_stream_error=type(err).__name__)
        finally:
            self._stopping.add(cam)
            try:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                if proc is not None:
                    await self._terminate(proc)
                    self._native_processes.pop(cam, None)
                    self._process_owners.pop(cam, None)
            except Exception as err:
                state.update(native_stream_status="error", native_stream_error=type(err).__name__)
            finally:
                self._finish(cam)

    async def _consume_audio(self, cam, queue):
        state = self._state[cam]
        while True:
            generation, epoch, samples, boundary = await queue.get()
            try:
                if state["enabled"] and generation == state["capture_generation"] and cam not in self._stopping:
                    if epoch == state["classifier_epoch"]:
                        if boundary:
                            await self.coordinator.async_ingest_audio_samples(cam, samples[:1], False)
                            samples = samples[1:]
                        if samples:
                            # A log line is not a failed stream. Clear its live
                            # warning only after five seconds of decoded PCM.
                            if (state["native_stream_status"] == "running" and state["native_stream_error"]
                                    and state["native_stream_error"] == state["native_stream_last_warning"]):
                                state["warning_recovery_samples"] += len(samples)
                                if state["warning_recovery_samples"] >= 5 * self._config[cam]["native_sample_rate"]:
                                    state["native_stream_error"] = None
                            if state.get("sentinel"):
                                self.coordinator.sentinel.feed(cam, samples)
                            await self.coordinator.async_ingest_audio_samples(cam, samples)
                    else:
                        # A classifier toggle does not disable raw audio analytics.
                        await self.coordinator.async_ingest_audio_samples(cam, samples, False)
            finally:
                queue.task_done()

    @staticmethod
    async def _terminate(proc):
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
        try:
            await asyncio.wait_for(proc.communicate(), timeout=2)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await asyncio.wait_for(proc.communicate(), timeout=2)
        await asyncio.wait_for(proc.wait(), timeout=2)

    async def _consume_ffmpeg_stderr(self, camera_id: str, proc: asyncio.subprocess.Process) -> None:
        if proc.stderr is None:
            return
        while True:
            try:
                line = await proc.stderr.readline()
            except ValueError:
                # StreamReader discards oversized lines. Keep draining the
                # pipe so a noisy FFmpeg process cannot block capture.
                line = b"oversized diagnostic"
            if not line:
                return
            if not line.strip():
                continue
            state = self._state[str(camera_id)]
            if state["native_stream_status"] != "running":
                continue
            warning = _stream_warning(line)
            state["native_stream_warning_count"] += 1
            state["native_stream_last_warning"] = warning
            state["native_stream_last_warning_ts"] = time.time()
            state["native_stream_error"] = warning
            state["warning_recovery_samples"] = 0
            self._debug_native(
                str(camera_id),
                "debug",
                "audio_native_stream_stderr",
                "ffmpeg stderr",
                context={"warning": warning},
            )

    def _decode_pcm16le(self, chunk: bytes) -> array:
        samples = array("h")
        samples.frombytes(chunk[:len(chunk) & ~1])
        if sys.byteorder != "little":
            samples.byteswap()
        return samples

    def _normalize_waveform_sample(self, value: int | float) -> float:
        # ffmpeg emits signed PCM16 integers, including +/-1 near silence.
        # Floats in [-1, 1] are already-normalized service input.
        if isinstance(value, int):
            return max(-1.0, min(value / 32768.0, 1.0))
        try:
            sample = float(value)
        except (TypeError, ValueError):
            return 0.0

        if -1.0 <= sample <= 1.0:
            return max(-1.0, min(sample, 1.0))

        if -32768.0 <= sample <= 32767.0:
            return max(-1.0, min(sample / 32768.0, 1.0))

        return max(-1.0, min(sample, 1.0))

    def _detect_voice(self, values: list[float], level: float, threshold: float) -> bool:
        if level < threshold or not values:
            return False
        start = len(values) // 4
        end = len(values) // 2
        mid_band = values[start:end] or values
        mid_energy = sum(mid_band) / len(mid_band)
        peak = max(values)
        spread = peak - min(values)
        return mid_energy > (level * 0.6) and spread > max(threshold * 0.25, 0.01)

    def _emit_detection_events(self, camera_id: str) -> None:
        state = self._state[camera_id]
        now = time.time()
        cooldown = self._config[camera_id]["cooldown_seconds"]

        if now - state["last_event_ts"] < cooldown:
            return

        event = None
        if state["abnormal"]:
            event = "audio_abnormal"
        elif state["clipping"]:
            event = "audio_clipping"
        elif state["silence"]:
            event = "audio_silence"
        elif state["voice_detected"]:
            event = "audio_voice_detected"

        if not event:
            return

        state["last_event"] = event
        state["last_event_ts"] = now

        push = getattr(self.coordinator, "_push_debug_event", None)
        if callable(push):
            push(
                level="info",
                category="audio",
                event=event,
                message=f"Audio detection event for camera {camera_id}",
                camera_id=camera_id,
                context={
                    "level": state["level"],
                    "baseline": state["baseline"],
                    "peak": state["peak"],
                    "anomaly_score": state["anomaly_score"],
                    "voice_detected": state["voice_detected"],
                    "frames_ingested": state.get("frames_ingested", 0),
                    "native_stream_status": state.get("native_stream_status"),
                },
            )

    def _debug_native(
        self,
        camera_id: str,
        level: str,
        event: str,
        message: str,
        *,
        context: dict[str, Any] | None = None,
        error: Any | None = None,
    ) -> None:
        push = getattr(self.coordinator, "_push_debug_event", None)
        if callable(push):
            payload = dict(context or {})
            if error is not None and "error" not in payload:
                payload["error"] = str(error)
            push(
                level=level,
                category="audio",
                event=event,
                message=message,
                camera_id=str(camera_id),
                context=payload,
            )
