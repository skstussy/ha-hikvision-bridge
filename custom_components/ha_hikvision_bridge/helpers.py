from __future__ import annotations

import asyncio
import logging
import xml.etree.ElementTree as ET
from collections import Counter
from ipaddress import ip_address
from typing import Any

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo

from .const import (
    DEFAULT_STREAM_PROFILE,
    DOMAIN,
    STREAM_PROFILE_MAIN,
    STREAM_PROFILE_OPTIONS,
    STREAM_PROFILE_SUB,
)

HK_NS = "http://www.hikvision.com/ver20/XMLSchema"
_LOGGER = logging.getLogger(__name__)


async def async_finish_cleanup(*operations):
    """Wait for independent cleanup operations even when one fails."""
    if not operations:
        return
    results = await asyncio.gather(*operations, return_exceptions=True)
    failures = [result for result in results if isinstance(result, BaseException)]
    if failures:
        for error in failures[1:]:
            _LOGGER.warning("Additional cleanup failure (%s)", type(error).__name__)
        raise failures[0]


def _local_name(tag: str | None) -> str:
    raw = str(tag or "")
    if "}" in raw:
        raw = raw.rsplit("}", 1)[-1]
    if ":" in raw:
        raw = raw.rsplit(":", 1)[-1]
    return raw


def _iter_elements_by_local_name(xml_obj: Any, *names: str):
    if xml_obj is None:
        return
    wanted = {str(name) for name in names if str(name)}
    if not wanted:
        return
    for elem in xml_obj.iter():
        if _local_name(getattr(elem, "tag", None)) in wanted:
            yield elem


def safe_find_text(
    xml_obj: Any,
    tag: str,
    default: str | None = None,
    namespace: dict[str, str] | None = None,
) -> str | None:
    if isinstance(default, dict) and namespace is None:
        namespace = default
        default = None

    if xml_obj is None:
        return default

    local_tag = _local_name(tag)
    search_paths: list[tuple[str, dict[str, str] | None]] = []

    if namespace and ":" in str(tag):
        search_paths.append((f".//{tag}", namespace))
    if str(tag):
        search_paths.append((f".//{tag}", namespace))
    if local_tag:
        search_paths.append((f".//{{{HK_NS}}}{local_tag}", None))
        search_paths.append((f".//{local_tag}", None))

    seen: set[tuple[str, tuple[tuple[str, str], ...] | None]] = set()
    for path, ns in search_paths:
        ns_key = tuple(sorted((ns or {}).items())) or None
        cache_key = (path, ns_key)
        if cache_key in seen:
            continue
        seen.add(cache_key)
        try:
            value = xml_obj.findtext(path, default=None, namespaces=ns)
        except TypeError:
            try:
                value = xml_obj.findtext(path, namespaces=ns)
            except Exception:
                value = None
        except Exception:
            value = None
        if value is not None:
            value = value.strip()
            if value:
                return value

    for elem in xml_obj.iter():
        if _local_name(getattr(elem, "tag", None)) != local_tag:
            continue
        value = getattr(elem, "text", None)
        if value is None:
            continue
        value = value.strip()
        if value:
            return value

    return default


def registered_recorder_serial(devices, entry):
    """Use only the parent recorder identifier, never a channel or a host fallback."""
    serials = {
        device.serial_number
        for device in devices
        if device.serial_number
        and not device.via_device_id
        and device.serial_number != entry.data.get("host")
        and (DOMAIN, device.serial_number) in device.identifiers
    }
    if len(serials) > 1:
        raise ValueError("Multiple registered recorder identities")
    return next(iter(serials), None)


def get_dvr_serial(coordinator, entry) -> str:
    serial = safe_find_text(coordinator.data.get("device_xml"), "serialNumber")
    return serial or entry.data.get("host", "unknown_dvr")


def build_camera_device_info(
    dvr_serial: str, cam: dict[str, Any], recorder_device_id: str | None
) -> DeviceInfo:
    """Link to the registered recorder without changing channel identifiers."""
    cam_id = str(cam.get("id", "unknown"))
    info = {
        "identifiers": {(DOMAIN, f"{dvr_serial}_cam_{cam_id}")},
        "name": cam.get("name") or f"Camera {cam_id}",
        "manufacturer": "Hikvision",
        "model": cam.get("model") or None,
        "sw_version": cam.get("firmware_version") or None,
        "serial_number": cam.get("serial_number") or f"channel_{cam_id}",
    }
    # Core 2026.8 added via_device_id to the TypedDict. Newer Core uses
    # a dataclass and can reject via_device when processing a batch.
    fields = getattr(DeviceInfo, "__annotations__", {})
    if "via_device" in fields and "via_device_id" not in fields:
        info["via_device"] = (DOMAIN, dvr_serial)
    elif recorder_device_id:
        info["via_device_id"] = recorder_device_id
    return DeviceInfo(**info)


