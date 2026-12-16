from __future__ import annotations

import hashlib

from aiohttp import ClientError
from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.core import callback
from homeassistant.helpers.update_coordinator import CoordinatorEntity, UpdateFailed

from .const import (
    CONF_CHANNEL_ZERO,
    CONF_FULLSCREEN_HD,
    DEFAULT_STREAM_MODE,
    DOMAIN,
    STREAM_MODE_RTSP,
    STREAM_MODE_RTSP_DIRECT,
    STREAM_MODE_SNAPSHOT,
    STREAM_MODE_WEBRTC,
    STREAM_MODE_WEBRTC_DIRECT,
)
from .helpers import (
    build_camera_device_info,
    build_nvr_device_info,
    build_rtsp_direct_url,
    get_dvr_serial,
    register_discovery,
)


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]
    dvr_serial = get_dvr_serial(coordinator, entry)
    register_discovery(
        coordinator, entry, async_add_entities, lambda: _entities(coordinator, entry, dvr_serial)
    )


def _entities(coordinator, entry, dvr_serial):
    entities = [
        HikvisionCameraEntity(coordinator, dvr_serial, cam["id"])
        for cam in coordinator.data.get("cameras", [])
    ]
    if getattr(entry, "options", {}).get(CONF_CHANNEL_ZERO):
        entities.append(HikvisionChannelZero(coordinator, entry, dvr_serial))
    if getattr(entry, "options", {}).get(CONF_FULLSCREEN_HD):
        entities.extend(HikvisionMainStream(coordinator, dvr_serial, cam["id"])
                        for cam in coordinator.data.get("cameras", []))
    return entities


class HikvisionMainStream(CoordinatorEntity, Camera):
    """Optional live-only camera. Never join the playback or control registry."""

    _attr_supported_features = CameraEntityFeature.STREAM
    _attr_has_entity_name = True
    _attr_name = "Main stream"
    use_stream_for_stills = True

    def __init__(self, coordinator, dvr_serial, channel):
        CoordinatorEntity.__init__(self, coordinator)
        Camera.__init__(self)
        self.channel = str(channel)
        self._attr_unique_id = f"hikvision_{dvr_serial}_live_main_{self.channel}"
        self._attr_device_info = build_camera_device_info(
            dvr_serial, coordinator.get_camera(self.channel), coordinator.recorder_device_id
        )

    def _main_id(self):
        c = self.coordinator
        cam = c.media_camera(self.channel)
        profile = (cam.get("stream_profile_map") or {}).get("main") or {}
        ident = str(profile.get("stream_id", ""))
        if (c.entry.options.get(CONF_FULLSCREEN_HD) and c.last_update_success
                and cam.get("identity_revision") and cam.get("online") is not False
                and profile.get("video_enabled", True) and ident == self.channel + "01"):
            return ident
        return None

    @property
    def available(self):
        return bool(self._main_id())

    @property
    def extra_state_attributes(self):
        c = self.coordinator
        return {"entry_id": c.entry.entry_id, "bridge_role": "fullscreen_main",
                "source_channel": self.channel, "card_visible": False, "stream_id": self._main_id(),
                "identity_revision": c.media_camera(self.channel).get("identity_revision")}

    async def stream_source(self):
        c = self.coordinator
        ident = self._main_id()
        return build_rtsp_direct_url(c.username, c.password, c.host, ident, c.rtsp_port) if ident else None

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.coordinator.main_stream_entities[self.channel] = self

    def detach_stream(self):
        previous, self.stream = self.stream, None
        if previous is not None:
            settings = getattr(previous, "dynamic_stream_settings", None)
            if settings is not None:
                settings.preload_stream = False
            self.coordinator.track_stream_stop(self.channel, previous)

    @callback
    def _handle_coordinator_update(self):
        if self.stream is not None and not self.available and self.coordinator.entry_state == "ready":
            self.detach_stream()
            self.hass.async_create_task(self.coordinator.async_stop_detached_streams(channels={self.channel}))
        super()._handle_coordinator_update()

    async def async_will_remove_from_hass(self):
        c = self.coordinator
        if c.main_stream_entities.get(self.channel) is self:
            del c.main_stream_entities[self.channel]
        if c.entry_state in ("unloading", "partial_unload", "cleanup_failed"):
            self.detach_stream()
        await super().async_will_remove_from_hass()


