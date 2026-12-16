from __future__ import annotations

import asyncio
import logging
import math

import voluptuous as vol
from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.components.websocket_api import async_register_command
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr

from .const import (
    DOMAIN,
    PLATFORMS,
    SERVICE_AUDIO_APPLY_CALIBRATION,
    SERVICE_AUDIO_CAPTURE_CLIP,
    SERVICE_AUDIO_DISABLE,
    SERVICE_AUDIO_DISABLE_CLASSIFIER,
    SERVICE_AUDIO_ENABLE,
    SERVICE_AUDIO_ENABLE_CLASSIFIER,
    SERVICE_AUDIO_INGEST_SAMPLES,
    SERVICE_AUDIO_RECALIBRATE,
    SERVICE_AUDIO_SENTINEL,
    SERVICE_AUDIO_SET_THRESHOLD,
    SERVICE_AUDIO_START_STREAM,
    SERVICE_AUDIO_STOP_STREAM,
    SERVICE_FOCUS,
    SERVICE_GOTO_PRESET,
    SERVICE_IRIS,
    SERVICE_PLAYBACK_SEEK,
    SERVICE_PLAYBACK_STOP,
    SERVICE_PTZ,
    SERVICE_RETURN_HOME,
    SERVICE_SET_STREAM_MODE,
    SERVICE_SET_STREAM_PROFILE,
    SERVICE_VIDEO_ANALYZE_SNAPSHOT,
    SERVICE_VIDEO_DISABLE,
    SERVICE_VIDEO_DISABLE_CLASSIFIER,
    SERVICE_VIDEO_ENABLE,
    SERVICE_VIDEO_ENABLE_CLASSIFIER,
    SERVICE_VIDEO_SET_THRESHOLD,
    SERVICE_VIDEO_START_MONITOR,
    SERVICE_VIDEO_STOP_MONITOR,
    SERVICE_ZOOM,
)
from .coordinator import HikvisionCoordinator
from .motion_history import motion_store, sentinel_store
from .helpers import get_dvr_serial, safe_find_text
from .audio_model import DEFAULT_SOUNDS, SOUNDS
from .sentinel import CHANNELS_OPTION, PROFILES_OPTION, SOUNDS_OPTION, OPTION as SENTINEL_OPTION
from .websocket import (
    async_handle_talk,
    async_handle_dashboard,
    async_handle_diagnostics,
    async_handle_get_debug_events,
    async_handle_motion_history,
    async_handle_sentinel_history,
    async_handle_get_isapi_catalog,
    async_handle_get_isapi_probe_results,
    async_handle_run_isapi_probe,
    async_handle_webrtc_url,
    async_subscribe_debug,
)

SERVICE_DOMAINS = (DOMAIN,)
_LOGGER = logging.getLogger(__name__)


def _sample(value):
    if type(value) not in (float, int) or not -32768 <= value <= 32767:
        raise vol.Invalid("Expected a finite PCM sample")
    return value


def _sound_threshold(value):
    if type(value) not in (int, float) or not 0.01 <= value <= 1:
        raise vol.Invalid("Use a minimum confidence from 0.01 to 1")
    return float(value)


def _finite_float(value):
    result = vol.Coerce(float)(value)
    if not math.isfinite(result):
        raise vol.Invalid("must be a finite number")
    return result


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    from homeassistant.loader import async_get_integration

    integration = await async_get_integration(hass, DOMAIN)
    hass.data[f"{DOMAIN}_version"] = integration.version
    hass.data.setdefault(DOMAIN, {})
    async_register_command(hass, async_handle_webrtc_url)
    async_register_command(hass, async_handle_get_debug_events)
    async_register_command(hass, async_handle_motion_history)
    async_register_command(hass, async_handle_dashboard)
    async_register_command(hass, async_handle_talk)
    async_register_command(hass, async_handle_diagnostics)
    async_register_command(hass, async_handle_sentinel_history)
    async_register_command(hass, async_handle_get_isapi_catalog)
    async_register_command(hass, async_handle_get_isapi_probe_results)
    async_register_command(hass, async_handle_run_isapi_probe)
    async_register_command(hass, async_subscribe_debug)
    return True


_PENDING_CLEANUP = f"{DOMAIN}_pending_cleanup"
_RETRY_DELAYS = (1, 5, 15)


class _PendingCleanup:
    """Retain workers outside the service registry and the entry task group."""

    def __init__(self, hass, entry, coordinator):
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self.lock = asyncio.Lock()
        # A config entry's own tasks may already have been cancelled by Core.
        create_task = getattr(hass, "async_create_background_task", asyncio.create_task)
        self.task = create_task(self._retry(), name="Hikvision worker cleanup")

    async def finish(self):
        async with self.lock:
            pending = self.hass.data[_PENDING_CLEANUP]
            if pending.get(self.entry.entry_id) is not self:
                return
            async with asyncio.timeout(30):
                await self.coordinator.async_stop_alarm_stream()
            del pending[self.entry.entry_id]
            if self.task is not asyncio.current_task():
                self.task.cancel()
            if self.coordinator.entry_state == "cleanup_failed":
                _remove_entry(self.hass, self.entry, self.coordinator)

    async def _retry(self):
        for delay in _RETRY_DELAYS:
            await asyncio.sleep(delay)
            try:
                await self.finish()
                return
            except Exception as err:
                _LOGGER.warning("Hikvision cleanup retry failed (%s)", type(err).__name__)
        _LOGGER.error("Hikvision cleanup incomplete for entry %s", self.entry.entry_id)