def _quote_credentials(username: str, password: str) -> tuple[str, str]:
    from urllib.parse import quote

    user = quote(username or "", safe="")
    pw = quote(password or "", safe="")
    return user, pw


def url_host(host: str) -> str:
    """Format a bare or already bracketed IPv6 literal for a URL authority."""
    host = host.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if ":" in host:
        try:
            host = str(ip_address(host))
        except ValueError:
            pass  # Let the HTTP client reject a malformed literal.
        return f"[{host}]"
    return host


def build_rtsp_url(username: str, password: str, host: str, stream_id: str | int, port: int = 554) -> str:
    user, pw = _quote_credentials(username, password)
    return f"rtsp://{user}:{pw}@{url_host(host)}:{port}/ISAPI/Streaming/Channels/{stream_id}"


def build_rtsp_direct_url(
    username: str, password: str, host: str, stream_id: str | int, port: int = 554
) -> str:
    user, pw = _quote_credentials(username, password)
    path = f"rtsp://{user}:{pw}@{url_host(host)}:{port}/Streaming/Channels/{stream_id}"
    return path if stream_id == "001" else f"{path}/?transportmode=unicast"


def inject_rtsp_credentials(
    rtsp_uri: str | None, username: str, password: str, default_port: int = 554
) -> str | None:
    if not rtsp_uri:
        return rtsp_uri

    from urllib.parse import urlsplit, urlunsplit

    try:
        parts = urlsplit(rtsp_uri)
    except Exception:
        return rtsp_uri

    if parts.scheme.lower() not in {"rtsp", "rtsps"}:
        return rtsp_uri

    hostname = parts.hostname or ""
    if not hostname:
        return rtsp_uri

    port = parts.port or default_port
    user, pw = _quote_credentials(username, password)

    auth = f"{user}:{pw}@" if user or pw else ""
    host = url_host(hostname)
    netloc = f"{auth}{host}:{port}" if port else f"{auth}{host}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def coerce_bool(value: Any, default: bool | None = False) -> bool | None:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on", "enabled", "online"}:
        return True
    if normalized in {"0", "false", "no", "off", "disabled", "offline"}:
        return False
    return default


def classify_stream_profile(stream_id: str | int | None) -> str:
    sid = str(stream_id or "")
    if sid.endswith("02"):
        return STREAM_PROFILE_SUB
    return STREAM_PROFILE_MAIN


def normalize_stream_profile(profile: str | None) -> str:
    value = str(profile or DEFAULT_STREAM_PROFILE).strip().lower()
    return value if value in STREAM_PROFILE_OPTIONS else DEFAULT_STREAM_PROFILE


def _camera_address(channel: ET.Element) -> str | None:
    # A source port or descriptor is not evidence of a device address.
    for tag in ("ipAddress", "ipAddressV4", "ipAddressV6"):
        value = safe_find_text(channel, tag)
        if value:
            try:
                return str(ip_address(value))
            except ValueError:
                continue
    return None


def parse_input_proxy_channels(xml_obj: ET.Element | None) -> list[dict[str, Any]]:
    channels: list[dict[str, Any]] = []
    if xml_obj is None:
        return channels

    # Keep only unambiguous, single-camera proxy addresses. A shared ID is
    # unsafe even if the other input has multiple outputs or is offline.
    proxies = Counter((e.text or "").strip() for e in _iter_elements_by_local_name(xml_obj, "twoWayAudioChannelID"))
    for channel in _iter_elements_by_local_name(xml_obj, "InputProxyChannel"):
        cam_id = safe_find_text(channel, "id")
        if not cam_id:
            continue
        links = [(e.text or "").strip() for e in _iter_elements_by_local_name(channel, "twoWayAudioChannelID")]
        proxy = links[0] if len(links) == 1 else ""
        if (not proxy or len(proxy) > 10 or not proxy.isascii() or not proxy.isdecimal()
                or proxy.startswith("0") or proxies[proxy] != 1):
            proxy = None
        channels.append(
            {
                "id": str(cam_id),
                "name": safe_find_text(channel, "name", f"Camera {cam_id}") or f"Camera {cam_id}",
                "online": coerce_bool(safe_find_text(channel, "online"), default=None),
                "enabled": coerce_bool(safe_find_text(channel, "enabled"), default=True),
                "model": safe_find_text(channel, "model"),
                "serial_number": safe_find_text(channel, "serialNumber"),
                "firmware_version": safe_find_text(channel, "firmwareVersion"),
                "manufacturer": safe_find_text(channel, "manufacturer") or "Hikvision",
                "ip_address": _camera_address(channel),
                "manage_port": safe_find_text(channel, "managePort") or safe_find_text(channel, "portNo"),
                "talk_proxy": proxy,
            }
        )
    return channels