class HikvisionChannelZero(CoordinatorEntity, Camera):
    """Optional recorder mosaic. Never register it as an individual channel."""

    _attr_supported_features = CameraEntityFeature.STREAM
    _attr_has_entity_name = True
    _attr_name = "Channel Zero"
    use_stream_for_stills = True

    def __init__(self, coordinator, entry, dvr_serial):
        CoordinatorEntity.__init__(self, coordinator)
        Camera.__init__(self)
        self._entry = entry
        self._attr_unique_id = f"hikvision_{dvr_serial}_channel_zero"
        self._attr_device_info = build_nvr_device_info(
            dvr_serial, entry, coordinator.data.get("device_xml")
        )

    @property
    def available(self):
        c = self.coordinator
        return (
            c.last_update_success and not c.recorder_mismatch
            and c.entry_state in ("setting_up", "ready")
            and bool(self._entry.options.get(CONF_CHANNEL_ZERO))
        )

    @property
    def extra_state_attributes(self):
        return {"entry_id": self._entry.entry_id, "bridge_role": "channel_zero", "stream_id": "001"}

    async def stream_source(self):
        if not self.available:
            return None
        c = self.coordinator
        return build_rtsp_direct_url(c.username, c.password, c.host, "001", c.rtsp_port)

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.coordinator.channel_zero_entity = self

    def detach_stream(self):
        previous, self.stream = self.stream, None
        if previous is not None:
            settings = getattr(previous, "dynamic_stream_settings", None)
            if settings is not None:
                settings.preload_stream = False
            self.coordinator.track_stream_stop("0", previous)

    async def async_will_remove_from_hass(self):
        c = self.coordinator
        if getattr(c, "channel_zero_entity", None) is self:
            c.channel_zero_entity = None
        if c.entry_state in ("unloading", "partial_unload", "cleanup_failed"):
            self.detach_stream()
        await super().async_will_remove_from_hass()