async def _stop_workers(hass, entry, coordinator):
    try:
        await coordinator.async_stop_alarm_stream()
    except BaseException:
        pending = hass.data.setdefault(_PENDING_CLEANUP, {})
        if entry.entry_id not in pending:
            pending[entry.entry_id] = _PendingCleanup(hass, entry, coordinator)
        raise


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    pending = hass.data.get(_PENDING_CLEANUP, {}).get(entry.entry_id)
    if pending is not None:
        # Never start a replacement while an old worker is still unconfirmed.
        await pending.finish()
    if entry.entry_id in hass.data.get(DOMAIN, {}):
        raise ServiceValidationError("Previous recorder entry has not finished unloading")
    coordinator = HikvisionCoordinator(hass, entry)
    if not entry.data.get("recorder_serial"):
        devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        coordinator.prepare_legacy_entry(devices)
    await coordinator.async_config_entry_first_refresh()
    serial = coordinator.data.get("nvr", {}).get("serial_number")
    if serial and not entry.data.get("recorder_serial"):
        hass.config_entries.async_update_entry(entry, data={**entry.data, "recorder_serial": serial})

    # Platforms need the coordinator while they set up. Services must wait.
    coordinator.entry_state = "setting_up"
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    forwarding = False
    try:
        _create_parent_dvr_device(hass, entry, coordinator)
        for service_domain in SERVICE_DOMAINS:
            await _async_register_services(hass, service_domain)
            await _register_stream_service(hass, service_domain)
        forwarding = True
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        await coordinator.async_start_alarm_stream()
    except BaseException:
        coordinator.entry_state = "unloading"
        try:
            if forwarding:
                try:
                    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
                        _LOGGER.warning("Hikvision platform rollback was incomplete")
                except Exception:
                    _LOGGER.exception("Failed to roll back Hikvision platforms")
        finally:
            try:
                await _stop_workers(hass, entry, coordinator)
            except Exception:
                _LOGGER.exception("Failed to stop Hikvision workers during setup rollback")
            finally:
                _remove_entry(hass, entry, coordinator)
        raise
    coordinator.entry_state = "ready"
    if getattr(coordinator, "speaker_queue", None):
        # The camera and speaker platforms can finish loading in either order.
        coordinator.async_update_listeners()
    if getattr(entry, "options", {}).get(SENTINEL_OPTION) is True:
        coordinator.sentinel.start()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete retained motion times when the recorder entry is removed."""
    await motion_store(hass, entry.entry_id).async_remove()
    await sentinel_store(hass, entry.entry_id).async_remove()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    pending = hass.data.get(_PENDING_CLEANUP, {}).get(entry.entry_id)
    if pending is not None:
        await pending.finish()
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator is None:
        return True
    previous = getattr(coordinator, "entry_state", "ready")
    if previous not in ("ready", "partial_unload", "cleanup_failed"):
        return False
    coordinator.entry_state = "unloading"
    if previous != "cleanup_failed":
        cameras = dict(getattr(coordinator, "entities", {}))
        coordinator.platform_detached = False
        coordinator.unload_decision = asyncio.Event()
        unload_ok = False
        try:
            unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
        finally:
            try:
                if not unload_ok:
                    remaining = getattr(coordinator, "entities", {})
                    removed = any(remaining.get(key) is not value for key, value in cameras.items())
                    if previous != "ready" or coordinator.platform_detached or removed:
                        # One platform can succeed while another declines. The
                        # old inventory is no longer a valid service target.
                        coordinator.entry_state = "partial_unload"
                        await _stop_workers(hass, entry, coordinator)
                    else:
                        coordinator.entry_state = "ready"
                        # Republish availability and any changes deferred while
                        # the platforms were deciding whether to unload.
                        coordinator.async_update_listeners()
                        if getattr(coordinator, "_resume_alerts", False) and not coordinator.recorder_mismatch:
                            await coordinator.async_start_alarm_stream()
            finally:
                coordinator.unload_decision.set()
        if not unload_ok:
            return False
    # A retry after platform unload only needs to drain outstanding workers.
    try:
        await _stop_workers(hass, entry, coordinator)
    except BaseException:
        coordinator.entry_state = "cleanup_failed"
        raise
    _remove_entry(hass, entry, coordinator)
    return True


def _remove_entry(hass, entry, coordinator):
    coordinator.entry_state = "unloaded"
    entries = hass.data.get(DOMAIN, {})
    if entries.get(entry.entry_id) is not coordinator:
        return
    del entries[entry.entry_id]

    if not hass.data.get(DOMAIN):
        for service_domain in SERVICE_DOMAINS:
            for service in (
                SERVICE_PTZ,
                SERVICE_GOTO_PRESET,
                SERVICE_FOCUS,
                SERVICE_IRIS,
                SERVICE_RETURN_HOME,
                SERVICE_ZOOM,
                SERVICE_SET_STREAM_MODE,
                SERVICE_SET_STREAM_PROFILE,
                SERVICE_PLAYBACK_SEEK,
                SERVICE_PLAYBACK_STOP,
                SERVICE_AUDIO_ENABLE,
                SERVICE_AUDIO_DISABLE,
                SERVICE_AUDIO_RECALIBRATE,
                SERVICE_AUDIO_CAPTURE_CLIP,
                SERVICE_AUDIO_ENABLE_CLASSIFIER,
                SERVICE_AUDIO_DISABLE_CLASSIFIER,
                SERVICE_AUDIO_SET_THRESHOLD,
                SERVICE_AUDIO_INGEST_SAMPLES,
                SERVICE_AUDIO_SENTINEL,
                SERVICE_AUDIO_START_STREAM,
                SERVICE_AUDIO_STOP_STREAM,
                SERVICE_AUDIO_APPLY_CALIBRATION,
                SERVICE_VIDEO_ENABLE,
                SERVICE_VIDEO_DISABLE,
                SERVICE_VIDEO_ENABLE_CLASSIFIER,
                SERVICE_VIDEO_DISABLE_CLASSIFIER,
                SERVICE_VIDEO_SET_THRESHOLD,
                SERVICE_VIDEO_START_MONITOR,
                SERVICE_VIDEO_STOP_MONITOR,
                SERVICE_VIDEO_ANALYZE_SNAPSHOT,
            ):
                if hass.services.has_service(service_domain, service):
                    hass.services.async_remove(service_domain, service)


def _create_parent_dvr_device(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: HikvisionCoordinator
) -> None:
    device_xml = coordinator.data.get("device_xml")
    dvr_serial = get_dvr_serial(coordinator, entry)
    device_registry = dr.async_get(hass)

    recorder = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, dvr_serial)},
        manufacturer=safe_find_text(device_xml, "manufacturer", "Hikvision") or "Hikvision",
        model=safe_find_text(device_xml, "model", "Hikvision NVR") or "Hikvision NVR",
        name=safe_find_text(device_xml, "deviceName", f"Hikvision NVR ({entry.data.get('host')})")
        or f"Hikvision NVR ({entry.data.get('host')})",
        serial_number=dvr_serial,
        sw_version=safe_find_text(device_xml, "firmwareVersion"),
    )
    coordinator.recorder_device_id = recorder.id


TRUSTED_DEFAULTS = {
    "ffmpeg_path": "ffmpeg",
    "model_source": "yolov8n.pt",
    "classifier_model_source": "https://tfhub.dev/google/yamnet/1",
}


async def _authorize(hass, call, entity):
    # Calls from HA's own automation engine may have no associated user.
    user_id = call.context.user_id
    if user_id is None:
        return
    user = await hass.auth.async_get_user(user_id)
    if not user or not user.is_active:
        raise Unauthorized
    if user.is_admin:
        return
    if (
        entity is None
        or not user.permissions.check_entity(entity.entity_id, POLICY_CONTROL)
        or call.service in {SERVICE_AUDIO_CAPTURE_CLIP, SERVICE_AUDIO_INGEST_SAMPLES}
        or set(call.data).intersection(
            {*TRUSTED_DEFAULTS, "runtime_backend", "runtime_preference", "classifier_backend"}
        )
    ):
        raise Unauthorized


def _check_entry(hass, key, coordinator, *, cleanup=False):
    state = getattr(coordinator, "entry_state", "ready")
    if hass.data.get(DOMAIN, {}).get(key) is not coordinator or (
        state != "ready" and not (cleanup and state in ("unloading", "partial_unload", "cleanup_failed"))
    ):
        raise ServiceValidationError("Recorder entry is not active")


async def _async_register_services(hass: HomeAssistant, service_domain: str) -> None:
    if hass.services.has_service(service_domain, SERVICE_PTZ):
        return

    async def _resolve_coordinator(call: ServiceCall) -> HikvisionCoordinator:
        entry_id = call.data.get("entry_id")
        channel = str(call.data["channel"])
        cleanup = call.service in {SERVICE_AUDIO_STOP_STREAM, SERVICE_VIDEO_STOP_MONITOR}
        matches = []
        for key, candidate in hass.data.get(DOMAIN, {}).items():
            if entry_id is not None and key != entry_id:
                continue
            retired = channel in getattr(candidate, "_retired_channels", ())
            if retired:
                # Never let cleanup fall through to a different recorder.
                if cleanup:
                    if entry_id is None:
                        raise ServiceValidationError("Specify the recorder entry_id for cleanup")
                    matches.append((key, candidate))
            elif any(str(cam.get("id")) == channel for cam in candidate.data.get("cameras", [])):
                matches.append((key, candidate))
        if len(matches) != 1:
            raise ServiceValidationError("Specify one valid entry_id and camera channel")
        key, coordinator = matches[0]
        _check_entry(hass, key, coordinator, cleanup=cleanup)
        entity = next(
            (item for item in getattr(coordinator, "entities", {}).values() if item._cam_id == channel), None
        )

        def current_target():
            return next((cam for cam in coordinator.data["cameras"] if str(cam["id"]) == channel), {})

        def cleanup_owner():
            if call.service == SERVICE_AUDIO_STOP_STREAM:
                return coordinator.audio.native_owner(channel)
            return coordinator.video.monitor_owner(channel)

        revision = current_target().get("identity_revision")
        owner = cleanup_owner() if cleanup else None
        await _authorize(hass, call, entity)
        _check_entry(hass, key, coordinator, cleanup=cleanup)
        current = current_target()
        if call.service == SERVICE_RETURN_HOME and call.data.get("identity_revision", revision) != revision:
            raise ServiceValidationError("Camera changed since the position was recorded")
        if cleanup and (
            owner is not cleanup_owner()
            or (current and revision != current.get("identity_revision"))
        ):
            raise ServiceValidationError("The original monitor or stream is no longer current")
        if not cleanup and (
            not current
            or revision != current.get("identity_revision")
            or channel in getattr(coordinator, "_retired_channels", ())
            or getattr(coordinator, "recorder_mismatch", False)
            or current.get("identity_uncertain")
        ):
            raise ServiceValidationError("Camera identity changed or could not be verified")
        approved = coordinator.entry.options
        for field, default in TRUSTED_DEFAULTS.items():
            if field in call.data and call.data[field] != (approved.get(field) or default):
                raise ServiceValidationError(f"Configure {field} in integration options first")
        return coordinator

    async def ptz_service(call: ServiceCall) -> None:
        coordinator = await _resolve_coordinator(call)
        await coordinator.ptz(
            call.data["channel"],
            call.data.get("pan", 0),
            call.data.get("tilt", 0),
            call.data.get("duration", 500),
            call.data.get("continuous", False),
            call.data.get("stop", False),
            call.data.get("speed", 50),
        )

    async def preset_service(call: ServiceCall) -> None:
        coordinator = await _resolve_coordinator(call)
        await coordinator.goto_preset(call.data["channel"], call.data["preset"])

    async def focus_service(call: ServiceCall) -> None:
        coordinator = await _resolve_coordinator(call)
        await coordinator.focus(
            call.data["channel"],
            call.data.get("direction", 1),
            call.data.get("speed", 60),
            call.data.get("duration", 500),
        )

    async def iris_service(call: ServiceCall) -> None:
        coordinator = await _resolve_coordinator(call)
        await coordinator.iris(
            call.data["channel"],
            call.data.get("direction", 1),
            call.data.get("speed", 60),
            call.data.get("duration", 500),
        )

    async def zoom_service(call: ServiceCall) -> None:
        coordinator = await _resolve_coordinator(call)
        await coordinator.zoom(
            call.data["channel"],
            call.data.get("direction", 1),
            call.data.get("speed", 50),
            call.data.get("duration", 500),
        )

    async def return_home_service(call: ServiceCall) -> None:
        coordinator = await _resolve_coordinator(call)
        await coordinator.return_to_center(
            call.data["channel"],
            call.data.get("state", {}),
            call.data.get("speed", 50),
            call.data.get("duration", 350),
            call.data.get("step_delay", 150),
        )

    async def audio_enable_service(call: ServiceCall) -> None:
        coordinator = await _resolve_coordinator(call)
        channel = str(call.data["channel"])
        coordinator.audio.set_enabled(channel, True)
        coordinator._push_debug_event(
            category="audio",
            event="audio_enabled",
            message=f"Audio analytics enabled for camera {channel}",
            camera_id=channel,
        )
        coordinator.async_update_listeners()

    async def audio_disable_service(call: ServiceCall) -> None:
        coordinator = await _resolve_coordinator(call)
        channel = str(call.data["channel"])
        if getattr(coordinator, "sentinel", None):
            coordinator.sentinel.pause(channel)
        coordinator.audio.set_enabled(channel, False)
        coordinator._push_debug_event(
            category="audio",
            event="audio_disabled",
            message=f"Audio analytics disabled for camera {channel}",
            camera_id=channel,
        )
        coordinator.async_update_listeners()

    async def audio_recalibrate_service(call: ServiceCall) -> None:
        coordinator = await _resolve_coordinator(call)
        channel = str(call.data["channel"])
        coordinator.audio.recalibrate(channel)
        coordinator._push_debug_event(
            category="audio",
            event="audio_recalibrated",
            message=f"Audio baseline recalibrated for camera {channel}",
            camera_id=channel,
        )
        coordinator.async_update_listeners()

    async def audio_enable_classifier_service(call: ServiceCall) -> None:
        coordinator = await _resolve_coordinator(call)
        channel = str(call.data["channel"])
        coordinator.audio.set_classifier_enabled(channel, True)
        coordinator._push_debug_event(
            category="audio",
            event="audio_classifier_enabled",
            message=f"Audio classifier enabled for camera {channel}",
            camera_id=channel,
        )
        coordinator.async_update_listeners()

    async def audio_disable_classifier_service(call: ServiceCall) -> None:
        coordinator = await _resolve_coordinator(call)
        channel = str(call.data["channel"])
        if getattr(coordinator, "sentinel", None):
            coordinator.sentinel.pause(channel)
        coordinator.audio.set_classifier_enabled(channel, False)
        coordinator._push_debug_event(
            category="audio",
            event="audio_classifier_disabled",
            message=f"Audio classifier disabled for camera {channel}",
            camera_id=channel,
        )
        coordinator.async_update_listeners()

    async def audio_capture_clip_service(call: ServiceCall) -> dict:
        coordinator = await _resolve_coordinator(call)
        channel = call.data["channel"]
        clip = coordinator.audio.get_clip(channel)
        count = sum(map(len, clip))
        rate = coordinator.audio.get_classifier_sample_rate(channel)
        return {
            "channel": channel,
            "frames": len(clip),
            "samples": count,
            "sample_rate": rate,
            "seconds": count / rate,
        }

    async def audio_set_threshold_service(call: ServiceCall) -> None:
        coordinator = await _resolve_coordinator(call)
        channel = str(call.data["channel"])
        coordinator.audio.set_thresholds(
            channel,
            abnormal_multiplier=call.data.get("abnormal_multiplier"),
            silence_threshold=call.data.get("silence_threshold"),
            clipping_threshold=call.data.get("clipping_threshold"),
            voice_threshold=call.data.get("voice_threshold"),
            classifier_threshold=call.data.get("classifier_threshold"),
            classifier_backend=call.data.get("classifier_backend"),
            classifier_model_source=call.data.get("classifier_model_source"),
        )
        coordinator._push_debug_event(
            category="audio",
            event="audio_thresholds_updated",
            message=f"Audio thresholds updated for camera {channel}",
            camera_id=channel,
            context={key: value for key, value in call.data.items() if key not in {"entry_id"}},
        )
        coordinator.async_update_listeners()

    async def audio_ingest_samples_service(call: ServiceCall) -> None:
        coordinator = await _resolve_coordinator(call)
        channel = str(call.data["channel"])
        samples = call.data["samples"]
        fmt = call.data["sample_format"]
        if fmt == "auto":
            fmt = "pcm16" if all(type(v) is int for v in samples) else "normalized"
        if fmt == "normalized":
            if any(abs(v) > 1 for v in samples):
                raise ServiceValidationError("Normalized samples must be between -1 and 1")
            samples = [float(v) for v in samples]
        else:
            low, high = (-32768, 32767) if fmt == "pcm16" else (0, 255)
            if any(type(v) is not int or not low <= v <= high for v in samples):
                raise ServiceValidationError("Invalid integer samples for specified format")
            if fmt == "uint8":
                samples = [(v - 128) / 128 for v in samples]
        if not (coordinator.audio.get_state(channel) or {}).get("enabled"):
            coordinator.audio.set_enabled(channel, True)
        await coordinator.async_ingest_audio_samples(channel, samples, classify_once=call.data["classifier"])

    async def audio_sentinel_service(call: ServiceCall) -> None:
        # Recorder-wide capture requires an administrator or an HA automation.
        await _authorize(hass, call, None)
        entries = hass.data.get(DOMAIN, {})
        key = call.data.get("entry_id")
        if key is None and len(entries) == 1:
            key = next(iter(entries))
        if key not in entries:
            raise ServiceValidationError("Specify one valid recorder entry_id")
        coordinator = entries[key]
        sentinel = coordinator.sentinel
        async with sentinel.lock:
            _check_entry(hass, key, coordinator)
            enabled = call.data.get("enabled")
            entry = coordinator.entry
            options = dict(entry.options)
            sounds = call.data.get("sounds")
            changes = call.data.get("sound_profiles")
            if changes is not None:
                if not changes or enabled is not None or "channels" in call.data or sounds is not None:
                    raise ServiceValidationError("Save sound profiles separately from recorder settings")
                profiles = dict(options.get(PROFILES_OPTION, {}))
                available = {str(cam["id"]) for cam in coordinator.data.get("cameras", [])
                             if not cam.get("identity_uncertain")}
                for channel, profile in changes.items():
                    if channel not in available or getattr(coordinator, "recorder_mismatch", False):
                        raise ServiceValidationError("Choose a verified camera on this recorder")
                    if profile == "inherit":
                        profiles.pop(channel, None)
                        continue
                    labels = sorted(set(profile["sounds"]))
                    thresholds = profile.get("thresholds", {})
                    if not labels or not set(labels) <= SOUNDS.keys() or not thresholds.keys() <= set(labels):
                        raise ServiceValidationError("Select supported sounds and matching thresholds")
                    profiles[channel] = {"sounds": labels, "thresholds": dict(thresholds)}
                if profiles:
                    options[PROFILES_OPTION] = profiles
                else:
                    options.pop(PROFILES_OPTION, None)
                hass.config_entries.async_update_entry(entry, options=options)
                sentinel.select_sounds(sentinel.sounds, profiles)
                return
            if enabled is None and (sounds is None or "channels" in call.data):
                raise ServiceValidationError("Specify enabled when changing camera monitoring")
            if enabled is not None:
                options[SENTINEL_OPTION] = enabled
            if sounds is not None:
                if sounds == "default":
                    options.pop(SOUNDS_OPTION, None)
                    sounds = DEFAULT_SOUNDS
                elif not sounds or not set(sounds) <= SOUNDS.keys():
                    raise ServiceValidationError("Choose at least one supported Sentinel sound")
                else:
                    options[SOUNDS_OPTION] = sorted(set(sounds))
            selection = call.data.get("channels")
            if selection is not None:
                if selection != "all":
                    available = {str(cam["id"]) for cam in coordinator.data.get("cameras", [])}
                    selection = sorted({str(channel) for channel in selection})
                    if not selection or not set(selection) <= available:
                        raise ServiceValidationError("Choose at least one valid channel on this recorder")
                options[CHANNELS_OPTION] = selection
            hass.config_entries.async_update_entry(entry, options=options)
            if sounds is not None:
                sentinel.select_sounds(sounds)
            if enabled is False:
                await sentinel.stop()
            if selection is not None:
                await sentinel.select_channels(selection)
            if enabled:
                sentinel.start()

    async def audio_start_stream_service(call: ServiceCall) -> None:
        coordinator = await _resolve_coordinator(call)
        channel = str(call.data["channel"])
        sentinel = getattr(coordinator, "sentinel", None)
        if sentinel and sentinel.enabled and sentinel.includes(channel) and channel not in sentinel.paused:
            raise ServiceValidationError("Stop Audio Sentinel before changing an active channel's audio stream")
        await coordinator.async_start_native_audio_stream(
            channel,
            profile=call.data.get("profile", "active"),
            ffmpeg_path=coordinator.entry.options.get("ffmpeg_path") or "ffmpeg",
            sample_rate=call.data.get("sample_rate", 16000),
            chunk_size=call.data.get("chunk_size", 3200),
            enable_classifier=call.data.get("classifier", True),
        )

    async def audio_stop_stream_service(call: ServiceCall) -> None:
        coordinator = await _resolve_coordinator(call)
        if getattr(coordinator, "sentinel", None):
            coordinator.sentinel.pause(str(call.data["channel"]))
        await coordinator.async_stop_native_audio_stream(str(call.data["channel"]))

    async def audio_apply_calibration_service(call: ServiceCall) -> None:
        coordinator = await _resolve_coordinator(call)
        channel = str(call.data["channel"])
        preset = str(call.data.get("preset", "balanced")).lower()
        presets = {
            "quiet": {
                "abnormal_multiplier": 1.9,
                "silence_threshold": 0.012,
                "voice_threshold": 0.025,
                "classifier_threshold": 0.62,
                "cooldown_seconds": 6.0,
            },
            "balanced": {
                "abnormal_multiplier": 2.5,
                "silence_threshold": 0.02,
                "voice_threshold": 0.04,
                "classifier_threshold": 0.7,
                "cooldown_seconds": 8.0,
            },
            "noisy": {
                "abnormal_multiplier": 3.1,
                "silence_threshold": 0.04,
                "voice_threshold": 0.06,
                "classifier_threshold": 0.82,
                "cooldown_seconds": 12.0,
            },
        }
        coordinator.audio.set_thresholds(channel, **presets.get(preset, presets["balanced"]))
        state = coordinator.audio.get_state(channel)
        if state is not None:
            state["calibration_profile"] = preset if preset in presets else "balanced"
        coordinator._push_debug_event(
            category="audio",
            event="audio_calibration_applied",
            message=f"Audio calibration preset applied for camera {channel}",
            camera_id=channel,
            context={"preset": preset if preset in presets else "balanced"},
        )
        coordinator.async_update_listeners()

    async def video_enable_service(call: ServiceCall) -> None:
        coordinator = await _resolve_coordinator(call)
        channel = str(call.data["channel"])
        coordinator.video.ensure_camera(channel)
        coordinator.video.set_enabled(channel, True)
        coordinator._push_debug_event(
            category="video_ai",
            event="video_enabled",
            message=f"Video sentinel enabled for camera {channel}",
            camera_id=channel,
        )
        coordinator.async_update_listeners()

    async def video_disable_service(call: ServiceCall) -> None:
        coordinator = await _resolve_coordinator(call)
        channel = str(call.data["channel"])
        coordinator.video.ensure_camera(channel)
        coordinator.video.set_enabled(channel, False)
        await coordinator.async_stop_video_monitor(channel)
        coordinator._push_debug_event(
            category="video_ai",
            event="video_disabled",
            message=f"Video sentinel disabled for camera {channel}",
            camera_id=channel,
        )
        coordinator.async_update_listeners()

    async def video_enable_classifier_service(call: ServiceCall) -> None:
        coordinator = await _resolve_coordinator(call)
        channel = str(call.data["channel"])
        coordinator.video.ensure_camera(channel)
        coordinator.video.set_classifier_enabled(channel, True)
        coordinator._push_debug_event(
            category="video_ai",
            event="video_classifier_enabled",
            message=f"Video classifier enabled for camera {channel}",
            camera_id=channel,
        )
        coordinator.async_update_listeners()

    async def video_disable_classifier_service(call: ServiceCall) -> None:
        coordinator = await _resolve_coordinator(call)
        channel = str(call.data["channel"])
        coordinator.video.ensure_camera(channel)
        coordinator.video.set_classifier_enabled(channel, False)
        coordinator._push_debug_event(
            category="video_ai",
            event="video_classifier_disabled",
            message=f"Video classifier disabled for camera {channel}",
            camera_id=channel,
        )
        coordinator.async_update_listeners()

    async def video_set_threshold_service(call: ServiceCall) -> None:
        coordinator = await _resolve_coordinator(call)
        channel = str(call.data["channel"])
        coordinator.video.ensure_camera(channel)
        coordinator.video.set_options(
            channel,
            object_threshold=call.data.get("object_threshold"),
            frame_interval_seconds=call.data.get("frame_interval_seconds"),
            idle_interval_seconds=call.data.get("idle_interval_seconds"),
            cooldown_seconds=call.data.get("cooldown_seconds"),
            motion_gated=call.data.get("motion_gated"),
            image_size=call.data.get("image_size"),
            max_detections=call.data.get("max_detections"),
            runtime_backend=call.data.get("runtime_backend"),
            runtime_preference=call.data.get("runtime_preference"),
            model_source=call.data.get("model_source"),
            target_labels=call.data.get("target_labels"),
        )
        coordinator._push_debug_event(
            category="video_ai",
            event="video_thresholds_updated",
            message=f"Video sentinel options updated for camera {channel}",
            camera_id=channel,
            context={key: value for key, value in call.data.items() if key not in {"entry_id"}},
        )
        coordinator.async_update_listeners()

    async def video_start_monitor_service(call: ServiceCall) -> None:
        coordinator = await _resolve_coordinator(call)
        channel = str(call.data["channel"])
        options = {key: value for key, value in call.data.items() if key not in {"channel", "entry_id"}}
        if "classifier" in options:
            options["classifier_enabled"] = options.pop("classifier")
        await coordinator.async_start_video_monitor(channel, **options)
        coordinator._push_debug_event(
            category="video_ai",
            event="video_monitor_started",
            message=f"Video monitor started for camera {channel}",
            camera_id=channel,
            context={key: value for key, value in call.data.items() if key not in {"entry_id"}},
        )
        coordinator.async_update_listeners()

    async def video_stop_monitor_service(call: ServiceCall) -> None:
        coordinator = await _resolve_coordinator(call)
        channel = str(call.data["channel"])
        await coordinator.async_stop_video_monitor(channel)
        coordinator._push_debug_event(
            category="video_ai",
            event="video_monitor_stopped",
            message=f"Video monitor stopped for camera {channel}",
            camera_id=channel,
        )
        coordinator.async_update_listeners()

    async def video_analyze_snapshot_service(call: ServiceCall) -> None:
        coordinator = await _resolve_coordinator(call)
        channel = str(call.data["channel"])
        coordinator.video.ensure_camera(channel)
        coordinator.video.set_enabled(channel, True)
        coordinator.video.set_classifier_enabled(channel, call.data.get("classifier", True))
        if not call.data.get("classifier", True):
            coordinator.async_update_listeners()
            return
        state = coordinator.video.get_state(channel)
        generation = coordinator.video.begin_snapshot(channel)
        try:
            image_bytes = await coordinator.snapshot_image(channel)
        except Exception:
            if coordinator.video.get_state(channel) is state and generation == state["generation"]:
                coordinator.video.update_runtime_state(channel, status="error", error="snapshot_unavailable")
                coordinator.async_update_listeners()
            raise
        if coordinator.video.get_state(channel) is not state or generation != state["generation"]:
            return
        await coordinator.async_analyze_video_snapshot(
            channel,
            image_bytes,
            motion_active=call.data.get("motion_active"),
            source="service_snapshot",
        )

    hass.services.async_register(
        service_domain,
        SERVICE_AUDIO_SENTINEL,
        audio_sentinel_service,
        schema=vol.Schema({
            vol.Optional("entry_id"): cv.string, vol.Optional("enabled"): cv.boolean,
            vol.Optional("channels"): vol.Any("all", [vol.Any(str, int)]),
            vol.Optional("sounds"): vol.Any("default", [str]),
            vol.Optional("sound_profiles"): {
                str: vol.Any("inherit", {
                    vol.Required("sounds"): [str],
                    vol.Optional("thresholds"): {str: _sound_threshold},
                }),
            },
        }),
    )
    hass.services.async_register(
        service_domain,
        SERVICE_AUDIO_START_STREAM,
        audio_start_stream_service,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Optional("profile", default="active"): vol.In(["active", "sub", "main"]),
                vol.Optional("ffmpeg_path"): cv.string,
                vol.Optional("sample_rate", default=16000): vol.All(
                    vol.Coerce(int), vol.Range(min=4000, max=48000)
                ),
                vol.Optional("chunk_size", default=3200): vol.All(
                    vol.Coerce(int), vol.Range(min=512, max=32768)
                ),
                vol.Optional("classifier", default=True): cv.boolean,
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )
    hass.services.async_register(
        service_domain,
        SERVICE_AUDIO_STOP_STREAM,
        audio_stop_stream_service,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )
    hass.services.async_register(
        service_domain,
        SERVICE_AUDIO_APPLY_CALIBRATION,
        audio_apply_calibration_service,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Optional("preset", default="balanced"): cv.string,
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )

    hass.services.async_register(
        service_domain,
        SERVICE_VIDEO_ENABLE,
        video_enable_service,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )
    hass.services.async_register(
        service_domain,
        SERVICE_VIDEO_DISABLE,
        video_disable_service,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )
    hass.services.async_register(
        service_domain,
        SERVICE_VIDEO_ENABLE_CLASSIFIER,
        video_enable_classifier_service,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )
    hass.services.async_register(
        service_domain,
        SERVICE_VIDEO_DISABLE_CLASSIFIER,
        video_disable_classifier_service,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )
    hass.services.async_register(
        service_domain,
        SERVICE_VIDEO_SET_THRESHOLD,
        video_set_threshold_service,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Optional("object_threshold"): vol.All(_finite_float, vol.Range(min=0, max=1)),
                vol.Optional("frame_interval_seconds"): vol.All(_finite_float, vol.Range(min=1)),
                vol.Optional("idle_interval_seconds"): vol.All(_finite_float, vol.Range(min=1)),
                vol.Optional("cooldown_seconds"): vol.All(_finite_float, vol.Range(min=0)),
                vol.Optional("motion_gated"): cv.boolean,
                vol.Optional("image_size"): vol.All(vol.Coerce(int), vol.Range(min=32, max=2048)),
                vol.Optional("max_detections"): vol.All(vol.Coerce(int), vol.Range(min=1, max=100)),
                vol.Optional("runtime_backend"): vol.In(["ultralytics"]),
                vol.Optional("runtime_preference"): cv.string,
                vol.Optional("model_source"): cv.string,
                vol.Optional("target_labels"): vol.All(cv.ensure_list, [cv.string]),
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )
    hass.services.async_register(
        service_domain,
        SERVICE_VIDEO_START_MONITOR,
        video_start_monitor_service,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Optional("classifier"): cv.boolean,
                vol.Optional("runtime_backend"): vol.In(["ultralytics"]),
                vol.Optional("runtime_preference"): cv.string,
                vol.Optional("model_source"): cv.string,
                vol.Optional("object_threshold"): vol.All(_finite_float, vol.Range(min=0, max=1)),
                vol.Optional("frame_interval_seconds"): vol.All(_finite_float, vol.Range(min=1)),
                vol.Optional("idle_interval_seconds"): vol.All(_finite_float, vol.Range(min=1)),
                vol.Optional("cooldown_seconds"): vol.All(_finite_float, vol.Range(min=0)),
                vol.Optional("motion_gated"): cv.boolean,
                vol.Optional("image_size"): vol.All(vol.Coerce(int), vol.Range(min=32, max=2048)),
                vol.Optional("max_detections"): vol.All(vol.Coerce(int), vol.Range(min=1, max=100)),
                vol.Optional("target_labels"): vol.All(cv.ensure_list, [cv.string]),
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )
    hass.services.async_register(
        service_domain,
        SERVICE_VIDEO_STOP_MONITOR,
        video_stop_monitor_service,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )
    hass.services.async_register(
        service_domain,
        SERVICE_VIDEO_ANALYZE_SNAPSHOT,
        video_analyze_snapshot_service,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Optional("classifier", default=True): cv.boolean,
                vol.Optional("motion_active"): cv.boolean,
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )

    hass.services.async_register(
        service_domain,
        SERVICE_PTZ,
        ptz_service,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Optional("pan", default=0): vol.Coerce(int),
                vol.Optional("tilt", default=0): vol.Coerce(int),
                vol.Optional("speed", default=50): vol.Coerce(int),
                vol.Optional("duration", default=500): vol.All(vol.Coerce(int), vol.Range(min=1, max=5000)),
                vol.Optional("continuous", default=False): vol.All(cv.boolean, vol.In([False])),
                vol.Optional("stop", default=False): vol.All(cv.boolean, vol.In([False])),
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )
    hass.services.async_register(
        service_domain,
        SERVICE_GOTO_PRESET,
        preset_service,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Required("preset"): vol.Coerce(int),
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )
    hass.services.async_register(
        service_domain,
        SERVICE_FOCUS,
        focus_service,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Optional("direction", default=1): vol.Coerce(int),
                vol.Optional("speed", default=60): vol.Coerce(int),
                vol.Optional("duration", default=500): vol.All(vol.Coerce(int), vol.Range(min=1, max=5000)),
                vol.Optional("continuous", default=False): vol.All(cv.boolean, vol.In([False])),
                vol.Optional("stop", default=False): vol.All(cv.boolean, vol.In([False])),
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )
    hass.services.async_register(
        service_domain,
        SERVICE_IRIS,
        iris_service,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Optional("direction", default=1): vol.Coerce(int),
                vol.Optional("speed", default=60): vol.Coerce(int),
                vol.Optional("duration", default=500): vol.All(vol.Coerce(int), vol.Range(min=1, max=5000)),
                vol.Optional("continuous", default=False): vol.All(cv.boolean, vol.In([False])),
                vol.Optional("stop", default=False): vol.All(cv.boolean, vol.In([False])),
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )
    hass.services.async_register(
        service_domain,
        SERVICE_ZOOM,
        zoom_service,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Optional("direction", default=1): vol.Coerce(int),
                vol.Optional("speed", default=50): vol.Coerce(int),
                vol.Optional("duration", default=500): vol.All(vol.Coerce(int), vol.Range(min=1, max=5000)),
                vol.Optional("continuous", default=False): vol.All(cv.boolean, vol.In([False])),
                vol.Optional("stop", default=False): vol.All(cv.boolean, vol.In([False])),
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )
    hass.services.async_register(
        service_domain,
        SERVICE_RETURN_HOME,
        return_home_service,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Optional("identity_revision"): cv.string,
                vol.Required("state"): {
                    vol.Optional(axis): vol.All(vol.Coerce(int), vol.Range(min=-100, max=100))
                    for axis in ("pan", "tilt", "zoom")
                },
                vol.Optional("speed", default=50): vol.Coerce(int),
                vol.Optional("duration", default=350): vol.All(vol.Coerce(int), vol.Range(min=1, max=5000)),
                vol.Optional("step_delay", default=150): vol.All(
                    vol.Coerce(int), vol.Range(min=50, max=5000)
                ),
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )
    hass.services.async_register(
        service_domain,
        SERVICE_AUDIO_ENABLE,
        audio_enable_service,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )
    hass.services.async_register(
        service_domain,
        SERVICE_AUDIO_DISABLE,
        audio_disable_service,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )
    hass.services.async_register(
        service_domain,
        SERVICE_AUDIO_RECALIBRATE,
        audio_recalibrate_service,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )
    hass.services.async_register(
        service_domain,
        SERVICE_AUDIO_CAPTURE_CLIP,
        audio_capture_clip_service,
        supports_response=SupportsResponse.OPTIONAL,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )
    hass.services.async_register(
        service_domain,
        SERVICE_AUDIO_ENABLE_CLASSIFIER,
        audio_enable_classifier_service,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )
    hass.services.async_register(
        service_domain,
        SERVICE_AUDIO_DISABLE_CLASSIFIER,
        audio_disable_classifier_service,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )
    hass.services.async_register(
        service_domain,
        SERVICE_AUDIO_SET_THRESHOLD,
        audio_set_threshold_service,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Optional("abnormal_multiplier"): vol.All(_finite_float, vol.Range(min=0, max=100)),
                vol.Optional("silence_threshold"): vol.All(_finite_float, vol.Range(min=0, max=1)),
                vol.Optional("clipping_threshold"): vol.All(_finite_float, vol.Range(min=0, max=1)),
                vol.Optional("voice_threshold"): vol.All(_finite_float, vol.Range(min=0, max=1)),
                vol.Optional("classifier_threshold"): vol.All(_finite_float, vol.Range(min=0, max=1)),
                vol.Optional("classifier_backend"): vol.In(["yamnet", "heuristic"]),
                vol.Optional("classifier_model_source"): cv.string,
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )

    hass.services.async_register(
        service_domain,
        SERVICE_AUDIO_INGEST_SAMPLES,
        audio_ingest_samples_service,
        schema=vol.Schema(
            {
                vol.Required("channel"): cv.string,
                vol.Required("samples"): vol.All(vol.Length(min=1, max=65536), [_sample]),
                vol.Optional("sample_format", default="auto"): vol.In(
                    ["auto", "normalized", "pcm16", "uint8"]
                ),
                vol.Optional("classifier", default=False): cv.boolean,
                vol.Optional("entry_id"): cv.string,
            }
        ),
    )


async def _register_stream_service(hass: HomeAssistant, service_domain: str) -> None:
    if hass.services.has_service(service_domain, SERVICE_SET_STREAM_MODE):
        return

    async def resolve(call):
        identifier = call.data["entity_id"]
        for key, coordinator in hass.data.get(DOMAIN, {}).items():
            entity = getattr(coordinator, "entities", {}).get(identifier)
            if entity is None:
                continue
            _check_entry(hass, key, coordinator)
            target = coordinator.media_camera(entity._cam_id)
            if target:
                revision = target["identity_revision"]
                await _authorize(hass, call, entity)
                _check_entry(hass, key, coordinator)
                if coordinator.media_camera(entity._cam_id).get("identity_revision") != revision:
                    raise ServiceValidationError("Camera changed while authorizing this request")
                return coordinator, entity
        raise ServiceValidationError("Unknown Hikvision camera entity")

    async def set_stream_mode(call: ServiceCall) -> None:
        coordinator, entity = await resolve(call)
        await coordinator.async_set_stream_mode(entity._cam_id, call.data["mode"])

    async def set_stream_profile(call: ServiceCall) -> None:
        coordinator, entity = await resolve(call)
        await coordinator.async_set_stream_profile(entity._cam_id, call.data["profile"])

    hass.services.async_register(
        service_domain,
        SERVICE_SET_STREAM_MODE,
        set_stream_mode,
        schema=vol.Schema(
            {
                vol.Required("entity_id"): cv.entity_id,
                vol.Required("mode"): vol.In(["rtsp", "rtsp_direct", "webrtc", "webrtc_direct", "snapshot"]),
            }
        ),
    )
    hass.services.async_register(
        service_domain,
        SERVICE_SET_STREAM_PROFILE,
        set_stream_profile,
        schema=vol.Schema(
            {vol.Required("entity_id"): cv.entity_id, vol.Required("profile"): vol.In(["main", "sub"])}
        ),
    )

    async def playback_seek(call: ServiceCall) -> None:
        coordinator, entity = await resolve(call)
        timestamp = call.data["timestamp"]
        generation = entity.begin_seek()
        result = await coordinator.search_playback_uri(entity._cam_id, timestamp)
        if not entity.seek_is_current(generation) or not coordinator.get_camera(entity._cam_id):
            return
        uri = result.get("playback_uri")
        await entity.start_playback(
            uri,
            requested_time=timestamp,
            error=None if uri else "No recording found for requested time",
            clip_start_time=result.get("playback_clip_start_time"),
            clip_end_time=result.get("playback_clip_end_time"),
        )

    hass.services.async_register(
        service_domain,
        SERVICE_PLAYBACK_SEEK,
        playback_seek,
        schema=vol.Schema(
            {
                vol.Required("entity_id"): cv.entity_id,
                vol.Required("timestamp"): cv.string,
            }
        ),
    )

    async def playback_stop(call: ServiceCall) -> None:
        coordinator, entity = await resolve(call)
        await entity.stop_playback()
        await coordinator.async_playback_stop(entity._cam_id)

    hass.services.async_register(
        service_domain,
        SERVICE_PLAYBACK_STOP,
        playback_stop,
        schema=vol.Schema(
            {
                vol.Required("entity_id"): cv.entity_id,
            }
        ),
    )
