from __future__ import annotations

import asyncio
import logging
import re
import time
import xml.etree.ElementTree as ET
from contextlib import suppress
from datetime import datetime, timedelta
from functools import cached_property
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

from aiohttp import ClientError, ClientResponseError
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import alarm
from .motion_history import MotionHistory, SentinelHistory, motion_store, sentinel_store
from .audio import HikvisionAudioManager
from .audio_classifier import HikvisionAudioClassifier
from .sentinel import AudioSentinel
from .const import (
    CONF_DEBUG_CATEGORIES,
    CONF_DEBUG_ENABLED,
    CONF_HOST,
    CONF_PLAYBACK_CLOCK,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_USE_HTTPS,
    CONF_USERNAME,
    CONF_VERIFY_SSL,
    DEFAULT_RTSP_PORT,
    DEFAULT_STREAM_MODE,
    DEFAULT_STREAM_PROFILE,
    DOMAIN,
    STREAM_MODE_RTSP,
    STREAM_MODE_RTSP_DIRECT,
    STREAM_MODE_SNAPSHOT,
    STREAM_MODE_WEBRTC,
    STREAM_MODE_WEBRTC_DIRECT,
)
from .debug import HikvisionDebugManager, sanitize_debug
from .digest import DigestAuth, RequestCounter
from . import talk
from .helpers import (
    async_finish_cleanup,
    build_rtsp_direct_url,
    build_rtsp_url,
    choose_stream_by_profile,
    coerce_bool,
    inject_rtsp_credentials,
    merge_storage_sources,
    normalize_stream_profile,
    parse_input_proxy_channels,
    parse_storage_capabilities_xml,
    parse_storage_xml,
    parse_streaming_channels,
    registered_recorder_serial,
    safe_find_text,
    url_host,
)
from .video import HikvisionVideoManager
from .video_classifier import HikvisionVideoClassifier

_LOGGER = logging.getLogger(__name__)


class HikvisionEndpointError(UpdateFailed):
    def __init__(
        self,
        *,
        method: str,
        path: str,
        status: int | None = None,
        body: str | None = None,
        classification: str = "request_error",
        detail: str | None = None,
    ):
        self.method = method
        self.path = path
        self.status = status
        self.body = body
        self.classification = classification
        self.detail = detail
        parts = [f"{method} {path}", classification]
        if status is not None:
            parts.append(f"status={status}")
        if detail:
            parts.append(detail)
        super().__init__(" | ".join(parts))