class HikvisionCameraEntity(CoordinatorEntity, Camera):
    _attr_supported_features = CameraEntityFeature.STREAM

    @property
    def use_stream_for_stills(self) -> bool:
        """Use the JPEG endpoint when snapshot mode has no stream."""
        return self._playback_active or self._stream_mode != STREAM_MODE_SNAPSHOT

    def __init__(self, coordinator, dvr_serial, cam_id):
        CoordinatorEntity.__init__(self, coordinator)
        Camera.__init__(self)
        self._dvr_serial = dvr_serial
        self._cam_id = str(cam_id)
        self._attr_has_entity_name = True
        self._attr_name = None
        self._attr_unique_id = f"hikvision_{dvr_serial}_camera_{self._cam_id}"
        self._stream_mode = DEFAULT_STREAM_MODE
        self._playback_generation = 0
        self._playback_uri = None
        self._playback_active = False
        self._playback_requested_time = None
        self._playback_error = None
        self._playback_clip_start_time = None
        self._playback_clip_end_time = None

    def _cam(self):
        return next(
            (c for c in self.coordinator.data.get("cameras", []) if str(c["id"]) == self._cam_id),
            {},
        )

    def _stream(self):
        return self.coordinator.get_active_stream(self._cam_id)

    def _stream_profiles(self):
        return self.coordinator.get_stream_profiles(self._cam_id)

    @staticmethod
    def _profile_stream_id(profile_value):
        if isinstance(profile_value, dict):
            return profile_value.get("stream_id") or profile_value.get("id")
        if isinstance(profile_value, str):
            return profile_value
        return None

    @property
    def brand(self):
        return "Hikvision"

    @property
    def model(self):
        return self._cam().get("model")

    @property
    def available(self):
        cam = self._cam()
        # Unknown connectivity still permits opening a discovered stream.
        return (
            self.coordinator.last_update_success
            and bool(self.coordinator.media_camera(self._cam_id))
            and bool(cam.get("stream_id"))
            and cam.get("online") is not False
        )

    @property
    def is_streaming(self):
        return self.available and self.stream is not None and bool(self._current_source())

    @property
    def device_info(self):
        return build_camera_device_info(self._dvr_serial, self._cam(), self.coordinator.recorder_device_id)

    @property
    def extra_state_attributes(self):
        cam = self._cam()
        stream = self._stream()
        profiles = self._stream_profiles()
        identity = cam.get("_verified_serial") or cam.get("serial_number") or cam.get("identity_revision")
        storage = self.coordinator.data.get("storage", {})
        active_video_method = (
            "Snapshot"
            if self._stream_mode == STREAM_MODE_SNAPSHOT
            else "RTSP Direct"
            if self._stream_mode == STREAM_MODE_RTSP_DIRECT
            else "RTSP"
            if self._stream_mode == STREAM_MODE_RTSP
            else "WebRTC Direct"
            if self._stream_mode == STREAM_MODE_WEBRTC_DIRECT
            else "WebRTC"
        )
        return {
            "entry_id": self.coordinator.entry.entry_id,
            "channel": self._cam_id,
            "identity_revision": cam.get("identity_revision"),
            "stream_id": stream.get("stream_id"),
            "stream_name": stream.get("stream_name"),
            "stream_profile": self.coordinator.get_selected_stream_profile(self._cam_id),
            "stream_profile_label": "Main-stream"
            if self.coordinator.get_selected_stream_profile(self._cam_id) == "main"
            else "Sub-stream",
            "available_stream_profiles": sorted(list(profiles.keys())),
            "display_key": hashlib.sha256(str(identity).encode()).hexdigest()[:24] if identity else None,
            "stream_settings": {
                name: {k: profile.get(k) for k in (
                    "width", "height", "video_codec", "max_frame_rate", "bitrate_mode", "constant_bitrate"
                )}
                for name, profile in profiles.items() if name in ("main", "sub") and isinstance(profile, dict)
            },
            "main_stream_id": self._profile_stream_id(profiles.get("main")),
            "sub_stream_id": self._profile_stream_id(profiles.get("sub")),
            "ptz_supported": cam.get("ptz_supported"),
            "talkback_supported": bool(cam.get("talk_route") and not cam.get("identity_uncertain")),
            "talkback_codec": cam["talk_route"][1] if cam.get("talk_route") else None,
            "ptz_proxy_supported": cam.get("ptz_proxy_supported"),
            "ptz_control_method": cam.get("ptz_control_method"),
            "ptz_capability_mode": cam.get("ptz_capability_mode"),
            "ptz_implementation": cam.get("ptz_implementation"),
            "ptz_proxy_ctrl_mode": cam.get("ptz_proxy_ctrl_mode"),
            "ptz_momentary_supported": cam.get("ptz_momentary_supported"),
            "ptz_continuous_supported": cam.get("ptz_continuous_supported"),
            "ptz_proxy_momentary_supported": cam.get("ptz_proxy_momentary_supported"),
            "ptz_proxy_continuous_supported": cam.get("ptz_proxy_continuous_supported"),
            "ptz_unsupported_reason": cam.get("ptz_unsupported_reason"),
            "card_visible": cam.get("card_visible"),
            "online": cam.get("online"),
            "identity_uncertain": cam.get("identity_uncertain", False),
            "stream_mode": self._stream_mode,
            "video_method": active_video_method,
            "stream_transport": stream.get("transport"),
            "stream_video_codec": stream.get("video_codec"),
            "stream_width": stream.get("width"),
            "stream_height": stream.get("height"),
            "stream_bitrate_mode": stream.get("bitrate_mode"),
            "stream_bitrate": stream.get("constant_bitrate"),
            "stream_max_frame_rate": stream.get("max_frame_rate"),
            "stream_audio_codec": stream.get("audio_codec"),
            "playback_active": self._playback_active,
            "playback_requested_time": self._playback_requested_time,
            "playback_error": self._playback_error,
            "playback_clip_start_time": self._playback_clip_start_time,
            "playback_clip_end_time": self._playback_clip_end_time,
            "playback_state_label": "playback" if self._playback_active and self._playback_uri else "live",
            "playback_supported": storage.get("playback_supported", False),
            "storage_present": storage.get("storage_present", False),
            "storage_info_supported": storage.get("storage_info_supported", False),
            "storage_hdd_caps_supported": storage.get("storage_hdd_caps_supported", False),
        }

    async def stream_source(self):
        return self._current_source()

    def _current_source(self):
        if not self.coordinator.media_camera(self._cam_id).get("stream_id"):
            return None
        stream = self._stream()
        cam = self._cam()
        rtsp_url = stream.get("rtsp_url") or cam.get("rtsp_url")
        direct_rtsp_url = stream.get("rtsp_direct_url") or cam.get("rtsp_direct_url")
        if self._playback_active and self._playback_uri:
            return self._playback_uri
        if self._stream_mode == STREAM_MODE_SNAPSHOT:
            return None
        if self._stream_mode in (STREAM_MODE_RTSP_DIRECT, STREAM_MODE_WEBRTC_DIRECT):
            return direct_rtsp_url or rtsp_url
        return rtsp_url or direct_rtsp_url

    async def async_camera_image(self, width=None, height=None):
        try:
            return await self.coordinator.snapshot_image(self._cam_id)
        except (TimeoutError, ClientError, UpdateFailed):
            return None

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        if not hasattr(self.coordinator, "entities"):
            self.coordinator.entities = {}
        self.coordinator.entities[self.entity_id] = self

    async def async_will_remove_from_hass(self):
        self.reset_playback()
        if self.coordinator.entry_state == "unloading" and self.stream is not None:
            # Entry shutdown drains these even after the entity is gone.
            self.detach_stream()
        await super().async_will_remove_from_hass()
        entities = getattr(self.coordinator, "entities", {})
        entities.pop(self.entity_id, None)

    @callback
    def _handle_coordinator_update(self):
        self._update_stream_source()
        super()._handle_coordinator_update()

    def detach_stream(self):
        previous, self.stream = self.stream, None
        settings = getattr(previous, "dynamic_stream_settings", None)
        if settings is not None:
            # Core otherwise keeps the detached decode worker alive.
            settings.preload_stream = False
        self.coordinator.track_stream_stop(self._cam_id, previous)

    def _update_stream_source(self):
        # Alarm notifications still run during unload. Losing command access
        # temporarily is not the same as losing the camera or its identity.
        decision = getattr(self.coordinator, "unload_decision", None)
        if self.coordinator.entry_state == "unloading" and decision and not decision.is_set():
            camera = self.coordinator.observed_camera(self._cam_id)
            if camera.get("stream_id") and not camera.get("identity_uncertain"):
                return
        if not self.coordinator.media_camera(self._cam_id).get("stream_id"):
            # Invalidate pending seeks even if HA has no stream worker attached.
            self.reset_playback()
        if self.stream is None:
            return
        source = self._current_source()
        if source is None:
            self.detach_stream()
            self.hass.async_create_task(self.coordinator.async_stop_detached_streams(channels={self._cam_id}))
        elif self.stream.source != source:
            self.stream.update_source(source)

    async def _apply_source(self):
        if self.stream is not None and self._current_source() is None:
            self.detach_stream()
            await self.coordinator.async_stop_detached_streams(channels={self._cam_id})
        else:
            self._update_stream_source()
        self.async_write_ha_state()

    async def set_stream_mode(self, mode):
        if mode in (
            STREAM_MODE_WEBRTC,
            STREAM_MODE_WEBRTC_DIRECT,
            STREAM_MODE_RTSP,
            STREAM_MODE_RTSP_DIRECT,
            STREAM_MODE_SNAPSHOT,
        ):
            self.reset_playback()
            self._stream_mode = mode
            await self._apply_source()

    def set_stream_profile(self, profile):
        self.coordinator.set_stream_profile(self._cam_id, profile)
        self.async_write_ha_state()

    async def start_playback(
        self, playback_uri, requested_time=None, error=None, clip_start_time=None, clip_end_time=None
    ):
        self._playback_uri = playback_uri
        self._playback_requested_time = requested_time
        self._playback_error = error
        self._playback_clip_start_time = clip_start_time
        self._playback_clip_end_time = clip_end_time
        self._playback_active = bool(playback_uri)
        await self._apply_source()

    def begin_seek(self):
        self._playback_generation += 1
        return self._playback_generation

    def seek_is_current(self, generation):
        return self._playback_generation == generation

    def reset_playback(self):
        self._playback_generation += 1
        self._playback_uri = None
        self._playback_active = False
        self._playback_requested_time = None
        self._playback_error = None
        self._playback_clip_start_time = None
        self._playback_clip_end_time = None

    async def stop_playback(self):
        self.reset_playback()
        await self._apply_source()