def parse_streaming_channels(xml_obj: ET.Element | None) -> dict[str, list[dict[str, Any]]]:
    streams_by_camera: dict[str, list[dict[str, Any]]] = {}
    if xml_obj is None:
        return streams_by_camera

    for channel in _iter_elements_by_local_name(xml_obj, "StreamingChannel"):
        stream_id = safe_find_text(channel, "id")
        if not stream_id:
            continue

        digits = "".join(ch for ch in str(stream_id) if ch.isdigit())
        if len(digits) >= 3:
            cam_id = str(int(digits[:-2]))
        else:
            cam_id = str(stream_id)

        # A descendant <Audio><enabled> flag has no bearing on video.
        video = channel.find("{*}Video")
        audio = channel.find("{*}Audio")
        channel_enabled = coerce_bool(channel.findtext("{*}enabled"), default=True)
        video_enabled = coerce_bool(channel.findtext("{*}videoEnabled"), default=True)
        if video is not None:
            video_enabled = video_enabled and coerce_bool(video.findtext("{*}enabled"), default=True)

        # Some recorders include both settings even when only one is active.
        bitrate_mode = safe_find_text(channel, "videoBitRateType") or safe_find_text(
            channel, "videoQualityControlType"
        )
        cap = safe_find_text(channel, "vbrUpperCap")
        constant = safe_find_text(channel, "constantBitRate")
        bitrate = (constant or cap) if (bitrate_mode or "").upper() == "CBR" else (cap or constant)
        entry = {
            "id": str(stream_id),
            "stream_id": str(stream_id),
            "track_id": safe_find_text(channel, "trackID") or str(stream_id),
            "name": safe_find_text(channel, "channelName")
            or safe_find_text(channel, "name")
            or f"Stream {stream_id}",
            "profile": classify_stream_profile(stream_id),
            "video_enabled": channel_enabled and video_enabled,
            "audio_enabled": channel_enabled
            and (audio is None or coerce_bool(audio.findtext("{*}enabled"), default=True)),
            "transport": safe_find_text(channel, "transportType")
            or safe_find_text(channel, "TransportType")
            or safe_find_text(channel, "streamingTransport"),
            "video_codec": safe_find_text(channel, "videoCodecType"),
            "width": safe_find_text(channel, "videoResolutionWidth"),
            "height": safe_find_text(channel, "videoResolutionHeight"),
            "bitrate_mode": bitrate_mode,
            "constant_bitrate": bitrate,
            "bitrate": bitrate,
            "max_frame_rate": safe_find_text(channel, "maxFrameRate"),
            "audio_codec": safe_find_text(channel, "audioCompressionType"),
            "video_input_channel_id": safe_find_text(channel, "dynVideoInputChannelID")
            or safe_find_text(channel, "videoInputChannelID"),
        }
        streams_by_camera.setdefault(cam_id, []).append(entry)

    return streams_by_camera


