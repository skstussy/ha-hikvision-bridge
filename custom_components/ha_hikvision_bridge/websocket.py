from __future__ import annotations

import asyncio
from datetime import datetime
import time

import voluptuous as vol
from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.components.websocket_api import (
    async_response,
    require_admin,
    websocket_command,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import Unauthorized

from .const import DOMAIN
from .helpers import safe_find_text
from .isapi_probe import async_run_probe, build_catalog_snapshot
from .talk import TalkError, TalkSession


def _iter_coordinators(hass: HomeAssistant, entry_id: str | None = None) -> list:
    data = {
        key: coordinator
        for key, coordinator in hass.data.get(DOMAIN, {}).items()
        if getattr(coordinator, "entry_state", "ready") == "ready"
    }

    if entry_id:
        coordinator = data.get(entry_id)
        return [coordinator] if coordinator is not None else []

    return [value for value in data.values() if hasattr(value, "get_debug_events")]


def _get_coordinator(hass: HomeAssistant, entry_id: str | None = None):
    coordinators = _iter_coordinators(hass, entry_id=entry_id)
    return coordinators[0] if coordinators else None


@websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/motion_history",
        vol.Required("entity_id"): str,
        vol.Required("day"): str,
        vol.Optional("offset", default=0): vol.All(int, vol.Range(min=0, max=90000)),
    }
)
@async_response
async def async_handle_motion_history(hass: HomeAssistant, connection, msg: dict) -> None:
    """Page one camera's event times without exposing recorder URLs."""
    _send_history(hass, connection, msg, "motion")


@websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/sentinel_history",
        vol.Required("entity_id"): str,
        vol.Required("day"): str,
        vol.Optional("offset", default=0): vol.All(int, vol.Range(min=0, max=90000)),
    }
)
@async_response
async def async_handle_sentinel_history(hass: HomeAssistant, connection, msg: dict) -> None:
    """Page one camera's Sentinel detections with the same checks as motion."""
    _send_history(hass, connection, msg, "sentinel")


def _send_history(hass, connection, msg, kind):
    identifier = msg["entity_id"]
    if not connection.user or not connection.user.permissions.check_entity(identifier, POLICY_READ):
        raise Unauthorized
    for coordinator in _iter_coordinators(hass):
        entity = coordinator.entities.get(identifier)
        history = getattr(coordinator, f"{kind}_history", None)
        if entity is None or coordinator.recorder_mismatch or not history:
            continue
        channel = getattr(entity, "_cam_id", None)
        camera = coordinator.observed_camera(channel)
        if not camera or camera.get("identity_uncertain") or channel not in history.channels:
            break
        page = history.page(channel, msg["day"], msg.get("offset", 0))
        if page is not None:
            connection.send_result(msg["id"], page)
            return
    connection.send_error(msg["id"], "not_found", f"{kind.title()} history unavailable")


def _dashboard_camera(hass, connection, identifier):
    if not connection.user or not connection.user.permissions.check_entity(identifier, POLICY_READ):
        raise Unauthorized
    for coordinator in _iter_coordinators(hass):
        entity = coordinator.entities.get(identifier)
        channel = getattr(entity, "_cam_id", None)
        if not channel or coordinator.recorder_mismatch:
            continue
        cam = coordinator.observed_camera(channel)
        if cam and not cam.get("identity_uncertain"):
            return coordinator, channel, cam.get("identity_revision")
    return None


