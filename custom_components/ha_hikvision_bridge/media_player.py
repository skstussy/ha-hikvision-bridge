"""Local announcements on cameras with verified recorder speaker routes."""
from __future__ import annotations

import hashlib
import math

from homeassistant.components import media_source, tts
from homeassistant.components.media_player import (
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .announcements import LOCAL, TEST_SOUND, TTS, SpeakerQueue, chime, decode, read_local
from .const import DOMAIN
from .helpers import build_camera_device_info, get_dvr_serial, register_discovery


async def async_setup_entry(hass, entry, async_add_entities):
    c = hass.data[DOMAIN][entry.entry_id]
    serial = get_dvr_serial(c, entry)
    c.speaker_queue = SpeakerQueue(c)

    def build():
        for cam in c.data.get("cameras", []):
            if cam.get("talk_route"):
                yield CameraSpeaker(c, serial, cam)

    register_discovery(c, entry, async_add_entities, build, speakers=True)


class CameraSpeaker(CoordinatorEntity, MediaPlayerEntity):
    """Expose audio output as a separate, controllable entity on the camera device."""

    _attr_has_entity_name = True
    _attr_name = "Speaker"
    _attr_device_class = MediaPlayerDeviceClass.SPEAKER
    _attr_supported_features = (
        MediaPlayerEntityFeature.PLAY_MEDIA | MediaPlayerEntityFeature.STOP
        | MediaPlayerEntityFeature.VOLUME_SET | MediaPlayerEntityFeature.BROWSE_MEDIA
        | MediaPlayerEntityFeature.MEDIA_ANNOUNCE
    )

    def __init__(self, coordinator, serial, cam):
        super().__init__(coordinator)
        self.channel = str(cam["id"])
        self._attr_unique_id = f"hikvision_{serial}_speaker_{self.channel}"
        self._attr_device_info = build_camera_device_info(serial, cam, coordinator.recorder_device_id)
        self.queue = coordinator.speaker_queue
        self._volume = 0.5
        self.error = None
        self.removed = False

    def camera(self):
        return next((entity for entity in getattr(self.coordinator, "entities", {}).values()
                     if getattr(entity, "_cam_id", None) == self.channel), None)

    @property
    def available(self):
        c = self.coordinator
        cam = c.media_camera(self.channel)
        return bool(not self.removed and c.last_update_success and cam.get("talk_route")
                    and cam.get("identity_revision") and cam.get("online") is not False
                    and not cam.get("control_offline") and self.camera() is not None)

    def target(self):
        c = self.coordinator
        camera = self.camera()
        if not self.available or c.entry_state != "ready" or camera._playback_active:
            raise ValueError("Camera is unavailable or playing a recording")
        cam = c.media_camera(self.channel)
        return camera, cam["identity_revision"], cam["talk_route"]

    def publish(self):
        if not self.removed and self.hass and self.entity_id:
            self.async_write_ha_state()

    @property
    def state(self):
        if self.queue.current and self.queue.current.speaker is self:
            session = self.coordinator.talk_session
            if session and session.owner is self.queue and session.transmitting:
                return MediaPlayerState.PLAYING
            return MediaPlayerState.BUFFERING
        return MediaPlayerState.IDLE

    @property
    def extra_state_attributes(self):
        session = self.coordinator.talk_session
        cam = self.coordinator.media_camera(self.channel)
        identity = cam.get("_verified_serial") or cam.get("serial_number") or cam.get("identity_revision")
        return {
            "bridge_role": "camera_speaker",
            "entry_id": self.coordinator.entry.entry_id,
            "channel": self.channel,
            "identity_revision": cam.get("identity_revision"),
            "speaker_key": hashlib.sha256(str(identity).encode()).hexdigest()[:24],
            "queued": sum(job.speaker is self for job in self.queue.pending),
            "talk_active": bool(session and session.owner is not self.queue and session.channel == self.channel),
            "announcement_error": self.error,
        }

    @property
    def volume_level(self):
        return self._volume

    async def async_set_volume_level(self, volume):
        if not math.isfinite(volume) or not 0 <= volume <= 1:
            raise ServiceValidationError("Use a volume between zero and one")
        self._volume = volume
        self.publish()

    async def async_browse_media(self, media_content_type=None, media_content_id=None):
        return await media_source.async_browse_media(
            self.hass, media_content_id or LOCAL.rstrip("/"),
            content_filter=lambda item: item.can_expand or (item.media_content_type or "").startswith("audio/"),
        )

    async def async_play_media(self, media_type, media_id, **kwargs):
        if media_id != TEST_SOUND and not media_id.startswith((LOCAL, TTS)):
            raise ServiceValidationError("Choose Home Assistant TTS or an audio file in My media")
        try:
            self.queue.enqueue(self, media_id)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from None

    async def load(self, media_id):
        if media_id == TEST_SOUND:
            return await self.hass.async_add_executor_job(chime)
        if media_id.startswith(TTS):
            fmt, data = await tts.async_get_media_source_audio(self.hass, media_id)
        else:
            item = await media_source.async_resolve_media(self.hass, media_id, self.entity_id)
            if not item.path:
                raise ValueError("Local media required")
            fmt, data = await self.hass.async_add_executor_job(
                read_local, item.path, tuple(self.hass.config.media_dirs.values())
            )
        return await self.hass.async_add_executor_job(decode, fmt, data)

    async def async_media_stop(self):
        await self.queue.stop(self)
        self.error = None
        self.publish()

    async def async_will_remove_from_hass(self):
        self.removed = True
        await self.queue.stop(self)
        await super().async_will_remove_from_hass()