def build_stream_profile_map(streams_for_camera: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    if not streams_for_camera:
        return {}

    ordered = sorted(
        [s for s in streams_for_camera if s.get("video_enabled", True)],
        key=lambda item: (
            0 if classify_stream_profile(item.get("stream_id")) == STREAM_PROFILE_MAIN else 1,
            item.get("stream_id", ""),
        ),
    )

    profiles: dict[str, dict[str, Any]] = {}
    for stream in ordered:
        profile = classify_stream_profile(stream.get("stream_id"))
        profiles.setdefault(profile, stream)
    return profiles


def choose_stream_by_profile(streams_for_camera: list[dict[str, Any]], profile: str | None) -> dict[str, Any]:
    profiles = build_stream_profile_map(streams_for_camera)
    selected = normalize_stream_profile(profile)
    selected_stream = profiles.get(selected)
    selection_source = "requested"

    if selected_stream is None:
        selected_stream = profiles.get(DEFAULT_STREAM_PROFILE)
        selection_source = f"fallback_{DEFAULT_STREAM_PROFILE}"

    if selected_stream is None and profiles:
        selected_stream = next(iter(profiles.values()))
        selection_source = "fallback_first"

    if selected_stream is None:
        return {
            "available_profiles": [],
            "profile_map": {},
            "selection_source": "unavailable",
        }

    selected_stream = dict(selected_stream)
    selected_stream["available_profiles"] = sorted(list(profiles.keys()))
    selected_stream["profile_map"] = profiles
    selected_stream["selection_source"] = selection_source
    return selected_stream


def build_nvr_device_info(dvr_serial: str, entry: Any, device_xml: Any) -> dict[str, Any]:
    host = entry.data.get("host", "unknown") if entry else "unknown"
    model = safe_find_text(device_xml, "model", "Hikvision NVR") or "Hikvision NVR"
    name = safe_find_text(device_xml, "deviceName", f"Hikvision NVR ({host})") or f"Hikvision NVR ({host})"
    return {
        "identifiers": {(DOMAIN, dvr_serial)},
        "name": name,
        "manufacturer": safe_find_text(device_xml, "manufacturer", "Hikvision") or "Hikvision",
        "model": model,
        "sw_version": safe_find_text(device_xml, "firmwareVersion"),
        "serial_number": dvr_serial,
    }


def _iter_hdd_elements(xml_obj: Any) -> list[Any]:
    if xml_obj is None:
        return []
    return list(_iter_elements_by_local_name(xml_obj, "hdd"))


def _parse_hdds_from_xml(xml_obj: Any) -> list[dict[str, Any]]:
    hdds: list[dict[str, Any]] = []
    for hdd in _iter_hdd_elements(xml_obj):

        def ftext(tag: str, default: str = "") -> str:
            value = safe_find_text(hdd, tag, default)
            if value is None:
                return default
            value = str(value).strip()
            return value or default

        def metric(key):
            value = ftext(key)
            return int(value) if value.isdecimal() else None

        capacity = metric("capacity")
        free_space = metric("freeSpace")
        if capacity is not None and free_space is not None and free_space > capacity:
            free_space = None
        status = ftext("status")
        hdds.append(
            {
                "id": ftext("id"),
                "name": ftext("hddName"),
                "path": ftext("hddPath"),
                "type": ftext("hddType"),
                "status": status,
                "capacity_mb": capacity,
                "free_space_mb": free_space,
                "used_space_mb": capacity - free_space if None not in (capacity, free_space) else None,
                "property": ftext("property"),
                "manufacturer": ftext("manufacturer"),
            }
        )
    return hdds


def _storage_summary_from_hdds(
    hdds: list[dict[str, Any]], *, disk_mode: str | None = None, work_mode: str | None = None
) -> dict[str, Any]:
    healthy_statuses = {"ok", "normal", "healthy"}

    def total(key):
        # Do not advertise a sum for only part of the recorder.
        if not hdds or any(disk.get(key) is None for disk in hdds):
            return None
        return sum(int(disk[key]) for disk in hdds)

    result: dict[str, Any] = {
        "hdds": hdds,
        "disk_count": len(hdds),
        "healthy_disks": sum(1 for d in hdds if str(d.get("status", "")).lower() in healthy_statuses),
        "failed_disks": sum(
            1
            for d in hdds
            if str(d.get("status", "")).lower() in {"error", "failed", "abnormal", "fault", "offline", "bad"}
        ),
        "total_capacity_mb": total("capacity_mb"),
        "free_capacity_mb": total("free_space_mb"),
        "used_capacity_mb": total("used_space_mb"),
        "disk_mode": disk_mode,
        "work_mode": work_mode,
    }
    return result


def parse_storage_xml(storage_xml: Any) -> dict[str, Any]:
    result: dict[str, Any] = _storage_summary_from_hdds([], work_mode=None)
    if storage_xml is None:
        return result

    try:
        work_mode = safe_find_text(storage_xml, "workMode")
        hdds = _parse_hdds_from_xml(storage_xml)
        result = _storage_summary_from_hdds(hdds, work_mode=work_mode)
    except Exception:
        return result
    return result


def parse_storage_capabilities_xml(storage_caps_xml: Any) -> dict[str, Any]:
    result: dict[str, Any] = _storage_summary_from_hdds(
        [], disk_mode=safe_find_text(storage_caps_xml, "diskMode")
    )
    if storage_caps_xml is None:
        return result

    try:
        disk_mode = safe_find_text(storage_caps_xml, "diskMode")
        hdds = _parse_hdds_from_xml(storage_caps_xml)
        for disk in hdds:
            # Capability descriptions can contain example or supported
            # statuses. Keep them separate from the live disk observation.
            disk["capability_status"] = disk.pop("status", "")
            for metric in ("capacity_mb", "free_space_mb", "used_space_mb"):
                disk.pop(metric, None)
        result = _storage_summary_from_hdds(hdds, disk_mode=disk_mode)
    except Exception:
        return result
    return result


def merge_storage_sources(*sources: dict[str, Any] | None) -> dict[str, Any]:
    merged: dict[str, Any] = {
        "hdds": [],
        "disk_count": 0,
        "healthy_disks": 0,
        "failed_disks": 0,
        "total_capacity_mb": 0,
        "free_capacity_mb": 0,
        "used_capacity_mb": 0,
        "disk_mode": None,
        "work_mode": None,
        "storage_info_supported": False,
        "storage_hdd_caps_supported": False,
        "storage_extra_caps_supported": False,
        "storage_present": False,
        "playback_supported": False,
    }
    disk_by_id: dict[str, dict[str, Any]] = {}

    for source in sources:
        if not source:
            continue
        for key in ("disk_mode", "work_mode"):
            if source.get(key) and not merged.get(key):
                merged[key] = source.get(key)
        for flag in ("storage_info_supported", "storage_hdd_caps_supported", "storage_extra_caps_supported"):
            if source.get(flag):
                merged[flag] = True
        for disk in source.get("hdds", []) or []:
            disk_id = str(disk.get("id") or len(disk_by_id) + 1)
            current = dict(disk_by_id.get(disk_id, {}))
            for key, value in disk.items():
                if value not in (None, "", [], "unknown"):
                    current.setdefault(key, value)
            current["id"] = disk_id
            disk_by_id[disk_id] = current

    for disk in disk_by_id.values():
        disk.setdefault("status", "unknown")
        if "capacity_mb" in disk and "free_space_mb" in disk:
            used = disk["capacity_mb"] - disk["free_space_mb"]
            if used < 0:
                disk.pop("free_space_mb")
                disk.pop("used_space_mb", None)
            else:
                disk["used_space_mb"] = used
    merged["hdds"] = sorted(
        disk_by_id.values(),
        key=lambda d: (0, int(d["id"])) if d["id"].isdigit() else (1, d["id"]),
    )
    summary = _storage_summary_from_hdds(
        merged["hdds"], disk_mode=merged.get("disk_mode"), work_mode=merged.get("work_mode")
    )
    merged.update(summary)
    merged["storage_present"] = bool(merged["disk_count"] or merged["total_capacity_mb"])
    merged["playback_supported"] = bool(merged["storage_present"] and merged["healthy_disks"] > 0)
    return merged


def register_discovery(coordinator, entry, async_add_entities, build, *, speakers=False):
    """Add each stable platform ID once, including channels first seen on later polls."""

    known = set()
    previous = None

    @callback
    def note_removal():
        if coordinator.entry_state == "unloading":
            coordinator.platform_detached = True

    @callback
    def discover():
        nonlocal previous
        if not coordinator.last_update_success:
            return
        data = coordinator.data
        signature = (
            tuple(c["id"] for c in data.get("cameras", []) if not speakers or c.get("talk_route")),
            tuple(d["id"] for d in data.get("storage", {}).get("hdds", [])),
            tuple(i["id"] for i in data.get("alarm_inputs", [])),
        )
        if signature == previous:
            return
        previous = signature
        new = []
        for entity in build():
            if entity._attr_unique_id not in known:
                known.add(entity._attr_unique_id)
                if hasattr(entity, "async_on_remove"):
                    entity.async_on_remove(note_removal)
                new.append(entity)
        if new:
            async_add_entities(new)

    discover()
    entry.async_on_unload(coordinator.async_add_listener(discover))