@websocket_command({
    vol.Required("type"): f"{DOMAIN}/dashboard",
    vol.Required("entity_id"): str,
    vol.Required("day"): str,
    vol.Optional("recordings", default=False): bool,
})
@async_response
async def async_handle_dashboard(hass, connection, msg):
    """One HA-local day. Only an explicit recording request contacts the NVR."""
    target = _dashboard_camera(hass, connection, msg["entity_id"])
    if not target:
        connection.send_error(msg["id"], "not_found", "Camera unavailable")
        return
    coordinator, channel, _ = target
    day = msg["day"]
    result = {"day": day}
    for kind in ("motion", "sentinel"):
        history = getattr(coordinator, f"{kind}_history", None)
        if history and channel in history.channels:
            result[kind] = history.dashboard(channel, day)
    if msg.get("recordings"):
        try:
            async with asyncio.timeout(12):
                result.update(await coordinator.async_day_windows(channel, day))
        except Exception:
            result["search_failed"] = True
        if target != _dashboard_camera(hass, connection, msg["entity_id"]):
            connection.send_error(msg["id"], "not_found", "Camera changed")
            return
    connection.send_result(msg["id"], result)


@websocket_command({
    vol.Required("type"): f"{DOMAIN}/diagnostics",
    vol.Required("entity_id"): str,
})
@require_admin
@async_response
async def async_handle_diagnostics(hass, connection, msg):
    """No changes to monitoring, camera source or playback. Never return raw errors."""
    target = _dashboard_camera(hass, connection, msg["entity_id"])
    if not target:
        connection.send_error(msg["id"], "not_found", "Camera unavailable")
        return
    coordinator, channel, _ = target
    result = {"clock_seconds": None, "search": "Unavailable"}
    try:
        async with asyncio.timeout(5):
            before = time.time()
            xml = await coordinator._request_xml("GET", "/ISAPI/System/time")
            instant = datetime.fromisoformat(safe_find_text(xml, "localTime") or "")
            if instant.tzinfo:
                result["clock_seconds"] = round(instant.timestamp() - (time.time() + before) / 2, 1)
    except Exception:
        pass
    try:
        async with asyncio.timeout(10):
            now = int(time.time())
            recent = await coordinator.async_recording_windows(channel, now - 3600, now)
            if recent["windows"]:
                result["search"] = "Clips found"
            elif not recent["partial"]:
                result["search"] = "No clips in the last hour"
    except Exception:
        pass
    if target != _dashboard_camera(hass, connection, msg["entity_id"]):
        connection.send_error(msg["id"], "not_found", "Camera changed")
        return
    connection.send_result(msg["id"], result)

@websocket_command({
    vol.Required("type"): f"{DOMAIN}/talk",
    vol.Required("entity_id"): str,
    vol.Required("revision"): str,
    vol.Required("session"): vol.All(str, vol.Length(min=16, max=64)),
    vol.Required("action"): vol.In(("start", "audio", "stop")),
    vol.Optional("audio"): vol.All(str, vol.Length(max=1368)),
})
@require_admin
@async_response
async def async_handle_talk(hass, connection, msg):
    """No caller-supplied recorder, audio route or URL. Do not log microphone data."""
    identifier, action = msg["entity_id"], msg["action"]
    if not connection.user or not connection.user.permissions.check_entity(identifier, POLICY_CONTROL):
        raise Unauthorized
    target = _dashboard_camera(hass, connection, identifier)
    if not target or not target[2] or target[2] != msg["revision"]:
        connection.send_error(msg["id"], "not_found", "Camera unavailable or changed")
        return
    coordinator, _, revision = target
    entity = coordinator.entities[identifier]
    queue = getattr(coordinator, "speaker_queue", None)
    if action == "start" and queue and queue.current:
        if entity._playback_active or not coordinator.media_camera(entity._cam_id).get("talk_route"):
            connection.send_error(msg["id"], "unavailable", "Intercom unavailable")
            return
        await queue.interrupt()
        if coordinator.entities.get(identifier) is not entity:
            connection.send_error(msg["id"], "not_found", "Camera unavailable or changed")
            return
    session = coordinator.talk_session
    if action == "start" and not session:
        session = TalkSession(coordinator, entity, connection, msg["session"], revision)
        coordinator.talk_session = session
    elif (action == "start" or not session or session.owner is not connection or session.entity is not entity
          or session.token != msg["session"] or session.revision != revision):
        connection.send_error(msg["id"], "talk_busy" if action == "start" else "unavailable", "Talk channel busy or closed")
        return
    try:
        if action == "start":
            await session.start()
        elif action == "audio":
            await session.send(msg.get("audio", ""))
        else:
            await session.close()
    except asyncio.CancelledError:
        await session.close()
        raise
    except TalkError as err:
        await session.close()
        connection.send_error(msg["id"], err.code, str(err))
        return
    except Exception:
        await session.close()
        connection.send_error(msg["id"], "unavailable", "Intercom unavailable")
        return
    connection.send_result(msg["id"], {"codec": session.route[1]} if action == "start" else {})


