"""Opt-in recorder-wide sound monitoring. All audio stays on the HA host."""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import suppress
import logging
import math
import time

from .audio_model import DEFAULT_SOUNDS, HOP, SOUNDS, WINDOW, load_model
from .const import DOMAIN
from .helpers import async_finish_cleanup

_LOGGER = logging.getLogger(__name__)
OPTION = "audio_sentinel_enabled"
CHANNELS_OPTION = "audio_sentinel_channels"
SOUNDS_OPTION = "audio_sentinel_sounds"
PROFILES_OPTION = "audio_sentinel_profiles"
FRESH_SECONDS = 15
SAMPLE_RATE = 16000
# Cover the final analysis window and a short delay through the camera speaker.
TALK_TAIL_SECONDS = 2


def _timed_classify(model, window):
    """Measure inference on the worker, independently of HA scheduling delays."""
    started = time.perf_counter()
    scores = model.classify(window)
    return scores, started, time.perf_counter()


class AudioSentinel:
    def __init__(self, coordinator):
        self.c = coordinator
        configured = getattr(coordinator.entry, "options", {}).get(SOUNDS_OPTION)
        self.sounds = frozenset(DEFAULT_SOUNDS if configured is None else configured) & SOUNDS.keys()
        self.profiles = dict(getattr(coordinator.entry, "options", {}).get(PROFILES_OPTION, {}))
        saved = getattr(coordinator.entry, "options", {}).get(CHANNELS_OPTION, "all")
        # Only an explicit "all" (or a legacy entry) includes newly discovered cameras.
        self.channels = None if saved == "all" else frozenset(
            map(str, saved if isinstance(saved, (list, tuple)) else [])
        )
        self.lock = asyncio.Lock()
        self.task = None
        self.status = "off"
        self.sessions = {}
        self._closing = {}
        self._cleanup_failed = False
        self.paused = set()
        self.pending = {}
        self.wake = asyncio.Event()
        self.last = {}
        self.dropped = 0
        self.windows = 0
        self.analysed = 0
        self._timings = deque(maxlen=32)
        self._averages = {}
        self._hop = HOP
        self._speech_until = {}

    def note_talk(self, cam, revision):
        """Timestamp actual outgoing audio, independent of microphone ownership."""
        self._speech_until[cam] = (revision, time.monotonic() + TALK_TAIL_SECONDS)

    def _guard_speech(self, cam, revision):
        target, deadline = self._speech_until.get(cam, (None, 0))
        return target == revision and time.monotonic() < deadline

    @property
    def enabled(self):
        return self.task is not None and not self.task.done()

    def includes(self, cam):
        return self.channels is None or str(cam) in self.channels

    def select_sounds(self, sounds, profiles=None):
        """Change recorder-wide event filters without restarting microphone taps."""
        self.sounds = set(sounds)
        if profiles is not None:
            self.profiles = profiles

        def matches(cam, label, confidence):
            profile = self.profiles.get(cam, {})
            return (label in profile.get("sounds", self.sounds)
                    and confidence >= profile.get("thresholds", {}).get(label, 0))

        if not matches(self.last.get("channel"), self.last.get("label"), self.last.get("confidence", 0)):
            self.last.clear()
        for cam, session in self.sessions.items():
            state = session["state"]
            if not matches(cam, state["classifier_label"], state.get("classifier_confidence") or 0):
                self._cancel_expiry(session)
                state.update(classifier_current=False, classifier_label="ambient", classifier_confidence=0.0)
        self.c.async_update_listeners()

    async def select_channels(self, channels):
        """Called under lock. Retain existing taps and invalidate removed work first."""
        self.channels = None if channels == "all" else frozenset(channels)
        if self.last and not self.includes(self.last["channel"]):
            self.last.clear()
        try:
            if self.enabled:
                await self._release_many([cam for cam in self.sessions if not self.includes(cam)])
                if self.status in ("running", "retrying"):
                    await self._reconcile()
        finally:
            self.c.async_update_listeners()

    def start(self):
        if not self.enabled:
            self.status = "loading"
            self.paused.clear()
            self.last.clear()
            self.dropped = 0
            self.windows = 0
            self.analysed = 0
            self._timings.clear()
            self._averages.clear()
            self._hop = HOP
            self.task = self.c.entry.async_create_background_task(
                self.c.hass, self._run(), "Hikvision Audio Sentinel"
            )
        self.c.async_update_listeners()

    async def stop(self):
        task, self.task = self.task, None
        if task:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self.pending.clear()
        self.wake.clear()
        self.status = "stopping"
        try:
            await self._release_many(list(self.sessions))
        finally:
            self.status = "cleanup_failed" if self._closing else "off"
            self.c.async_update_listeners()

    def pause(self, cam):
        # A deliberate per-channel stop must win over the reconnect timer.
        if self.enabled and self.includes(cam):
            self.paused.add(cam)
            self.pending.pop(cam, None)
            session = self.sessions.get(cam)
            if session:
                self._cancel_expiry(session)
                state = session["state"]
                state["sentinel"] = False
                state["classifier_current"] = False
                if (self.c.audio.get_state(cam) is state
                        and self.c.audio.native_owner(cam) is session["owner"]):
                    self.c.audio.set_classifier_enabled(cam, session["classifier"])
                    if session["owned"]:
                        self.c.audio.set_enabled(cam, session["enabled"])

    async def _release_many(self, channels):
        # Invalidate the entire selection before the first stop can yield.
        for cam in channels:
            self._detach(cam)
        try:
            await async_finish_cleanup(*(self._drain(cam, owner) for cam, owner in self._closing.items()))
        finally:
            # Stream shutdown publishes intermediate states during a normal
            # stop. Report failure only after the cleanup attempt finishes.
            self._cleanup_failed = bool(self._closing)

    async def _drain(self, cam, owner):
        audio = self.c.audio
        if audio.native_owner(cam) is owner:
            await audio.async_stop_native_stream(cam, only_current=True)
        if self._closing.get(cam) is owner:
            del self._closing[cam]

    def _detach(self, cam):
        session = self.sessions.pop(cam, None)
        self.pending.pop(cam, None)
        if not session:
            return
        self._cancel_expiry(session)
        audio = self.c.audio
        state = audio.get_state(cam)
        owner = audio.native_owner(cam)
        if state is not session["state"] or (owner is not None and owner is not session["owner"]):
            return
        state["sentinel"] = False
        state["classifier_current"] = False
        if cam not in self.paused:
            audio.set_classifier_enabled(cam, session["classifier"])
        if session["owned"]:
            if cam not in self.paused:
                audio.set_enabled(cam, session["enabled"])
            if owner is not None:
                self._closing[cam] = owner

    async def _attach(self, cam):
        audio = self.c.audio
        if (not self.enabled or not self.includes(cam) or cam in self.paused
                or cam in self._closing or self.c.entry_state != "ready"):
            return
        camera = self.c.media_camera(cam)
        if (not camera or camera.get("online") is False or not camera.get("identity_revision")
                or camera.get("card_visible") is False or not self.c.last_update_success):
            return
        audio.ensure_camera(cam)
        state = audio.get_state(cam)
        owner = audio.native_owner(cam)
        owned = owner is None
        session = dict(state=state, owned=owned, enabled=state["enabled"],
                       classifier=state["classifier_enabled"], revision=camera["identity_revision"],
                       samples=[], overlap=0, cooldown={}, analysed=0, fed=None)
        if owned:
            await self.c.async_start_native_audio_stream(
                cam, ffmpeg_path=self.c.entry.options.get("ffmpeg_path") or "ffmpeg",
                enable_classifier=True,
            )
        elif not state["enabled"] or audio.get_classifier_sample_rate(cam) != 16000:
            return  # Never replace a deliberately disabled or incompatible tap.
        else:
            audio.set_classifier_enabled(cam, True)
        session["owner"] = audio.native_owner(cam)
        session["generation"] = state["generation"]
        self.sessions[cam] = session
        state["sentinel"] = True
        state["classifier_current"] = False
        audio.set_classifier_runtime_state(cam, status="ready", backend="yamnet", error=None)

    def _current(self, cam, session):
        audio = self.c.audio
        state = session["state"]
        return (
            self.enabled and self.includes(cam) and self.sessions.get(cam) is session and cam not in self.paused
            and self.c.entry_state == "ready" and audio.get_state(cam) is state
            and state["generation"] == session["generation"] and state["enabled"]
            and state["classifier_enabled"] and not state.get("native_stream_revoked")
            and state["native_stream_status"] == "running"
            and audio.native_owner(cam) is session["owner"]
            and self.c.media_camera(cam).get("identity_revision") == session["revision"]
            and self.c.media_camera(cam).get("online") is not False
        )

    async def _reconcile(self):
        if self.c.entry_state != "ready" or self.c.recorder_mismatch:
            return
        audio = self.c.audio
        now = time.time()
        retiring = []
        for cam, session in list(self.sessions.items()):
            state = session["state"]
            if not self._fresh(session, now):
                self._expire(cam, session)
            last = max(state["native_stream_last_audio_ts"], state["native_stream_started_ts"])
            if (not self.includes(cam) or cam in self.paused or audio.native_owner(cam) is not session["owner"]
                    or self.c.media_camera(cam).get("identity_revision") != session["revision"]
                    or self.c.media_camera(cam).get("online") is False
                    or not state["enabled"] or not state["classifier_enabled"]
                    or (session["owned"] and now - last > 25)):
                retiring.append(cam)
        try:
            await self._release_many(retiring)
        except Exception as err:
            # Keep healthy channels processing while the failed stops retry.
            _LOGGER.warning("Audio Sentinel cleanup pending (%s)", type(err).__name__)
        for camera in self.c.data.get("cameras", []):
            cam = str(camera["id"])
            if cam in self.sessions or not self.includes(cam):
                continue
            try:
                await self._attach(cam)
            except Exception as err:
                _LOGGER.debug("Audio Sentinel channel %s unavailable (%s)", cam, type(err).__name__)
        if self.status == "retrying":
            self.status = "running"
        self.c.async_update_listeners()

    async def _run(self):
        if self._closing:
            async with self.lock:
                try:
                    await self._release_many([])
                except Exception as err:
                    _LOGGER.warning("Audio Sentinel cleanup pending at restart (%s)", type(err).__name__)
        while True:
            try:
                path = self.c.hass.config.path(".storage", DOMAIN)
                model = await self.c.hass.async_add_executor_job(load_model, path)
                break
            except Exception as err:
                self.status = "model_error"
                _LOGGER.warning("Audio Sentinel model unavailable (%s), retrying in 5 minutes", type(err).__name__)
                self.c.async_update_listeners()
                await asyncio.sleep(300)
        self.status = "running"
        next_check = 0
        while True:
            try:
                if time.monotonic() >= next_check:
                    async with self.lock:
                        await self._reconcile()
                    next_check = time.monotonic() + 10
                if not self.pending:
                    self.wake.clear()
                    async with asyncio.timeout(max(0, next_check - time.monotonic())):
                        await self.wake.wait()
                    continue
                cam = next(iter(self.pending))
                session, generation, window, queued = self.pending.pop(cam)
                guard_speech = session.pop("pending_talk", False)
                if generation != session["state"]["generation"] or not self._current(cam, session):
                    continue
                submitted = time.perf_counter()
                scores, started, finished = await self.c.hass.async_add_executor_job(
                    _timed_classify, model, window
                )
                resumed = time.perf_counter()
                if generation == session["state"]["generation"] and self._current(cam, session):
                    self._record_timing(queued, submitted, started, finished, resumed)
                    if guard_speech and "speech" in scores:
                        # Never change the shared model result or mask other classes.
                        scores = {key: value for key, value in scores.items() if key != "speech"}
                    self._publish(cam, session, scores)
            except TimeoutError:
                continue
            except Exception as err:
                self.status = "retrying"
                _LOGGER.warning("Audio Sentinel retrying after %s", type(err).__name__)
                self.c.async_update_listeners()
                await asyncio.sleep(5)

    def _record_timing(self, queued, submitted, started, finished, resumed):
        self.analysed += 1
        self._timings.append((submitted - queued, started - submitted,
                              finished - started, resumed - finished))
        # Calculate once per result, not on every channel's sensor read.
        self._averages = {
            key: round(1000 * sum(values) / len(values), 1)
            for key, values in zip(
                ("queue_ms", "executor_wait_ms", "model_ms", "resume_ms"),
                zip(*self._timings, strict=True), strict=True
            )
        }
        # The diagnostic average lags a sudden slowdown. React within two
        # evaluations, then ease back towards normal overlap as load falls.
        # Queue time already reflects other cameras waiting for this worker.
        if len(self._timings) >= 2:
            active = sum(s["fed"] is not None and resumed - s["fed"] < 2
                         for s in self.sessions.values())
            recent = (self._timings[-2], self._timings[-1])
            cost_ms = round(1000 * sum(sum(row[1:]) for row in recent) / len(recent), 1)
            # Keep 10% headroom. Restore overlap by at most 5% per result
            # so one unusually fast evaluation cannot flood the queue.
            step = math.ceil(cost_ms * max(1, active) * 1.1 * SAMPLE_RATE / 1000)
            self._hop = min(WINDOW, max(HOP, step, int(self._hop * 0.95)))
            self._averages["step_ms"] = round(1000 * self._hop / SAMPLE_RATE, 1)

    def capture_gap(self, cam):
        """Do not combine PCM from opposite sides of a dropped capture block."""
        if session := self.sessions.get(cam):
            session["samples"].clear()
            session["overlap"] = 0

    def feed(self, cam, samples):
        """Only native PCM enters the model. Keep at most one queued window per camera."""
        session = self.sessions.get(cam)
        if not session:
            return
        if session["state"]["generation"] != session["generation"]:
            session["generation"] = session["state"]["generation"]
            self.capture_gap(cam)
        if not self._current(cam, session):
            return
        session["fed"] = time.perf_counter()
        buf = session["samples"]
        # Apply a longer step to the very next window, even if part of it
        # is buffered already. Only trim PCM copied into the previous one.
        overlap = WINDOW - self._hop
        if session["overlap"] > overlap:
            del buf[:session["overlap"] - overlap]
            session["overlap"] = overlap
        buf.extend(samples)
        while len(buf) >= WINDOW:
            self.windows += 1
            if cam in self.pending:
                self.dropped += 1
            # Snapshot the guard with the window, even when inference finishes
            # after talk has stopped or the queued window gets replaced.
            session["pending_talk"] = self._guard_speech(cam, session["revision"])
            self.pending[cam] = session, session["generation"], buf[:WINDOW], time.perf_counter()
            del buf[:self._hop]
            session["overlap"] = overlap
            self.wake.set()

    @staticmethod
    def _fresh(session, now):
        return 0 <= now - session["analysed"] < FRESH_SECONDS

    @staticmethod
    def _cancel_expiry(session):
        timer = session.pop("expiry", None)
        if timer is not None:
            timer.cancel()

    def _expire(self, cam, session):
        """Clear a live indication even if the inference worker is stalled."""
        self._cancel_expiry(session)
        state = session["state"]
        if (self.sessions.get(cam) is not session or self.c.audio.get_state(cam) is not state
                or not state.get("sentinel") or not state["classifier_current"]):
            return
        now = time.time()
        if self._fresh(session, now):
            session["expiry"] = asyncio.get_running_loop().call_later(
                FRESH_SECONDS - (now - session["analysed"]), self._expire, cam, session
            )
            return
        state["classifier_current"] = False
        self.c.async_update_listeners()

    def _publish(self, cam, session, scores):
        self.status = "running"
        now = time.time()
        session["analysed"] = now
        conf = self.c.audio.get_config(cam)
        threshold = float(conf["classifier_threshold"])
        profile = self.profiles.get(cam, {})
        sounds = profile.get("sounds", self.sounds)
        thresholds = profile.get("thresholds", {})
        accepted = [(key, score) for key, score in scores.items()
                    if key in sounds and score > 0 and score >= thresholds.get(key, threshold)]
        label, score = max(accepted, key=lambda item: item[1], default=("ambient", 0.0))
        state = session["state"]
        before = state["classifier_current"], state["classifier_label"]
        self.c.audio.update_classifier_result(
            cam, label=label if accepted else "ambient", confidence=score if accepted else 0.0,
            accepted=bool(accepted), source="yamnet", backend="yamnet",
        )
        if accepted and "expiry" not in session:
            session["expiry"] = asyncio.get_running_loop().call_later(FRESH_SECONDS, self._expire, cam, session)
        elif not accepted:
            self._cancel_expiry(session)
        changed = before != (state["classifier_current"], state["classifier_label"])
        for key, value in sorted(accepted, key=lambda item: item[1]):
            if time.monotonic() < session["cooldown"].get(key, 0):
                continue
            session["cooldown"][key] = time.monotonic() + float(conf["classifier_rearm_seconds"])
            payload = {
                **self.c._event_identity(cam), "channel": cam, "label": key,
                "camera_name": self.c.media_camera(cam).get("name") or f"Camera {cam}",
                "confidence": round(value, 4), "threshold": thresholds.get(key, threshold), "backend": "yamnet",
                "source": "yamnet", "sentinel": True,
            }
            self.last = dict(label=key, channel=cam, confidence=payload["confidence"], timestamp=now)
            self.c.hass.bus.async_fire(f"{DOMAIN}_audio_detected", payload)
            if history := getattr(self.c, "sentinel_history", None):
                history.record(cam, now, key, payload["confidence"])
            if key == "gunshot":
                state["last_gunshot_ts"] = now
                self.c.hass.bus.async_fire(f"{DOMAIN}_gunshot_detected", payload)
            changed = True
        if changed:
            self.c.async_update_listeners()

    def listening(self):
        now = time.time()
        return [cam for cam, s in self.sessions.items()
                if self._current(cam, s) and self._fresh(s, now)]

    def summary(self):
        available = [str(cam["id"]) for cam in self.c.data.get("cameras", [])]
        channels = available if self.channels is None else sorted(self.channels)
        listening = self.listening()
        talk = getattr(self.c, "talk_session", None)
        return {
            "talkback_channel": talk.channel if talk and talk.transmitting else None,
            "sentinel_enabled": self.enabled,
            "sentinel_status": "cleanup_failed" if self._cleanup_failed else self.status,
            "sentinel_cleanup_pending": sorted(self._closing),
            "sentinel_channels": "all" if self.channels is None else channels,
            "sentinel_available": available,
            "sentinel_sound_options": list(SOUNDS),
            "sentinel_sound_defaults": list(DEFAULT_SOUNDS),
            "sentinel_sounds": sorted(self.sounds),
            "sentinel_total": len(channels), "sentinel_listening": listening,
            "sentinel_missing": [cam for cam in channels if cam not in listening] if self.enabled else [],
            "sentinel_last": dict(self.last), "sentinel_dropped": self.dropped,
            "sentinel_diagnostics": {
                "windows": self.windows, "analysed": self.analysed,
                "pending": len(self.pending), "timing_samples": len(self._timings),
                **self._averages,
            },
        }