def _ensure_utc_datetime(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        local_tz = getattr(dt_util, "DEFAULT_TIME_ZONE", None) or dt_util.UTC
        value = value.replace(tzinfo=local_tz)
    return dt_util.as_utc(value)


def _parse_hikvision_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = dt_util.parse_datetime(text)
    except (TypeError, ValueError):
        parsed = None
    if parsed is not None:
        return _ensure_utc_datetime(parsed)
    for fmt in ("%Y%m%dT%H%M%SZ", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S"):
        try:
            parsed = datetime.strptime(text, fmt)
            if fmt.endswith("Z"):
                parsed = parsed.replace(tzinfo=dt_util.UTC)
            return _ensure_utc_datetime(parsed)
        except ValueError:
            continue
    return None


def _format_rtsp_playback_timestamp(value: str | None) -> str | None:
    parsed = _parse_hikvision_dt(value)
    if parsed is None:
        return None
    return dt_util.as_utc(parsed).strftime("%Y%m%dT%H%M%SZ")


def _recording_track_id(channel: str) -> str:
    """Recordings use the channel number followed by the main stream suffix."""
    if not channel.isascii() or not channel.isdecimal() or int(channel) <= 0:
        raise UpdateFailed("Invalid recording channel")
    return f"{int(channel)}01"


def _matches_track(parts, expected: str) -> bool:
    # Some recorders only include the track number in the playback URI.
    ids = re.findall(r"/(?:tracks?|channels?)/(\d+)(?=/|$)", parts.path, re.I)
    ids.extend(
        value for key, value in parse_qsl(parts.query, keep_blank_values=True) if key.lower() == "trackid"
    )
    return all(value == expected for value in ids)


def _inject_rtsp_playback_window(
    playback_uri: str | None, requested_time: str | None, end_time: str | None = None
) -> str | None:
    """Normalize Hikvision playback RTSP URIs while preserving seek intent."""
    if not playback_uri:
        return playback_uri

    try:
        parts = urlsplit(playback_uri)
        query_items = parse_qsl(parts.query, keep_blank_values=True)
        query = dict(query_items)

        path = parts.path[:-1] if parts.path.endswith("/") else parts.path

        start_stamp = _format_rtsp_playback_timestamp(requested_time or query.get("starttime"))
        if start_stamp:
            query["starttime"] = start_stamp

        if end_time or "endtime" in query:
            end_stamp = _format_rtsp_playback_timestamp(end_time or query.get("endtime"))
            if end_stamp:
                query["endtime"] = end_stamp
            else:
                query.pop("endtime", None)

        return urlunsplit((parts.scheme, parts.netloc, path, urlencode(query), parts.fragment))
    except Exception:
        return playback_uri


class HikvisionCoordinator(DataUpdateCoordinator):
    entry_state = "ready"
    talk_session = None
    speaker_queue = None
    recorder_device_id: str | None = None
    expected_serial: str | None = None
    recorder_mismatch = False
    motion_history: MotionHistory | None = None
    sentinel_history: SentinelHistory | None = None
    _resume_alerts = False
    _alarm_stream_task: asyncio.Task | None = None

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry):
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=timedelta(seconds=30),
        )
        self.hass = hass
        self.entry = entry
        self.host = entry.data[CONF_HOST]
        self.port = entry.data[CONF_PORT]
        self.username = entry.data[CONF_USERNAME]
        self.password = entry.data[CONF_PASSWORD]
        self.use_https = entry.data.get(CONF_USE_HTTPS, True)
        self.verify_ssl = entry.data.get(CONF_VERIFY_SSL, False)
        self.rtsp_port = DEFAULT_RTSP_PORT
        self._alarm_states = {"stream_connected": False}
        # Per-camera history survives event-stream reconnects, unlike live alarm states.
        self.last_motion_at: dict[str, str] = {}
        self.motion_history = MotionHistory(motion_store(hass, entry.entry_id))
        self.sentinel_history = SentinelHistory(sentinel_store(hass, entry.entry_id))
        self._alarm_inputs = []
        self._ptz_capability_cache: dict[str, tuple] = {}
        self._control_locks: dict[str, asyncio.Lock] = {}
        self._playback_debug_by_camera: dict[str, list[dict]] = {}
        self._stream_profile_by_camera: dict[str, str] = {
            str(k): normalize_stream_profile(v)
            for k, v in entry.options.get("stream_profile_by_camera", {}).items()
        }
        self._debug_enabled = bool(entry.options.get(CONF_DEBUG_ENABLED, False))
        self._debug_categories = {
            str(v).lower() for v in entry.options.get(CONF_DEBUG_CATEGORIES, ()) if str(v).strip()
        }
        self._debug_manager = HikvisionDebugManager(max_entries=300)
        self.session = async_get_clientsession(hass)
        self.digest = DigestAuth(self.username, self.password)
        self.audio = HikvisionAudioManager(hass, self)
        self.sentinel = AudioSentinel(self)
        self.audio_classifier = HikvisionAudioClassifier()
        self.video = HikvisionVideoManager(hass, self)
        self.video_classifier = HikvisionVideoClassifier()
        for manager, field in ((self.video, "model_source"), (self.audio, "classifier_model_source")):
            if entry.options.get(field):
                manager._defaults[field] = entry.options[field]

    async def async_ingest_audio_samples(
        self, camera_id: str, samples: list[int | float], classifier_eligible=True, *, classify_once=False
    ) -> None:
        if not self.media_camera(camera_id):
            return
        indicators = ("abnormal", "voice_detected", "clipping", "silence")
        previous = self.audio.get_state(camera_id) or {}
        before = tuple(previous.get(key, False) for key in indicators)
        state = self.audio.ingest_samples(str(camera_id), samples, classifier_eligible=classifier_eligible)
        if not state:
            return

        self._push_debug_event(
            category="audio",
            event="audio_samples_ingested",
            message=f"Ingested audio samples for camera {camera_id}",
            camera_id=str(camera_id),
            context={
                "sample_count": len(samples),
                "level": state.get("level"),
                "peak": state.get("peak"),
                "frames_ingested": state.get("frames_ingested"),
            },
        )
        # Publish both edges before inference can yield to another ingestion.
        now = time.monotonic()
        if state.get("sentinel"):
            # One recorder refresh already includes all listening channels.
            # Preserve every binary edge between these shared refreshes.
            if now - self.audio.last_sentinel_publish >= 1:
                self.audio.last_sentinel_publish = now
                self.async_update_listeners()
            else:
                for key, old in zip(indicators, before, strict=True):
                    if old != state[key]:
                        self.audio.publish_indicator(camera_id, key)
        elif before != tuple(state[key] for key in indicators) or now - state["last_publish"] >= 1:
            state["last_publish"] = now
            self.async_update_listeners()
        if not classifier_eligible or state["inference_pending"] or state.get("sentinel"):
            return
        state["inference_pending"] = True
        generation = state["generation"]
        try:
            await self._maybe_run_audio_classifier(str(camera_id), classify_once=classify_once)
        finally:
            state["inference_pending"] = False
            if (
                self.audio.get_state(str(camera_id)) is state
                and state["generation"] == generation
                and state["classifier_runtime_status"] == "running"
            ):
                self.audio.set_classifier_runtime_state(str(camera_id), status="idle")
                self.async_update_listeners()

    def _event_identity(self, camera_id: str) -> dict:
        entry_id = self.entry.entry_id
        return {
            "entry_id": entry_id,
            "camera_id": str(camera_id),
            "recorder_serial": self.data.get("nvr", {}).get("serial_number"),
            "camera_key": f"{entry_id}:{camera_id}",
        }

    def _camera_motion_active(self, camera_id: str) -> bool:
        return bool(self.data.get("alarm_states", {}).get(f"motion_{camera_id}", False))

    async def _maybe_run_audio_classifier(self, camera_id: str, *, classify_once=False) -> None:
        state = self.audio.get_state(camera_id)
        if not state:
            return
        generation = state["generation"]
        if not (classify_once or state.get("classifier_enabled")):
            return
        if not (state.get("abnormal") or state.get("voice_detected") or state.get("clipping")):
            return

        config = self.audio.get_config(str(camera_id))
        now = dt_util.utcnow().timestamp()
        last_ts = float(state.get("last_classifier_ts") or 0.0)
        min_interval = float(config.get("classifier_min_interval_seconds") or 0.0)
        if min_interval > 0 and (now - last_ts) < min_interval:
            return
        if state.get("last_classifier_accepted"):
            rearm = float(config.get("classifier_rearm_seconds") or 0.0)
            if rearm > 0 and (now - last_ts) < rearm:
                return

        clip = self.audio.get_classifier_clip(camera_id)
        if classify_once and not state["classifier_enabled"]:
            # The opt-in applies to this call alone. Keep raw history for summaries.
            clip = clip[-1:]
        self.audio.set_classifier_runtime_state(
            camera_id,
            status="running",
            backend=str(config.get("classifier_backend") or "yamnet"),
            error=None,
        )
        result = await self.audio_classifier.classify_clip(
            self.hass,
            camera_id,
            clip,
            sample_rate=self.audio.get_classifier_sample_rate(camera_id),
            preferred_backend=str(config.get("classifier_backend") or "yamnet"),
            model_source=config.get("classifier_model_source"),
        )
        if (
            generation != state["generation"]
            or not state["enabled"]
            or self.audio.get_state(camera_id) is not state
        ):
            return
        if not self.media_camera(camera_id):
            self.audio.set_classifier_runtime_state(camera_id, status="idle")
            return
        if not result:
            self.audio.set_classifier_runtime_state(camera_id, status="idle")
            return

        label = result.get("label")
        confidence = float(result.get("confidence", 0.0) or 0.0)
        threshold = float(config.get("classifier_threshold") or 0.0)
        accepted = bool(label) and confidence >= threshold and label != "ambient"
        source = str(result.get("source") or "classifier")
        backend = str(result.get("backend") or source)
        error = result.get("error")

        self.audio.update_classifier_result(
            str(camera_id),
            label=label,
            confidence=confidence,
            accepted=accepted,
            source=source,
            metrics=result.get("metrics", {}),
            backend=backend,
            error=error,
        )

        self._push_debug_event(
            level="info" if accepted else "debug",
            category="audio",
            event="audio_classifier_result",
            message=f"Audio classifier produced {label} for camera {camera_id}",
            camera_id=camera_id,
            context={
                "label": label,
                "confidence": confidence,
                "threshold": threshold,
                "accepted": accepted,
                "source": source,
                "backend": backend,
                "metrics": result.get("metrics", {}),
                "error": error,
            },
        )

        if accepted:
            payload = {
                **self._event_identity(camera_id),
                "label": label,
                "confidence": confidence,
                "threshold": threshold,
                "backend": backend,
                "source": source,
            }
            self.hass.bus.async_fire(f"{DOMAIN}_audio_detected", payload)
            if label == "gunshot":
                self.hass.bus.async_fire(f"{DOMAIN}_gunshot_detected", payload)
        self.async_update_listeners()

    async def async_run_video_detection_cycle(
        self, camera_id: str, *, motion_active: bool | None = None
    ) -> None:
        state = self.video.get_state(camera_id)
        if not state or ("cameras" in self.data and not self.media_camera(camera_id)):
            return
        if not state.get("enabled") or not state.get("classifier_enabled"):
            self.video.update_runtime_state(camera_id, status="idle")
            state["skipped_frames"] = int(state.get("skipped_frames", 0)) + 1
            self.async_update_listeners()
            return

        config = self.video.get_config(camera_id)
        motion_now = self._camera_motion_active(camera_id) if motion_active is None else bool(motion_active)
        last_run_ts = float(state.get("last_run_ts") or 0.0)
        frame_interval = float(config.get("frame_interval_seconds") or 2.5)
        interval = frame_interval
        if not motion_now and bool(config.get("motion_gated", True)):
            interval = float(config.get("idle_interval_seconds") or interval)
        now = dt_util.utcnow().timestamp()
        if interval > 0 and (now - last_run_ts) < interval:
            state["skipped_frames"] = int(state.get("skipped_frames", 0)) + 1
            # Attribute a skip to motion gating only when the normal frame
            # interval has elapsed and the idle interval is still blocking it.
            if (now - last_run_ts) >= frame_interval:
                state["motion_gated_skips"] = int(state.get("motion_gated_skips", 0)) + 1
            self.async_update_listeners()
            return

        self.video.update_runtime_state(
            camera_id,
            status="running",
            backend=str(config.get("runtime_backend") or "ultralytics"),
            error=None,
        )
        profiles = self.get_stream_profiles(str(camera_id))
        preferred_stream = profiles.get("sub") or profiles.get("main") or {}
        preferred_stream_id = preferred_stream.get("stream_id") or preferred_stream.get("id")
        generation = self.video.begin_snapshot(camera_id)
        try:
            image_bytes = await self.snapshot_image(str(camera_id), preferred_stream_id)
        except (OSError, TimeoutError, ClientError, UpdateFailed):
            if self.video.get_state(camera_id) is not state or state["generation"] != generation:
                return
            raise
        if self.video.get_state(camera_id) is not state or state["generation"] != generation:
            return
        if "cameras" in self.data and not self.media_camera(camera_id):
            self.video.update_runtime_state(camera_id, status="idle")
            return
        await self.async_analyze_video_snapshot(
            str(camera_id),
            image_bytes,
            motion_active=motion_now,
            source="snapshot",
        )

    async def async_analyze_video_snapshot(
        self,
        camera_id: str,
        image_bytes: bytes | None,
        *,
        motion_active: bool | None = None,
        source: str = "snapshot",
    ) -> None:
        state = self.video.get_state(camera_id)
        if not state or ("cameras" in self.data and not self.media_camera(camera_id)):
            return
        if not state.get("enabled") or not state.get("classifier_enabled"):
            self.video.update_runtime_state(camera_id, status="idle")
            state["skipped_frames"] = int(state.get("skipped_frames", 0)) + 1
            self.async_update_listeners()
            return
        config = self.video.get_config(camera_id)
        motion_now = self._camera_motion_active(camera_id) if motion_active is None else bool(motion_active)
        # Direct callers can supply a frame without going through the fetch
        # path. Reserve publication even for an empty or failed frame.
        generation = self.video.begin_snapshot(camera_id)
        if not image_bytes:
            self.video.update_detection_result(
                camera_id,
                label=None,
                confidence=0.0,
                detections=[],
                source=source,
                backend=str(config.get("runtime_backend") or "ultralytics"),
                error="snapshot_unavailable",
                motion_active=motion_now,
            )
            self.async_update_listeners()
            return

        result = await self.video_classifier.classify_image(
            self.hass,
            camera_id,
            image_bytes,
            model_source=str(config.get("model_source") or "yolov8n.pt"),
            confidence=float(config.get("object_threshold", 0.45)),
            image_size=int(config.get("image_size") or 640),
            max_detections=int(config.get("max_detections") or 10),
            device=str(config.get("runtime_preference") or "auto"),
            target_labels=list(config.get("target_labels") or []),
        )
        if self.video.get_state(camera_id) is not state or generation != state["generation"]:
            return
        if "cameras" in self.data and not self.media_camera(camera_id):
            self.video.update_runtime_state(camera_id, status="idle")
            return
        # Disabling a classifier cannot cancel work already executing in a thread.
        # Discard its result if the camera was disabled while inference ran.
        if not state.get("enabled") or not state.get("classifier_enabled"):
            state["skipped_frames"] = int(state.get("skipped_frames", 0)) + 1
            self.video.update_runtime_state(camera_id, status="idle")
            self.async_update_listeners()
            return
        if not result:
            self.video.update_detection_result(
                camera_id,
                label=None,
                confidence=0.0,
                error="classifier_no_result",
                motion_active=motion_now,
                source=source,
            )
            self.async_update_listeners()
            return

        label = result.get("label")
        confidence = float(result.get("confidence") or 0.0)
        detections = list(result.get("detections") or [])
        accepted = bool(label) and confidence >= float(config.get("object_threshold", 0.45))
        backend = str(result.get("backend") or "ultralytics")
        device = str(result.get("device") or config.get("runtime_preference") or "auto")
        error = result.get("error")
        now = dt_util.utcnow().timestamp()
        last_detection = float(state.get("last_detection_ts") or 0.0)
        cooldown = float(config.get("cooldown_seconds", 10.0))
        accepted = accepted and not error and (last_detection <= 0 or now - last_detection >= cooldown)

        self.video.update_detection_result(
            camera_id,
            label=label,
            confidence=confidence,
            detections=detections,
            source=source,
            backend=backend,
            device=device,
            accepted=accepted,
            error=error,
            motion_active=motion_now,
        )

        self._push_debug_event(
            level="info" if accepted else "debug",
            category="video_ai",
            event="video_classifier_result",
            message=f"Video classifier produced {label or 'none'} for camera {camera_id}",
            camera_id=str(camera_id),
            context={
                "label": label,
                "confidence": confidence,
                "accepted": accepted,
                "backend": backend,
                "device": device,
                "motion_active": motion_now,
                "detection_count": len(detections),
                "detections": detections[:5],
                "error": error,
            },
        )

        if accepted:
            payload = {
                **self._event_identity(camera_id),
                "label": label,
                "confidence": confidence,
                "backend": backend,
                "device": device,
                "motion_active": motion_now,
                "detections": detections[:5],
            }
            self.hass.bus.async_fire(f"{DOMAIN}_video_detected", payload)
        self.async_update_listeners()

    async def async_start_video_monitor(self, cam_id: str, **options) -> None:
        if not self.media_camera(cam_id):
            raise UpdateFailed("Camera identity unavailable")
        self.video.ensure_camera(str(cam_id))
        await self.video.async_start_monitor(str(cam_id), **options)

    async def async_stop_video_monitor(self, cam_id: str) -> None:
        await self.video.async_stop_monitor(str(cam_id))

    def url(self, path: str) -> str:
        scheme = "https" if self.use_https else "http"
        return f"{scheme}://{url_host(self.host)}:{self.port}{path}"

    def get_camera(self, cam_id: str) -> dict:
        """Return the current camera payload for a channel."""
        if self.entry_state not in ("ready", "setting_up"):
            return {}
        return self.observed_camera(cam_id)

    def observed_camera(self, cam_id: str) -> dict:
        """Read inventory for incoming events without granting control or media."""
        cam_id = str(cam_id)
        if self.recorder_mismatch or cam_id in getattr(self, "_retired_channels", ()):
            return {}
        return next(
            (cam for cam in self.data.get("cameras", []) if str(cam.get("id")) == cam_id),
            {},
        )

    def media_camera(self, cam_id: str) -> dict:
        camera = self.get_camera(cam_id)
        return {} if camera.get("identity_uncertain") else camera

    def get_stream_profiles(self, cam_id: str) -> dict:
        """Return the stream profile map for a camera."""
        camera = self.get_camera(cam_id)
        profile_map = camera.get("stream_profile_map") or {}
        return dict(profile_map)

    def get_active_stream(self, cam_id: str) -> dict:
        """Return the resolved active stream metadata for a camera."""
        camera = self.get_camera(cam_id)
        if not camera:
            return {}
        stream_id = camera.get("stream_id")
        return {
            "profile": camera.get("stream_profile"),
            "requested_profile": camera.get("stream_profile_requested"),
            "resolved_profile": camera.get("stream_profile_resolved"),
            "options": list(camera.get("stream_profile_options") or []),
            "selection_source": camera.get("stream_profile_selection_source"),
            "id": stream_id,
            "stream_id": stream_id,
            "stream_name": camera.get("name"),
            "track_id": camera.get("track_id"),
            "rtsp_url": camera.get("rtsp_url"),
            "rtsp_direct_url": camera.get("rtsp_direct_url"),
            "rtsp_profile": camera.get("rtsp_profile"),
            "transport": camera.get("transport"),
            "video_codec": camera.get("video_codec"),
            "width": camera.get("width"),
            "height": camera.get("height"),
            "bitrate_mode": camera.get("bitrate_mode"),
            "constant_bitrate": camera.get("constant_bitrate"),
            "max_frame_rate": camera.get("max_frame_rate"),
            "audio_codec": camera.get("audio_codec"),
            "video_input_channel_id": camera.get("video_input_channel_id"),
            "bitrate": camera.get("bitrate"),
        }

    def get_selected_stream_profile(self, cam_id: str) -> str:
        """Return the selected stream profile for a camera."""
        camera = self.get_camera(cam_id)
        return normalize_stream_profile(camera.get("stream_profile_resolved") or camera.get("stream_profile"))

    def set_stream_profile(self, cam_id: str, profile: str) -> None:
        """Compatibility wrapper for entity/service callers expecting a sync API."""
        self.hass.async_create_task(self.async_set_stream_profile(cam_id, profile))

    def _find_camera_entity(self, cam_id: str):
        cam_key = str(cam_id)
        for entity in getattr(self, "entities", {}).values():
            if str(getattr(entity, "_cam_id", "")) == cam_key:
                return entity
        return None

    def _refresh_digest_from_header(self, header: str | None = None) -> None:
        self.digest.reset()
        if header and "digest" in header.lower():
            try:
                self.digest.parse(header)
            except Exception:
                self.digest.reset()

    def _normalize_stream_mode(self, mode: str | None) -> str:
        value = str(mode or DEFAULT_STREAM_MODE).strip().lower()
        allowed = {
            STREAM_MODE_WEBRTC,
            STREAM_MODE_WEBRTC_DIRECT,
            STREAM_MODE_RTSP,
            STREAM_MODE_RTSP_DIRECT,
            STREAM_MODE_SNAPSHOT,
        }
        return value if value in allowed else DEFAULT_STREAM_MODE

    async def snapshot_image(self, cam_id: str, stream_id: str | None = None) -> bytes | None:
        """Fetch a JPEG snapshot for a camera channel."""
        camera = self.media_camera(cam_id)
        if not camera or not camera.get("stream_id"):
            return None
        revision = camera["identity_revision"]
        selected_stream_id = stream_id or camera["stream_id"]
        path = f"/ISAPI/Streaming/channels/{selected_stream_id}/picture"
        url = self.url(path)

        for attempt in range(2):
            auth_header = await self.digest.async_get_authorization(
                self.session,
                "GET",
                url,
                verify_ssl=self.verify_ssl,
            )
            if self.media_camera(cam_id).get("identity_revision") != revision:
                return None
            async with self.session.get(
                url,
                headers={"Authorization": auth_header},
                ssl=self.verify_ssl,
                allow_redirects=False,
            ) as resp:
                if resp.status == 401 and attempt == 0:
                    self._refresh_digest_from_header(resp.headers.get("WWW-Authenticate"))
                    continue
                if resp.status != 200:
                    raise HikvisionEndpointError(
                        method="GET",
                        path=path,
                        status=resp.status,
                        body=(await resp.text())[:1000],
                        classification="http_error",
                    )
                image = await resp.read()
            if self.media_camera(cam_id).get("identity_revision") != revision:
                return None
            return image

        raise HikvisionEndpointError(
            method="GET",
            path=path,
            status=401,
            classification="http_error",
            detail="authorization failed after refresh",
        )

    async def _send_put_xml(
        self,
        path: str,
        xml_body: str | None,
        *,
        expected: tuple[int, ...] = (200, 201, 204),
        control_target: tuple[str, str] | None = None,
        cleanup_target: tuple[str, str] | None = None,
    ) -> str:
        return await self._request_text(
            "PUT",
            path,
            body=xml_body,
            control_target=control_target,
            cleanup_target=cleanup_target,
            expected=expected,
            headers={"Content-Type": "application/xml; charset=UTF-8"} if xml_body is not None else None,
            allow_empty=True,
        )

    async def _send_put_xml_with_response(
        self,
        path: str,
        xml_body: str,
        *,
        expected: tuple[int, ...] = (200, 201, 204),
        control_target: tuple[str, str] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        return await self._request_text(
            "PUT",
            path,
            body=xml_body,
            control_target=control_target,
            expected=expected,
            headers={"Content-Type": "application/xml; charset=UTF-8"},
            allow_empty=True,
            return_response=True,
        )

    def _build_ptz_endpoint(self, cam_id: str, operation: str) -> str:
        cam_key = str(cam_id)
        return f"/ISAPI/ContentMgmt/PTZCtrlProxy/channels/{cam_key}/{operation}"

    async def _probe_ptz_capabilities(self, cam_id: str, camera: dict | None = None) -> dict:
        cam_key = str(cam_id)
        camera = camera if camera is not None else self.get_camera(cam_key)
        identity = (camera.get("serial_number"), camera.get("ip_address"), camera.get("stream_id"))
        cached = self._ptz_capability_cache.get(cam_key)
        if camera.get("online") is False:
            self._ptz_capability_cache.pop(cam_key, None)
        elif cached and cached[0] == identity and time.monotonic() < cached[1]:
            return dict(cached[2])

        result = {
            "ptz_supported": False,
            "ptz_proxy_supported": False,
            "ptz_control_method": "none",
            "ptz_capability_mode": "unknown",
            "ptz_implementation": "none",
            "ptz_proxy_ctrl_mode": None,
            "ptz_momentary_supported": False,
            "ptz_continuous_supported": False,
            "ptz_proxy_momentary_supported": False,
            "ptz_proxy_continuous_supported": False,
            "ptz_unsupported_reason": None,
            "focus_supported": False,
            "iris_supported": False,
            "zoom_supported": False,
        }

        if not camera or camera.get("online") is False:
            result["ptz_unsupported_reason"] = "camera_offline"
            return result

        async def probe_xml(path: str) -> ET.Element | None:
            try:
                return await self._request_xml("GET", path)
            except Exception:
                return None

        proxy_info = await probe_xml(f"/ISAPI/ContentMgmt/PTZCtrlProxy/channels/{cam_key}")
        proxy_caps = await probe_xml(f"/ISAPI/ContentMgmt/PTZCtrlProxy/channels/{cam_key}/capabilities")
        if proxy_info is not None or proxy_caps is not None:
            result["ptz_supported"] = True
            result["ptz_proxy_supported"] = True
            result["ptz_control_method"] = "proxy"
            result["ptz_capability_mode"] = "momentary"
            result["ptz_implementation"] = "ptzctrlproxy"
            result["ptz_proxy_ctrl_mode"] = "isapi"
            result["ptz_momentary_supported"] = True
            result["ptz_proxy_momentary_supported"] = True
            result["zoom_supported"] = True
            result["ptz_unsupported_reason"] = None
        else:
            result["ptz_unsupported_reason"] = "ptz_proxy_endpoint_unavailable"

        focus_caps = await probe_xml(f"/ISAPI/System/Video/inputs/channels/{cam_key}/focus")
        iris_caps = await probe_xml(f"/ISAPI/System/Video/inputs/channels/{cam_key}/iris")
        result["focus_supported"] = focus_caps is not None
        result["iris_supported"] = iris_caps is not None

        result["ptz_control_path_configured"] = "proxy"
        result["ptz_control_path_active"] = "proxy" if result["ptz_supported"] else "none"

        ttl = 600 if result["ptz_supported"] else 60
        self._ptz_capability_cache[cam_key] = (identity, time.monotonic() + ttl, dict(result))
        return dict(result)

    async def _ensure_ptz_supported(self, cam_id: str) -> str:
        revision = self._check_control_target(cam_id)
        capabilities = await self._probe_ptz_capabilities(cam_id)
        if not capabilities.get("ptz_supported"):
            raise UpdateFailed(
                capabilities.get("ptz_unsupported_reason") or f"PTZ is not supported for camera {cam_id}"
            )
        self._check_control_target(cam_id, revision)
        return revision

    async def ptz(
        self,
        cam_id: str,
        pan: int = 0,
        tilt: int = 0,
        duration: int = 500,
        continuous: bool = False,
        stop: bool = False,
        speed: int = 50,
    ) -> None:
        cam_key = str(cam_id)
        if continuous or stop:
            raise ValueError("Only timed momentary movement is supported")
        revision = await self._ensure_ptz_supported(cam_key)

        pan = int(pan or 0)
        tilt = int(tilt or 0)
        speed = max(1, min(100, int(speed or 50)))
        if pan != 0 and abs(pan) <= 1:
            pan = speed if pan > 0 else -speed
        if tilt != 0 and abs(tilt) <= 1:
            tilt = speed if tilt > 0 else -speed
        pan = max(-100, min(100, pan))
        tilt = max(-100, min(100, tilt))
        if not 1 <= duration <= 5000:
            raise ValueError("Movement duration must be 1 to 5000 milliseconds")

        endpoint = self._build_ptz_endpoint(cam_key, "momentary")
        body = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<PTZData version="2.0" xmlns="http://www.isapi.org/ver20/XMLSchema">'
            f"<pan>{pan}</pan>"
            f"<tilt>{tilt}</tilt>"
            f"<Momentary><duration>{duration}</duration></Momentary>"
            "</PTZData>"
        )
        request_headers = {"Content-Type": "application/xml; charset=UTF-8"}
        request_data = {
            "method": "PUT",
            "path": endpoint,
            "headers": self._mask_headers(request_headers),
            "body": body,
        }

        try:
            async with self._control_locks.setdefault(cam_key, asyncio.Lock()):
                self._check_control_target(cam_key, revision)
                response_text, response_data = await self._send_put_xml_with_response(
                    endpoint, body, control_target=(cam_key, revision)
                )
                await asyncio.sleep(duration / 1000)
        except HikvisionEndpointError as err:
            self._push_debug_event(
                level="error",
                category="ptz",
                event="ptz_move_failed",
                message=f"PTZ move failed for camera {cam_key}",
                camera_id=cam_key,
                context={
                    "pan": pan,
                    "tilt": tilt,
                    "speed": speed,
                    "duration": duration,
                    "continuous_requested": bool(continuous),
                    "stop_requested": bool(stop),
                    "mode": "momentary",
                    "endpoint": endpoint,
                },
                request=request_data,
                response={
                    "status": err.status,
                    "body": (err.body or "")[:4000],
                    "classification": err.classification,
                },
                error=str(err),
            )
            raise

        self._push_debug_event(
            category="ptz",
            event="ptz_move_sent",
            message=f"PTZ move sent for camera {cam_key}",
            camera_id=cam_key,
            context={
                "pan": pan,
                "tilt": tilt,
                "speed": speed,
                "duration": duration,
                "continuous_requested": bool(continuous),
                "stop_requested": bool(stop),
                "mode": "momentary",
                "endpoint": endpoint,
                "response_length": len(response_text or ""),
            },
            request=request_data,
            response=response_data,
        )

    def _check_control_target(self, cam_id: str, expected: str | None = None) -> str:
        camera = self.media_camera(cam_id)
        if (
            not self.last_update_success
            or not camera
            or camera.get("online") is False
            or camera.get("control_offline")
        ):
            raise UpdateFailed("Camera is offline or recorder status is stale")
        revision = camera["identity_revision"]
        if expected is not None and expected != revision:
            raise UpdateFailed("Camera changed while the control was pending")
        return revision

    async def goto_preset(self, cam_id: str, preset: int) -> None:
        cam_key = str(cam_id)
        revision = await self._ensure_ptz_supported(cam_key)
        preset_id = max(1, int(preset))
        async with self._control_locks.setdefault(cam_key, asyncio.Lock()):
            self._check_control_target(cam_key, revision)
            await self._request_text(
                "PUT",
                self._build_ptz_endpoint(cam_key, f"presets/{preset_id}/goto"),
                control_target=(cam_key, revision),
                expected=(200, 201, 204),
                allow_empty=True,
            )
        self._push_debug_event(
            category="ptz",
            event="ptz_goto_preset_sent",
            message=f"PTZ preset sent for camera {cam_key}",
            camera_id=cam_key,
            context={"preset": preset_id},
        )

    def _same_lens_target(self, cam_id: str, revision: str) -> bool:
        # Allow a stop during cancellation or stale connectivity only for the original camera.
        camera = self.observed_camera(cam_id)
        return not camera.get("identity_uncertain") and camera.get("identity_revision") == revision

    async def _drive_lens(self, cam_id, operation, direction, speed, duration):
        if not 1 <= duration <= 5000:
            raise ValueError("Lens duration must be 1 to 5000 milliseconds")
        value = (1 if direction > 0 else -1 if direction < 0 else 0) * max(0, min(100, speed))
        path = f"/ISAPI/System/Video/inputs/channels/{cam_id}/{operation}"
        tag = operation.title() + "Data"

        def body(amount):
            return f"<{tag}><{operation}>{amount}</{operation}></{tag}>"

        revision = self._check_control_target(cam_id)
        lock = self._control_locks.setdefault(str(cam_id), asyncio.Lock())
        async with lock:
            self._check_control_target(cam_id, revision)
            try:
                await self._send_put_xml(path, body(value), control_target=(str(cam_id), revision))
                await asyncio.sleep(duration / 1000)
            finally:
                target = (str(cam_id), revision)
                if self._same_lens_target(*target):
                    await asyncio.shield(self._send_put_xml(path, body(0), cleanup_target=target))

    async def focus(self, cam_id: str, direction: int = 1, speed: int = 60, duration: int = 500) -> None:
        await self._drive_lens(cam_id, "focus", direction, speed, duration)

    async def iris(self, cam_id: str, direction: int = 1, speed: int = 60, duration: int = 500) -> None:
        await self._drive_lens(cam_id, "iris", direction, speed, duration)

    async def zoom(self, cam_id: str, direction: int = 1, speed: int = 50, duration: int = 500) -> None:
        cam_key = str(cam_id)
        revision = await self._ensure_ptz_supported(cam_key)
        speed = max(0, min(100, int(speed or 0)))
        direction_raw = int(direction or 0)
        direction = 0 if direction_raw == 0 else (1 if direction_raw > 0 else -1)
        if not 1 <= duration <= 5000:
            raise ValueError("Movement duration must be 1 to 5000 milliseconds")
        body = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<PTZData>"
            "<pan>0</pan>"
            "<tilt>0</tilt>"
            f"<zoom>{direction * speed}</zoom>"
            f"<Momentary><duration>{duration}</duration></Momentary>"
            "</PTZData>"
        )
        endpoint = self._build_ptz_endpoint(cam_key, "momentary")
        async with self._control_locks.setdefault(cam_key, asyncio.Lock()):
            self._check_control_target(cam_key, revision)
            await self._send_put_xml(endpoint, body, control_target=(cam_key, revision))
            await asyncio.sleep(duration / 1000)
        self._push_debug_event(
            category="ptz",
            event="ptz_zoom_sent",
            message=f"Zoom command sent for camera {cam_key}",
            camera_id=cam_key,
            context={
                "direction": direction,
                "speed": speed,
                "duration": duration,
                "endpoint": endpoint,
            },
        )

    async def return_to_center(
        self,
        cam_id: str,
        state: dict | None = None,
        speed: int = 50,
        duration: int = 350,
        step_delay: int = 150,
    ) -> None:
        cam_key = str(cam_id)
        revision = await self._ensure_ptz_supported(cam_key)
        current = dict(state or {})
        pan_steps = int(current.get("pan") or 0)
        tilt_steps = int(current.get("tilt") or 0)
        zoom_steps = int(current.get("zoom") or 0)
        delay = max(0.05, int(step_delay or 150) / 1000.0)

        async def move_once(pan_value: int = 0, tilt_value: int = 0, zoom_value: int = 0) -> None:
            self._check_control_target(cam_key, revision)
            if pan_value or tilt_value:
                await self.ptz(cam_key, pan=pan_value, tilt=tilt_value, speed=speed, duration=duration)
            elif zoom_value:
                await self.zoom(
                    cam_key, direction=1 if zoom_value > 0 else -1, speed=speed, duration=duration
                )

        while pan_steps or tilt_steps or zoom_steps:
            if pan_steps:
                await move_once(pan_value=-speed if pan_steps > 0 else speed)
                pan_steps += -1 if pan_steps > 0 else 1
                await asyncio.sleep(delay)
            if tilt_steps:
                await move_once(tilt_value=-speed if tilt_steps > 0 else speed)
                tilt_steps += -1 if tilt_steps > 0 else 1
                await asyncio.sleep(delay)
            if zoom_steps:
                await move_once(zoom_value=-1 if zoom_steps > 0 else 1)
                zoom_steps += -1 if zoom_steps > 0 else 1
                await asyncio.sleep(delay)

        self._push_debug_event(
            category="ptz",
            event="ptz_return_home_sent",
            message=f"Return-to-home correction sent for camera {cam_key}",
            camera_id=cam_key,
            context={"state": state or {}, "speed": speed, "duration": duration, "step_delay": step_delay},
        )

    async def search_playback_uri(
        self,
        cam_id: str,
        start: str | None = None,
        end: str | None = None,
    ) -> dict:
        """Compatibility wrapper for playback search callers."""
        return await self.async_playback_seek(cam_id, start=start, end=end)

    async def async_start_native_audio_stream(
        self,
        cam_id: str,
        *,
        profile: str = "active",
        ffmpeg_path: str = "ffmpeg",
        sample_rate: int = 16000,
        chunk_size: int = 3200,
        enable_classifier: bool = True,
    ) -> None:
        camera = self.media_camera(cam_id)
        if not camera:
            raise UpdateFailed(f"Unknown camera {cam_id}")

        selected_profile = str(profile or "active").lower()
        profiles = self.get_stream_profiles(cam_id)
        if selected_profile == "active":
            active = camera.get("stream_profile_resolved")
            stream = profiles.get(active, {})
            if stream.get("audio_enabled") is False:
                # Leave live video alone. Only automatic audio can fall back.
                selected_profile = next(
                    (key for key, item in profiles.items() if item.get("audio_enabled") is not False),
                    "",
                )
                stream = profiles.get(selected_profile, {})
        else:
            stream = profiles.get(selected_profile, {})
        stream_id = stream.get("stream_id") or stream.get("id")
        if not stream_id or stream.get("audio_enabled") is False:
            raise UpdateFailed("Requested stream profile has no available audio")
        stream_url = build_rtsp_url(self.username, self.password, self.host, stream_id, self.rtsp_port)

        await self.audio.async_start_native_stream(
            str(cam_id),
            stream_url=stream_url,
            identity_revision=camera["identity_revision"],
            selected_stream_id=stream_id,
            ffmpeg_path=ffmpeg_path,
            sample_rate=sample_rate,
            chunk_size=chunk_size,
            source="rtsp",
            profile=selected_profile,
            audio_codec=stream.get("audio_codec"),
        )
        # Keep the classifier setting unchanged if the queued start failed.
        self.audio.set_classifier_enabled(str(cam_id), enable_classifier)
        self.async_update_listeners()

    async def async_stop_native_audio_stream(self, cam_id: str) -> None:
        await self.audio.async_stop_native_stream(str(cam_id), only_current=True)
        self.async_update_listeners()

    def _mask_headers(self, headers: dict | None) -> dict:
        masked = dict(headers or {})
        if "Authorization" in masked:
            masked["Authorization"] = "<redacted>"
        return masked

    def _store_playback_debug(self, cam_id: str, entry: dict) -> None:
        key = str(cam_id)
        history = list(self._playback_debug_by_camera.get(key, []))
        # Never retain request/response bodies or authenticated media URLs.
        history.append(
            {
                k: entry[k]
                for k in (
                    "ok",
                    "track_id",
                    "requested_time",
                    "search_start",
                    "search_end",
                    "reason",
                    "match_count",
                )
                if k in entry
            }
        )
        self._playback_debug_by_camera[key] = history[-8:]
        self.async_update_listeners()

    def _parse_playback_matches(self, search_xml: ET.Element) -> list[dict]:
        matches: list[dict] = []
        for item in search_xml.iter():
            tag = str(getattr(item, "tag", ""))
            if tag.split("}", 1)[-1] != "searchMatchItem":
                continue
            playback_uri = safe_find_text(item, "playbackURI")
            if not playback_uri:
                continue
            matches.append(
                {
                    "media_segment_descriptor": safe_find_text(item, "mediaSegmentDescriptor"),
                    "track_id": safe_find_text(item, "trackID"),
                    "playback_uri": playback_uri,
                    "start_time": safe_find_text(item, "startTime"),
                    "end_time": safe_find_text(item, "endTime"),
                }
            )
        return matches

    def get_playback_debug(self, cam_id: str) -> list[dict]:
        return list(self._playback_debug_by_camera.get(str(cam_id), []))

    def get_debug_events(self, camera_id: str | None = None, limit: int = 150) -> list[dict]:
        return self._debug_manager.get_events(camera_id=camera_id, limit=limit)

    def clear_debug_events(self, camera_id: str | None = None) -> None:
        self._debug_manager.clear(camera_id=camera_id)
        self.async_update_listeners()

    def _debug_category_enabled(self, category: str) -> bool:
        if not self._debug_enabled:
            return False
        if not self._debug_categories:
            return True
        return category in self._debug_categories

    def _push_debug_event(
        self,
        *,
        level: str = "info",
        category: str = "general",
        event: str,
        message: str,
        camera_id: str | None = None,
        context: dict | None = None,
        request: dict | None = None,
        response: dict | None = None,
        error: Any | None = None,
    ) -> None:
        if not self._debug_category_enabled(category):
            return
        self._debug_manager.push(
            level=level,
            category=category,
            event=event,
            message=message,
            source="backend",
            camera_id=str(camera_id) if camera_id is not None else None,
            entry_id=self.entry.entry_id,
            context=sanitize_debug(context or {}),
            request={"method": request.get("method")} if request else {},
            response={"status": response.get("status")} if response else {},
            error=sanitize_debug(error) if error is not None else None,
        )

    async def _request_text(
        self,
        method: str,
        path: str,
        *,
        body: str | None = None,
        expected: tuple[int, ...] = (200,),
        headers: dict[str, str] | None = None,
        allow_empty: bool = False,
        return_response: bool = False,
        counter: RequestCounter | None = None,
        control_target: tuple[str, str] | None = None,
        cleanup_target: tuple[str, str] | None = None,
    ) -> str | tuple[str, dict[str, Any]]:
        url = self.url(path)
        req_headers = dict(headers or {})
        last_error: HikvisionEndpointError | None = None

        for attempt in range(2):
            # Digest negotiation can itself send a request. Check before it
            # and again after the await, including on a challenge retry.
            if cleanup_target and not self._same_lens_target(*cleanup_target):
                return ""
            if control_target:
                self._check_control_target(*control_target)
            try:
                auth_header = await self.digest.async_get_authorization(
                    self.session, method, url, body=body, verify_ssl=self.verify_ssl, counter=counter
                )
            except (ClientError, TimeoutError, ValueError, OSError) as err:
                raise HikvisionEndpointError(
                    method=method,
                    path=path,
                    classification="auth_error",
                    detail=str(err),
                ) from err

            if cleanup_target and not self._same_lens_target(*cleanup_target):
                return ""
            if control_target:
                self._check_control_target(*control_target)
            request_headers = dict(req_headers)
            request_headers["Authorization"] = auth_header

            try:
                if counter is not None:
                    counter.attempts += 1
                async with self.session.request(
                    method,
                    url,
                    data=body,
                    headers=request_headers,
                    ssl=self.verify_ssl,
                    allow_redirects=False,
                ) as resp:
                    text = await resp.text()
                    if resp.status == 401 and attempt == 0:
                        self._refresh_digest_from_header(resp.headers.get("WWW-Authenticate"))
                        debug_path = path.partition("?")[0]
                        self._push_debug_event(
                            category="backend",
                            event="auth_challenge_refreshed",
                            message=f"Refreshing digest challenge for {method} {debug_path}",
                            camera_id=None,
                            context={"method": method, "path": debug_path},
                        )
                        continue
                    if resp.status not in expected:
                        raise HikvisionEndpointError(
                            method=method,
                            path=path,
                            status=resp.status,
                            body=text[:1000],
                            classification="http_error",
                        )
                    if not allow_empty and not text.strip():
                        raise HikvisionEndpointError(
                            method=method,
                            path=path,
                            status=resp.status,
                            body=text[:1000],
                            classification="empty_response",
                        )
                    if return_response:
                        return text, {
                            "status": resp.status,
                            "content_type": resp.headers.get("Content-Type"),
                        }
                    return text
            except ClientResponseError as err:
                last_error = HikvisionEndpointError(
                    method=method,
                    path=path,
                    status=err.status,
                    classification="client_response_error",
                    detail=str(err),
                )
            except ClientError as err:
                last_error = HikvisionEndpointError(
                    method=method,
                    path=path,
                    classification="client_error",
                    detail=str(err),
                )
            if last_error is not None:
                raise last_error

        raise HikvisionEndpointError(
            method=method,
            path=path,
            status=401,
            classification="http_error",
            detail="authorization failed after refresh",
        )

    async def _request_xml(
        self,
        method: str,
        path: str,
        *,
        body: str | None = None,
        expected: tuple[int, ...] = (200,),
        headers: dict[str, str] | None = None,
        allow_empty: bool = False,
    ) -> ET.Element:
        text = await self._request_text(
            method,
            path,
            body=body,
            expected=expected,
            headers=headers,
            allow_empty=allow_empty,
        )
        try:
            return ET.fromstring(text)
        except ET.ParseError as err:
            raise HikvisionEndpointError(
                method=method,
                path=path,
                classification="xml_parse_error",
                detail=str(err),
                body=text[:1000],
            ) from err

    async def _optional_xml(self, path):
        try:
            return await self._request_xml("GET", path)
        except HikvisionEndpointError as err:
            if err.status in (404, 405, 501) or (
                err.status in (400, 403) and "notsupport" in (err.body or "").lower()
            ):
                return None
            if err.status in (401, 403) or err.classification == "auth_error":
                raise
            _LOGGER.debug("Unavailable optional endpoint %s (%s)", path, err.classification)
        except (TimeoutError, ClientError, OSError, ET.ParseError):
            _LOGGER.debug("Optional read failed for %s", path)
        return None

    def prepare_legacy_entry(self, devices) -> None:
        """Require independent identity before contacting an unpinned recorder."""
        try:
            serial = registered_recorder_serial(devices, self.entry)
        except ValueError as err:
            raise UpdateFailed("Cannot identify the original recorder") from err
        if not serial:
            raise UpdateFailed("Reconfigure this entry to confirm the original recorder serial")
        self.expected_serial = serial

    async def _async_update_data(self):
        if self.motion_history:
            await self.motion_history.async_load()
        if self.sentinel_history:
            await self.sentinel_history.async_load()
        return await self._async_fetch_state()

    async def _async_fetch_state(self):
        data: dict = {
            "nvr": {"online": True},
            "cameras": [],
            "storage": {},
            "alarm_states": self._alarm_states,
            "alarm_inputs": self._alarm_inputs,
        }

        started = time.monotonic()
        device_xml = await self._request_xml("GET", "/ISAPI/System/deviceInfo")
        latency = round((time.monotonic() - started) * 1000)
        expected_serial = self.entry.data.get("recorder_serial") or self.expected_serial
        serial = safe_find_text(device_xml, "serialNumber")
        if (
            device_xml.tag.split("}")[-1] != "DeviceInfo"
            or not serial
            or (expected_serial and serial != expected_serial)
        ):
            await self._block_recorder()
            raise UpdateFailed("Unexpected recorder identity")
        # Never start an unbound session. Setup persists this serial after
        # a complete first refresh, including for older config entries.
        self.expected_serial = serial
        data["device_xml"] = device_xml
        data["nvr"] = {
            "online": True,
            "name": safe_find_text(device_xml, "deviceName")
            or safe_find_text(device_xml, "name")
            or self.entry.title
            or f"Hikvision NVR ({self.host})",
            "manufacturer": safe_find_text(device_xml, "manufacturer") or "Hikvision",
            "model": safe_find_text(device_xml, "model"),
            "firmware_version": safe_find_text(device_xml, "firmwareVersion"),
            "serial_number": serial,
            "build_number": safe_find_text(device_xml, "build") or safe_find_text(device_xml, "buildNumber"),
            "device_type": safe_find_text(device_xml, "deviceType"),
            "host": self.host,
        }

        proxy_channels_xml = await self._optional_xml("/ISAPI/ContentMgmt/InputProxy/channels")
        # A later endpoint may fail. Apply negative evidence to the retained
        # inventory before yielding, independent of publishing this poll.
        previous = {str(cam["id"]): cam for cam in (self.data or {}).get("cameras", [])}
        proxy_channels = parse_input_proxy_channels(proxy_channels_xml)
        conflicts = set()
        for channel in proxy_channels:
            ident = channel["id"]
            prior = previous.get(ident)
            if not prior:
                continue
            if channel.get("online") is False:
                self._mark_offline(ident, prior)
            if self._identity_changed(prior, channel) and not prior.get("identity_uncertain"):
                conflicts.add(ident)
        if conflicts:
            await self._suspend_channels(previous, conflicts)

        status_xml = (
            await self._optional_xml("/ISAPI/ContentMgmt/InputProxy/channels/status")
            if proxy_channels_xml is not None
            else None
        )
        status_by_id = {}
        if status_xml is not None:
            for item in status_xml.iter():
                if item.tag.split("}")[-1] != "InputProxyChannelStatus":
                    continue
                ident = safe_find_text(item, "id")
                online = coerce_bool(safe_find_text(item, "online"), default=None)
                if ident and online is not None:
                    status_by_id[ident] = online
                    if not online and ident in previous:
                        previous[ident]["_status_offline"] = True
                        self._mark_offline(ident, previous[ident])

        # Events received during this poll are newer than the inventory request.
        input_events = dict(getattr(self, "_alarm_input_events", {}))
        input_xml = await self._optional_xml("/ISAPI/System/IO/inputs")
        data["alarm_inventory_available"] = input_xml is not None
        alarm_inputs = None
        if input_xml is not None:
            alarm_inputs = [
                {"id": ident, "name": safe_find_text(item, "name")}
                for item in input_xml.iter()
                if item.tag.split("}")[-1] in ("IOInputPort", "IOInput", "InputPort")
                and (ident := safe_find_text(item, "id"))
            ]
        streaming_channels_xml = await self._request_xml(
            "GET",
            "/ISAPI/Streaming/channels",
        )

        streams_by_camera = parse_streaming_channels(streaming_channels_xml)
        # A composite is not an input, PTZ target or Sentinel microphone.
        streams_by_camera.pop("0", None)

        # The rest of discovery may take seconds or fail. Revoke the old
        # profile immediately, but only a completed poll can restore it.
        for channel, camera in previous.items():
            allowed = {
                stream["id"] for stream in streams_by_camera.get(channel, ())
                if stream["audio_enabled"] and stream["video_enabled"]
            }
            self.audio.reconcile_streams(channel, allowed)
            for profile in camera.get("stream_profile_map", {}).values():
                stream_id = profile.get("stream_id") or profile.get("id")
                if stream_id and stream_id not in allowed:
                    profile["audio_enabled"] = False

        cameras_by_id: dict[str, dict] = {
            str(channel.get("id")): dict(channel)
            for channel in proxy_channels
            if channel.get("id") is not None and str(channel["id"]) != "0"
        }

        await talk.discover(self, cameras_by_id)
        for cam_id, streams_for_camera in streams_by_camera.items():
            cameras_by_id.setdefault(
                str(cam_id),
                {
                    "id": str(cam_id),
                    "name": f"Camera {cam_id}",
                    "online": None,
                    "enabled": True,
                    "model": None,
                    "serial_number": None,
                    "firmware_version": None,
                },
            )

            camera_meta = cameras_by_id[str(cam_id)]
            profile_name = self._stream_profile_by_camera.get(str(cam_id), DEFAULT_STREAM_PROFILE)
            active_stream = choose_stream_by_profile(streams_for_camera, profile_name)

            stream_id = active_stream.get("id")
            rtsp_url = None
            rtsp_direct_url = None
            if stream_id:
                rtsp_url = build_rtsp_url(
                    self.username,
                    self.password,
                    self.host,
                    stream_id,
                    self.rtsp_port,
                )
                rtsp_direct_url = build_rtsp_direct_url(
                    self.username,
                    self.password,
                    self.host,
                    stream_id,
                    self.rtsp_port,
                )

            camera_meta.update(
                {
                    "card_visible": True,
                    "stream_profile": profile_name,
                    "stream_profile_requested": profile_name,
                    "stream_profile_resolved": normalize_stream_profile(active_stream.get("profile")),
                    "stream_profile_options": active_stream.get("available_profiles", []),
                    "stream_profile_map": active_stream.get("profile_map", {}),
                    "stream_profile_selection_source": active_stream.get("selection_source"),
                    "stream_id": stream_id,
                    "track_id": active_stream.get("track_id"),
                    "rtsp_url": rtsp_url,
                    "rtsp_direct_url": rtsp_direct_url,
                    "rtsp_profile": normalize_stream_profile(active_stream.get("profile")),
                    "transport": active_stream.get("transport"),
                    "video_codec": active_stream.get("video_codec"),
                    "width": active_stream.get("width"),
                    "height": active_stream.get("height"),
                    "bitrate_mode": active_stream.get("bitrate_mode"),
                    "constant_bitrate": active_stream.get("constant_bitrate"),
                    "bitrate": active_stream.get("constant_bitrate"),
                    "max_frame_rate": active_stream.get("max_frame_rate"),
                    "audio_codec": active_stream.get("audio_codec"),
                    "video_input_channel_id": active_stream.get("video_input_channel_id"),
                    "ptz_supported": False,
                    "ptz_proxy_supported": False,
                    "ptz_control_method": "none",
                    "ptz_capability_mode": "unknown",
                    "ptz_implementation": "none",
                    "ptz_proxy_ctrl_mode": None,
                    "ptz_momentary_supported": False,
                    "ptz_continuous_supported": False,
                    "ptz_proxy_momentary_supported": False,
                    "ptz_proxy_continuous_supported": False,
                    "ptz_unsupported_reason": None,
                }
            )

        for ident, online in status_by_id.items():
            if ident in cameras_by_id:
                cameras_by_id[ident].update(status_online=online, online=online)
        missing = previous.keys() - cameras_by_id.keys()
        if missing:
            await self._suspend_channels(previous, missing)
        for cam_id, camera_meta in list(cameras_by_id.items()):
            if camera_meta.get("stream_id"):
                continue

            profile_name = self._stream_profile_by_camera.get(str(cam_id), DEFAULT_STREAM_PROFILE)
            camera_meta.update(
                {
                    "card_visible": False,
                    "stream_profile": profile_name,
                    "stream_profile_requested": profile_name,
                    "stream_profile_resolved": None,
                    "stream_profile_options": [],
                    "stream_profile_map": {},
                    "stream_profile_selection_source": "unavailable",
                    "stream_id": None,
                    "track_id": None,
                    "rtsp_url": None,
                    "rtsp_direct_url": None,
                    "rtsp_profile": None,
                    "transport": None,
                    "video_codec": None,
                    "width": None,
                    "height": None,
                    "bitrate_mode": None,
                    "constant_bitrate": None,
                    "bitrate": None,
                    "max_frame_rate": None,
                    "audio_codec": None,
                    "video_input_channel_id": None,
                    "ptz_supported": False,
                    "ptz_proxy_supported": False,
                    "ptz_control_method": "none",
                    "ptz_capability_mode": "unknown",
                    "ptz_implementation": "none",
                    "ptz_proxy_ctrl_mode": None,
                    "ptz_momentary_supported": False,
                    "ptz_continuous_supported": False,
                    "ptz_proxy_momentary_supported": False,
                    "ptz_proxy_continuous_supported": False,
                    "ptz_unsupported_reason": "no_stream_metadata",
                }
            )

        ordered_camera_ids = sorted(
            cameras_by_id,
            key=lambda value: ((0, int(value)) if str(value).isdigit() else (1, str(value)),),
        )

        for old_id in list(self._ptz_capability_cache):
            if not cameras_by_id.get(old_id, {}).get("stream_id"):
                self._ptz_capability_cache.pop(old_id)
        for cam_id in ordered_camera_ids:
            camera_meta = cameras_by_id[cam_id]
            if camera_meta.get("stream_id") and camera_meta.get("card_visible", True):
                try:
                    camera_meta.update(await self._probe_ptz_capabilities(str(cam_id), camera_meta))
                except Exception as err:
                    camera_meta.update(
                        {
                            "ptz_supported": False,
                            "ptz_proxy_supported": False,
                            "ptz_control_method": "none",
                            "ptz_capability_mode": "error",
                            "ptz_implementation": "none",
                            "ptz_proxy_ctrl_mode": None,
                            "ptz_momentary_supported": False,
                            "ptz_continuous_supported": False,
                            "ptz_proxy_momentary_supported": False,
                            "ptz_proxy_continuous_supported": False,
                            "ptz_unsupported_reason": str(err),
                            "focus_supported": False,
                            "iris_supported": False,
                            "zoom_supported": False,
                        }
                    )

        data["cameras"] = [cameras_by_id[cam_id] for cam_id in ordered_camera_ids]

        storage_info: dict[str, Any] = {}
        storage_caps: dict[str, Any] = {}
        storage_hdd_caps: dict[str, Any] = {}
        storage_extra_caps: dict[str, Any] = {}

        try:
            storage_xml = await self._request_xml("GET", "/ISAPI/ContentMgmt/Storage")
            storage_info = parse_storage_xml(storage_xml)
            storage_info["storage_info_supported"] = True
        except Exception:
            storage_info = {"storage_info_supported": False}

        try:
            storage_capabilities = await self._request_xml("GET", "/ISAPI/ContentMgmt/Storage/capabilities")
            storage_caps = parse_storage_capabilities_xml(storage_capabilities)
        except Exception:
            storage_caps = {}

        try:
            storage_hdd_caps_xml = await self._request_xml(
                "GET", "/ISAPI/ContentMgmt/Storage/hdd/capabilities"
            )
            storage_hdd_caps = parse_storage_capabilities_xml(storage_hdd_caps_xml)
            storage_hdd_caps["storage_hdd_caps_supported"] = True
        except Exception:
            storage_hdd_caps = {"storage_hdd_caps_supported": False}

        try:
            storage_extra_caps_xml = await self._request_xml(
                "GET", "/ISAPI/ContentMgmt/Storage/ExtraInfo/capabilities"
            )
            storage_extra_caps = parse_storage_capabilities_xml(storage_extra_caps_xml)
            storage_extra_caps["storage_extra_caps_supported"] = True
        except Exception:
            storage_extra_caps = {"storage_extra_caps_supported": False}

        data["storage_capabilities"] = merge_storage_sources(
            storage_caps, storage_hdd_caps, storage_extra_caps
        )
        data["storage"] = merge_storage_sources(
            storage_info, storage_caps, storage_hdd_caps, storage_extra_caps
        )
        storage = data["storage"]
        if storage["failed_disks"]:
            storage["storage_health"] = "warning"
        elif storage["disk_count"] and storage_info.get("healthy_disks") == storage["disk_count"]:
            storage["storage_health"] = "ok"
        else:
            storage["storage_health"] = "unknown"
        data["nvr"].update(
            {
                "storage_present": data["storage"].get("storage_present"),
                "playback_supported": data["storage"].get("playback_supported"),
                "disk_count": data["storage"].get("disk_count"),
                "healthy_disks": data["storage"].get("healthy_disks"),
                "failed_disks": data["storage"].get("failed_disks"),
                "disk_mode": data["storage"].get("disk_mode"),
                "work_mode": data["storage"].get("work_mode"),
                "total_capacity_mb": data["storage"].get("total_capacity_mb"),
                "free_capacity_mb": data["storage"].get("free_capacity_mb"),
                "used_capacity_mb": data["storage"].get("used_capacity_mb"),
                "hdds": data["storage"].get("hdds", []),
                "storage_info_supported": data["storage"].get("storage_info_supported", False),
                "storage_hdd_caps_supported": data["storage"].get("storage_hdd_caps_supported", False),
                "storage_extra_caps_supported": data["storage"].get("storage_extra_caps_supported", False),
            }
        )

        if self.recorder_mismatch:
            # Retry any unconfirmed process exits before reopening the recorder.
            await self.async_stop_alarm_stream()
        else:
            await self.async_stop_detached_streams(during_refresh=True)
        await self._reconcile_channels(cameras_by_id)
        self.recorder_mismatch = False
        if self.sentinel_history:
            self.sentinel_history.observe(cameras_by_id, self.sentinel.listening(), dt_util.now())
        if self.motion_history:
            self.motion_history.observe(cameras_by_id, self._alarm_states.get("stream_connected", False), dt_util.now())
            for channel, summary in self.motion_history.summaries.items():
                if summary["last_motion_at"]:
                    self.last_motion_at[channel] = summary["last_motion_at"]
                else:
                    self.last_motion_at.pop(channel, None)
        if self._resume_alerts:
            await self.async_start_alarm_stream()
        if alarm_inputs is not None:
            current_ids = {item["id"] for item in alarm_inputs}
            events = getattr(self, "_alarm_input_events", {})
            for item in self._alarm_inputs:
                ident = item["id"]
                if ident in current_ids:
                    continue
                if events.get(ident) is not input_events.get(ident):
                    alarm_inputs.append(item)
                else:
                    self._alarm_states.pop(f"alarm_input_{ident}", None)
                    events.pop(ident, None)
            self._alarm_inputs[:] = alarm_inputs
        data["nvr"].update(last_poll=int(time.time()), device_info_ms=latency, dashboard_api=1)
        return data

    @cached_property
    def _motion_timers(self) -> dict[str, asyncio.TimerHandle]:
        return {}

    def _mark_offline(self, channel, camera):
        camera["control_offline"] = True
        alarm.cancel_motion_timeout(self, channel)
        self._alarm_states.pop(f"motion_{channel}", None)
        self.video.clear_motion(channel)

    async def _suspend_channels(self, previous, channels):
        # Keep the last verified serial and address as evidence. A later
        # online response without a serial cannot resolve a conflict.
        cleanup = []
        for channel in channels:
            camera = previous[channel]
            camera["identity_uncertain"] = True
            camera["identity_revision"] = uuid4().hex
            self._invalidate_observations(channel)
            self._detach_channel_stream(channel)
            cleanup.append(self.video.async_stop_monitor(channel))
            cleanup.append(self.audio.async_stop_native_stream(channel))
        await async_finish_cleanup(*cleanup, self.async_stop_detached_streams(channels=channels))

    def _detach_channel_stream(self, channel):
        if main := self.main_stream_entities.get(str(channel)):
            main.detach_stream()
        entity = self._find_camera_entity(channel)
        if entity is not None and entity.stream is not None:
            entity.detach_stream()

    @cached_property
    def main_stream_entities(self):
        return {}

    @cached_property
    def _pending_stream_stops(self) -> dict[int, tuple[str, Any, asyncio.Lock]]:
        return {}

    def track_stream_stop(self, channel, stream):
        # Keep ownership even if the camera entity is removed before a retry.
        self._pending_stream_stops.setdefault(id(stream), (channel, stream, asyncio.Lock()))

    async def async_stop_detached_streams(self, *, channels=None, during_refresh=False):
        async def stop(channel, stream, lock):
            async with lock:
                if id(stream) not in self._pending_stream_stops:
                    return
                try:
                    async with asyncio.timeout(5):
                        await stream.stop()
                except Exception as err:
                    # Identity recovery and explicit shutdown require confirmation.
                    # Ordinary mode changes must not invalidate recorder polling.
                    if not during_refresh or self.observed_camera(channel).get("identity_uncertain"):
                        raise
                    _LOGGER.warning("Stream stop pending on channel %s (%s)", channel, type(err).__name__)
                    return
                del self._pending_stream_stops[id(stream)]

        await async_finish_cleanup(
            *(stop(channel, stream, lock) for channel, stream, lock in self._pending_stream_stops.values()
              if channels is None or channel in channels)
        )

    def _invalidate_observations(self, channel):
        alarm.cancel_motion_timeout(self, channel)
        self.last_motion_at.pop(channel, None)
        if self.motion_history:
            self.motion_history.forget(channel)
        if self.sentinel_history:
            self.sentinel_history.forget(channel)
        self._playback_debug_by_camera.pop(channel, None)
        self._ptz_capability_cache.pop(channel, None)
        entity = self._find_camera_entity(channel)
        if entity is not None:
            entity.reset_playback()
        self.video.invalidate_observations(channel)
        self.audio.invalidate_observations(channel)
        for kind in ("motion", "video_loss", "intrusion", "line_crossing", "tamper"):
            self._alarm_states.pop(f"{kind}_{channel}", None)

    async def _block_recorder(self):
        # A failed refresh leaves HA's previous inventory in memory. Block
        # access before yielding to teardown, including pending predictions.
        self.recorder_mismatch = True
        if (mosaic := getattr(self, "channel_zero_entity", None)) is not None:
            mosaic.detach_stream()
        self._resume_alerts = self._resume_alerts or self._alarm_stream_task is not None
        self._alarm_states.clear()
        self.last_motion_at.clear()
        self._alarm_inputs.clear()
        self._alarm_input_events = {}
        for camera in (self.data or {}).get("cameras", []):
            channel = str(camera["id"])
            camera["identity_revision"] = uuid4().hex
            self._invalidate_observations(channel)
            self._detach_channel_stream(channel)
        # Consecutive failed polls may not notify camera listeners.
        await self.async_stop_alarm_stream()

    @staticmethod
    def _identity_changed(previous, current):
        serial, ip = current.get("serial_number"), current.get("ip_address")
        known = previous.get("_verified_serial", previous.get("serial_number"))
        address = previous.get("_verified_ip", previous.get("ip_address"))
        if serial and known:
            return serial != known
        return bool((ip and address and address != ip) or previous.get("identity_uncertain"))

    async def _reconcile_channels(self, cameras):
        """Keep last verified evidence separate from this poll's observations."""
        old = {str(cam["id"]): cam for cam in (self.data or {}).get("cameras", [])}
        self._retired_channels = getattr(self, "_retired_channels", set()).difference(cameras)
        retire = old.keys() - cameras.keys()
        suspend = set()
        for channel, current in cameras.items():
            previous = old.get(channel, {})
            serial, ip = current.get("serial_number"), current.get("ip_address")
            known = previous.get("_verified_serial", previous.get("serial_number"))
            address = previous.get("_verified_ip", previous.get("ip_address"))
            changed = self._identity_changed(previous, current)
            replaced = bool(serial and changed)
            uncertain = not serial and changed
            if replaced:
                retire.add(channel)
            elif uncertain != previous.get("identity_uncertain", False):
                # Retry any incomplete shutdown before releasing a suspension.
                suspend.add(channel)
            elif serial and not known and previous and not (ip and address and ip == address):
                # No corroborating address. Retain configuration but discard
                # observations made before the first verifiable identity.
                self._invalidate_observations(channel)

            current["identity_uncertain"] = uncertain
            current["_verified_serial"] = known if uncertain else serial or known
            current["_verified_ip"] = address if uncertain else ip or (None if replaced else address)
            revision = previous.get("identity_revision")
            if replaced or uncertain != previous.get("identity_uncertain", False):
                revision = None
            current["identity_revision"] = revision or uuid4().hex

            # A missing optional status response cannot clear a known outage.
            if not replaced:
                if previous.get("_status_offline") and current.get("status_online") is None:
                    if current.get("online") is not False:
                        current["online"] = None
                    current["_status_offline"] = True
                if current.get("online") is None and previous.get("control_offline"):
                    current["control_offline"] = True
            if current.get("status_online") is False:
                current["_status_offline"] = True
            if current.get("online") is False or current.get("control_offline"):
                self._mark_offline(channel, current)

        # Invalidate every affected channel before the first asynchronous stop.
        self._retired_channels.update(retire | suspend)
        for channel in retire | suspend:
            self._invalidate_observations(channel)
        await async_finish_cleanup(
            *(self.video.async_forget_camera(channel) for channel in retire),
            *(self.audio.async_forget_camera(channel) for channel in retire),
            *(self.video.async_stop_monitor(channel) for channel in suspend),
            *(self.audio.async_stop_native_stream(channel) for channel in suspend),
        )
        self._retired_channels.difference_update(cameras)

    async def async_start_alarm_stream(self) -> None:
        if self.entry_state not in ("ready", "setting_up") or self.recorder_mismatch:
            return
        if not self._alarm_stream_task or self._alarm_stream_task.done():
            self._alarm_stream_task = self.entry.async_create_background_task(
                self.hass, alarm.listen(self), "Hikvision recorder events"
            )
        if self._alarm_stream_task is not None and not self._alarm_stream_task.done():
            self._resume_alerts = False

    async def _stop_alert_listener(self) -> None:
        alarm.cancel_motion_timeouts(self)
        task, self._alarm_stream_task = self._alarm_stream_task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def async_stop_alarm_stream(self) -> None:
        if self.speaker_queue:
            await self.speaker_queue.stop()
        if self.talk_session:
            await self.talk_session.close()
        sentinel = getattr(self, "sentinel", None)
        if sentinel and self.entry_state != "ready":
            async with sentinel.lock:
                await sentinel.stop()
        if self.entry_state in ("unloading", "partial_unload", "cleanup_failed"):
            if (mosaic := getattr(self, "channel_zero_entity", None)) is not None:
                mosaic.detach_stream()
            for main in self.main_stream_entities.values():
                main.detach_stream()
            for entity in getattr(self, "entities", {}).values():
                if entity.stream is not None:
                    entity.detach_stream()
        await async_finish_cleanup(
            self._stop_alert_listener(),
            self.async_stop_detached_streams(),
            self.audio.async_stop_all_native_streams(),
            self.video.async_stop_all_monitors(),
        )

        if self.motion_history:
            await self.motion_history.async_flush()
        if self.sentinel_history:
            await self.sentinel_history.async_flush()

    async def async_set_stream_profile(self, cam_id: str, profile: str) -> None:
        cam_key = str(cam_id)
        normalized = normalize_stream_profile(profile)
        if normalized not in self.get_stream_profiles(cam_key):
            raise UpdateFailed("Requested stream profile is unavailable")
        self._stream_profile_by_camera[cam_key] = normalized
        await self.async_request_refresh()

    async def async_set_stream_mode(self, cam_id: str, mode: str) -> None:
        cam_key = str(cam_id)
        normalized = self._normalize_stream_mode(mode)
        camera = self.get_camera(cam_key)
        if camera:
            camera["stream_mode"] = normalized
        entity = self._find_camera_entity(cam_key)
        if entity is not None:
            await entity.set_stream_mode(normalized)
            return

    def _recording_clock(self, requested_dt):
        """Use the same wire clock for playback, diagnostics and the day strip."""
        mode = getattr(getattr(self, "entry", None), "options", {}).get(CONF_PLAYBACK_CLOCK, "auto")
        model = str((self.data.get("nvr") or {}).get("model") or "").strip().upper().replace(" ", "")
        local_wire = mode == "local" or (mode == "auto" and model == "DS-7608NXI-K2/8P(D)")
        zone = dt_util.as_local(requested_dt).tzinfo if local_wire else dt_util.UTC

        def wire_time(instant):
            return instant.astimezone(zone).strftime("%Y-%m-%dT%H:%M:%SZ")

        def clip_time(value):
            parsed = _parse_hikvision_dt(value)
            if parsed is not None and local_wire and value.strip().endswith("Z"):
                return dt_util.as_utc(parsed.replace(tzinfo=zone, fold=requested_dt.astimezone(zone).fold))
            return parsed

        return local_wire, wire_time, clip_time

    async def async_day_windows(self, channel, day):
        local = dt_util.now()
        midnight = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=local.tzinfo)
        if not 0 <= (local.date() - midnight.date()).days < 30:
            raise ValueError("Day outside history")
        start = int(midnight.timestamp())
        end = int((midnight + timedelta(days=1)).timestamp())
        return {"start": start, "end": end, **await self.async_recording_windows(channel, start, end)}

    async def async_recording_windows(self, channel, start, end):
        """Return bounded, credential-free recording ranges without selecting a source."""
        camera = self.media_camera(channel)
        if not camera or not camera.get("stream_id") or not 0 < end - start <= 90000:
            raise UpdateFailed("Invalid recording query")
        revision = camera.get("identity_revision")
        track = _recording_track_id(str(camera["id"]))
        begin = datetime.fromtimestamp(start, dt_util.UTC)
        finish = datetime.fromtimestamp(end, dt_util.UTC)
        _, wire, parse = self._recording_clock(begin)
        search_id = str(uuid4())
        windows = set()
        incomplete = False
        offset = 0
        for _ in range(4):
            xml = await self._recording_page(track, wire(begin), wire(finish), search_id, offset)
            camera = self.media_camera(channel)
            if not camera or camera.get("identity_revision") != revision or self.recorder_mismatch:
                raise UpdateFailed("Camera changed")
            status = (safe_find_text(xml, "responseStatusStrg") or "").upper()
            count = sum(node.tag.split("}")[-1] == "searchMatchItem" for node in xml.iter())
            if not count and status not in ("OK", "NO MATCHES", "NO MATCH", "NOMATCHES"):
                raise UpdateFailed("Unconfirmed recording search")
            matches = self._parse_playback_matches(xml)
            if len(matches) != count:
                incomplete = True
            for item in matches:
                if item["track_id"] not in (None, track):
                    incomplete = True
                    continue
                try:
                    uri = urlsplit(item["playback_uri"])
                    if uri.scheme not in ("rtsp", "rtsps") or not _matches_track(uri, track):
                        incomplete = True
                        continue
                except ValueError:
                    incomplete = True
                    continue
                left, right = parse(item["start_time"]), parse(item["end_time"])
                if not left or not right or left >= right:
                    incomplete = True
                elif max(left, begin) < min(right, finish):
                    windows.add((max(start, int(left.timestamp())), min(end, int(right.timestamp()))))
            if count < 128 and status != "MORE":
                return {"windows": sorted(windows), "partial": incomplete}
            offset += count
        return {"windows": sorted(windows), "partial": True}

    async def _recording_page(self, track_id, search_start, search_end, search_id, offset):
        payload = f"""<CMSearchDescription version="2.0" xmlns="http://www.isapi.org/ver20/XMLSchema">
  <searchID>{search_id}</searchID>
  <trackIDList><trackID>{track_id}</trackID></trackIDList>
  <timeSpanList><timeSpan><startTime>{search_start}</startTime><endTime>{search_end}</endTime></timeSpan></timeSpanList>
  <maxResults>128</maxResults>
  <searchResultPosition>{offset}</searchResultPosition>
</CMSearchDescription>"""
        return await self._request_xml(
            "POST", "/ISAPI/ContentMgmt/search", body=payload,
            headers={"Content-Type": "application/xml"}, expected=(200, 201),
        )

    async def async_playback_seek(
        self,
        cam_id: str,
        start: str | None = None,
        end: str | None = None,
    ) -> dict:
        target_camera = self.media_camera(cam_id)
        if not target_camera:
            raise UpdateFailed(f"Unknown camera {cam_id}")
        if "stream_id" in target_camera and not target_camera["stream_id"]:
            raise UpdateFailed("No stream is available for playback")

        revision = target_camera.get("identity_revision")
        track_id = _recording_track_id(str(target_camera["id"]))
        requested_time = start or end
        requested_dt = _parse_hikvision_dt(requested_time)
        end_dt = _parse_hikvision_dt(end) if end else None
        if requested_dt is None or (end and (end_dt is None or end_dt <= requested_dt)):
            raise UpdateFailed("Invalid recording timestamp or playback interval")
        local_wire, wire_time, clip_time = self._recording_clock(requested_dt)

        search_start = wire_time(requested_dt - timedelta(hours=12))
        search_end = wire_time(end_dt or requested_dt + timedelta(hours=12))
        offset = 0
        search_id = str(uuid4())
        for _ in range(100):
            xml = await self._recording_page(track_id, search_start, search_end, search_id, offset)
            current = self.media_camera(cam_id)
            if not current or current.get("identity_revision") != revision or (
                "stream_id" in current and not current["stream_id"]
            ):
                raise UpdateFailed("Camera or stream changed during playback search")
            matches = self._parse_playback_matches(xml)
            for item in matches:
                begin = clip_time(item["start_time"])
                finish = clip_time(item["end_time"])
                if begin is None or finish is None or not begin <= requested_dt < finish:
                    continue
                # The recorder can advertise a different interface. Always
                # use the configured recorder authority for credentials.
                if item.get("track_id") not in (None, track_id):
                    continue
                try:
                    parts = urlsplit(item["playback_uri"])
                    port = parts.port or self.rtsp_port
                except ValueError:
                    continue
                if (
                    parts.scheme not in {"rtsp", "rtsps"}
                    or not parts.path.startswith("/")
                    or not _matches_track(parts, track_id)
                ):
                    continue
                host = url_host(self.host)
                uri = urlunsplit((parts.scheme, f"{host}:{port}", parts.path, parts.query, ""))
                clip_end = min(finish, end_dt) if end_dt else finish
                # Both RTSP timestamps are serialized to whole seconds. Reject an
                # empty window or one which rounds outside the recorded segment.
                wire_start = requested_dt.replace(microsecond=0)
                wire_end = clip_end.replace(microsecond=0)
                if wire_start < begin or wire_start >= wire_end:
                    continue
                adjusted = _inject_rtsp_playback_window(uri, wire_time(requested_dt), wire_time(clip_end))
                self._store_playback_debug(
                    cam_id,
                    {
                        "ok": True,
                        "track_id": track_id,
                        "requested_time": requested_time,
                        "match_count": len(matches),
                    },
                )
                return {
                    "camera_id": str(cam_id),
                    "track_id": track_id,
                    "playback_uri": inject_rtsp_credentials(
                        adjusted, self.username, self.password, self.rtsp_port
                    ),
                    "playback_clip_start_time": begin.isoformat() if local_wire else item["start_time"],
                    "playback_clip_end_time": clip_end.isoformat(),
                    "playback_requested_time": requested_time,
                    "match_count": len(matches),
                }
            count = sum(node.tag.split("}")[-1] == "searchMatchItem" for node in xml.iter())
            more = (safe_find_text(xml, "responseStatusStrg") or "").upper() == "MORE"
            if not count or (count < 128 and not more):
                break
            offset += count
        else:
            raise UpdateFailed("Recording search exceeded the page limit")
        self._store_playback_debug(cam_id, {"ok": False, "reason": "No matching recording"})
        return {"camera_id": str(cam_id), "matches": [], "match_count": 0}

    async def async_playback_stop(self, cam_id: str) -> None:
        self._playback_debug_by_camera.pop(str(cam_id), None)
        self.async_update_listeners()