def _collect_debug_events(
    hass: HomeAssistant, entry_id: str | None, camera_id: str | None, limit: int
) -> list[dict]:
    """Collect recent backend debug events for one or more coordinators."""
    coordinators = _iter_coordinators(hass, entry_id=entry_id)

    events: list[dict] = []
    for coordinator in coordinators:
        try:
            events.extend(coordinator.get_debug_events(camera_id=camera_id, limit=limit))
        except Exception:
            continue

    return sorted(
        events,
        key=lambda item: (str(item.get("ts") or ""), str(item.get("id") or "")),
    )[-limit:]


def _get_cached_probe_results(coordinator) -> dict | None:
    return getattr(coordinator, "_isapi_probe_results", None)


def _set_cached_probe_results(coordinator, results: dict) -> None:
    setattr(coordinator, "_isapi_probe_results", results)


@websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/webrtc_url",
        vol.Required("entity_id"): str,
    }
)
@async_response
async def async_handle_webrtc_url(hass: HomeAssistant, connection, msg: dict) -> None:
    """Select a native HA camera session without signing arbitrary URLs."""
    identifier = msg["entity_id"]
    if not connection.user or not connection.user.permissions.check_entity(identifier, POLICY_READ):
        raise Unauthorized
    for coordinator in _iter_coordinators(hass):
        camera = getattr(coordinator, "entities", {}).get(identifier)
        if camera is not None and camera.available:
            connection.send_result(msg["id"], {"entity_id": identifier, "provider": "homeassistant"})
            return
    connection.send_error(msg["id"], "not_found", "Camera unavailable")


@websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/get_debug_events",
        vol.Optional("entry_id"): str,
        vol.Optional("camera_id"): str,
        vol.Optional("limit", default=150): int,
    }
)
@require_admin
@async_response
async def async_handle_get_debug_events(hass: HomeAssistant, connection, msg: dict) -> None:
    """Return recent backend debug events for one or more Hikvision coordinators."""
    entry_id = msg.get("entry_id")
    camera_id = msg.get("camera_id")
    limit = max(1, min(int(msg.get("limit", 150) or 150), 500))
    connection.send_result(
        msg["id"],
        {"events": _collect_debug_events(hass, entry_id=entry_id, camera_id=camera_id, limit=limit)},
    )


@websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/subscribe_debug",
        vol.Optional("entry_id"): str,
        vol.Optional("camera_id"): str,
        vol.Optional("limit", default=150): int,
    }
)
@require_admin
@async_response
async def async_subscribe_debug(hass: HomeAssistant, connection, msg: dict) -> None:
    """Subscribe to live backend debug events."""
    entry_id = msg.get("entry_id")
    camera_id = msg.get("camera_id")
    limit = max(1, min(int(msg.get("limit", 150) or 150), 500))
    coordinators = _iter_coordinators(hass, entry_id=entry_id)

    unsubscribers = []

    def forward(event: dict) -> None:
        try:
            if camera_id and str(event.get("camera_id") or "") != str(camera_id):
                return
            connection.send_message(
                {
                    "id": msg["id"],
                    "type": "event",
                    "event": event,
                }
            )
        except Exception:
            return

    for coordinator in coordinators:
        manager = getattr(coordinator, "_debug_manager", None)
        register = getattr(manager, "register_listener", None)
        if callable(register):
            try:
                unsubscribers.append(register(forward))
            except Exception:
                continue

    initial_events = _collect_debug_events(hass, entry_id=entry_id, camera_id=camera_id, limit=limit)
    connection.send_result(msg["id"])
    for event in initial_events:
        forward(event)

    def _unsubscribe() -> None:
        for unsub in list(unsubscribers):
            try:
                if callable(unsub):
                    unsub()
            except Exception:
                continue

    connection.subscriptions[msg["id"]] = _unsubscribe


@websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/get_isapi_catalog",
        vol.Optional("entry_id"): str,
    }
)
@require_admin
@async_response
async def async_handle_get_isapi_catalog(hass: HomeAssistant, connection, msg: dict) -> None:
    """Return the grouped ISAPI endpoint catalog for a coordinator."""
    coordinator = _get_coordinator(hass, entry_id=msg.get("entry_id"))
    if coordinator is None:
        connection.send_error(msg["id"], "not_found", "No Hikvision coordinator was found")
        return
    connection.send_result(msg["id"], build_catalog_snapshot(coordinator))


@websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/get_isapi_probe_results",
        vol.Optional("entry_id"): str,
    }
)
@require_admin
@async_response
async def async_handle_get_isapi_probe_results(hass: HomeAssistant, connection, msg: dict) -> None:
    """Return cached ISAPI probe results."""
    coordinator = _get_coordinator(hass, entry_id=msg.get("entry_id"))
    if coordinator is None:
        connection.send_error(msg["id"], "not_found", "No Hikvision coordinator was found")
        return
    results = _get_cached_probe_results(coordinator)
    connection.send_result(
        msg["id"],
        results
        or {"generated_at": None, "groups": [], "totals": {}, "request_count": 0, "endpoint_count": 0},
    )


@websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/run_isapi_probe",
        vol.Optional("entry_id"): str,
        vol.Optional("groups", default=[]): [str],
        vol.Optional("include_dangerous", default=True): bool,
        vol.Optional("max_endpoints", default=250): int,
    }
)
@require_admin
@async_response
async def async_handle_run_isapi_probe(hass: HomeAssistant, connection, msg: dict) -> None:
    """Run the grouped ISAPI endpoint probe and cache the results."""
    coordinator = _get_coordinator(hass, entry_id=msg.get("entry_id"))
    if coordinator is None:
        connection.send_error(msg["id"], "not_found", "No Hikvision coordinator was found")
        return

    groups = [str(item).strip().lower() for item in (msg.get("groups") or []) if str(item).strip()]
    max_endpoints = max(1, min(int(msg.get("max_endpoints", 250) or 250), 1000))

    push_debug = getattr(coordinator, "_push_debug_event", None)
    if callable(push_debug):
        push_debug(
            category="isapi",
            event="probe_started",
            message="Starting ISAPI endpoint probe",
            context={
                "groups": groups,
                "include_dangerous": bool(msg.get("include_dangerous", True)),
                "max_endpoints": max_endpoints,
            },
        )

    try:
        results = await async_run_probe(
            coordinator,
            groups=groups,
            include_dangerous=bool(msg.get("include_dangerous", True)),
            max_endpoints=max_endpoints,
        )
    except Exception as err:
        if callable(push_debug):
            push_debug(
                level="error",
                category="isapi",
                event="probe_failed",
                message="ISAPI endpoint probe failed",
                context={"error": str(err)},
            )
        connection.send_error(msg["id"], "probe_failed", str(err))
        return

    _set_cached_probe_results(coordinator, results)

    if callable(push_debug):
        push_debug(
            category="isapi",
            event="probe_completed",
            message="Completed ISAPI endpoint probe",
            context={
                "totals": results.get("totals"),
                "request_count": results.get("request_count"),
                "endpoint_count": results.get("endpoint_count"),
            },
        )

    connection.send_result(msg["id"], results)
