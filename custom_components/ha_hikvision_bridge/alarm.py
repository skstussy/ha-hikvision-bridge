"""Bounded ISAPI event decoding and reconnecting recorder subscription."""

from __future__ import annotations

import asyncio
import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

from aiohttp import ClientError, ClientTimeout

from .helpers import safe_find_text
from .motion_history import QUIET_SECONDS

_LOGGER = logging.getLogger(__name__)
_START = re.compile(rb"<(?:[\w.-]+:)?EventNotificationAlert\b")
_END = re.compile(rb"</(?:[\w.-]+:)?EventNotificationAlert\s*>")
_EVENTS = {
    "vmd": "motion",
    "motion": "motion",
    "videoloss": "video_loss",
    "fielddetection": "intrusion",
    "intrusion": "intrusion",
    "linedetection": "line_crossing",
    "shelteralarm": "tamper",
    "tamperdetection": "tamper",
    "tamper": "tamper",
    "io": "alarm_input",
    "diskfull": "disk_full",
    "diskerror": "disk_error",
    "hddfull": "disk_full",
    "hdderror": "disk_error",
}


async def iter_alerts(content):
    """Extract complete XML documents across multipart boundaries and JPEG parts."""
    buffer = bytearray()
    async for chunk in content.iter_chunked(16384):
        buffer.extend(chunk)
        while True:
            start = _START.search(buffer)
            if start is None:
                del buffer[:-128]
                break
            del buffer[: start.start()]
            end = _END.search(buffer)
            # A damaged multipart section may lack its closing tag. Do not
            # discard the next complete alert along with that broken frame.
            restart = _START.search(buffer, 1, end.start() if end else len(buffer))
            if restart:
                del buffer[: restart.start()]
                continue
            if end is None:
                if len(buffer) > 512 * 1024:
                    buffer.clear()
                break
            frame = bytes(buffer[: end.end()])
            del buffer[: end.end()]
            try:
                yield ET.fromstring(frame)
            except ET.ParseError:
                continue


def cancel_motion_timeout(coordinator, channel):
    """Retire this channel's timer before clearing or replacing observations."""
    timers = getattr(coordinator, "_motion_timers", {})
    timer = timers.pop(channel, None)
    if timer is not None:
        timer.cancel()
    coordinator._alarm_states.pop(f"motion_timeout_{channel}", None)


def cancel_motion_timeouts(coordinator):
    for channel in tuple(getattr(coordinator, "_motion_timers", {})):
        cancel_motion_timeout(coordinator, channel)


def _arm_motion_timeout(coordinator, channel):
    """Expire a stale ON state without inventing a recorder message."""
    timers = coordinator._motion_timers
    key = f"motion_{channel}"

    def expire():
        if timers.get(channel) is not handle:
            return
        del timers[channel]
        states = coordinator._alarm_states
        if not states.get(key) or coordinator.recorder_mismatch:
            return
        states[key] = False
        states[f"motion_timeout_{channel}"] = True
        coordinator.video.clear_motion(channel)
        if coordinator.motion_history:
            coordinator.motion_history.close_event(channel)
        coordinator.async_update_listeners()

    handle = asyncio.get_running_loop().call_later(QUIET_SECONDS, expire)
    timers[channel] = handle


def apply_alert(coordinator, xml):
    if coordinator.recorder_mismatch or coordinator.entry_state not in ("ready", "setting_up", "unloading"):
        return
    event = (safe_find_text(xml, "eventType") or "").strip()
    kind = _EVENTS.get(event.lower())
    state = (safe_find_text(xml, "eventState") or "").strip().lower()
    channel = safe_find_text(xml, "dynChannelID") or safe_find_text(xml, "channelID")
    if kind == "alarm_input":
        channel = safe_find_text(xml, "inputIOPortID") or channel

    states = coordinator._alarm_states
    received = datetime.now(timezone.utc).isoformat(timespec="seconds")
    states["alarm_messages_received"] = states.get("alarm_messages_received", 0) + 1
    # The recorder uses inactive videoLoss on channel zero as a keepalive.
    # Positive channels must still clear a previous camera video-loss alarm.
    if kind == "video_loss" and state == "inactive" and channel == "0":
        states["alarm_heartbeats"] = states.get("alarm_heartbeats", 0) + 1
        states["alarm_last_heartbeat"] = received
        # Publish with the regular poll. Keep all 50 history slots for events.
        return
    raw_count = (safe_find_text(xml, "activePostCount") or "").strip()
    post = int(raw_count) if re.fullmatch(r"[1-9][0-9]{0,8}", raw_count) else None
    result = _apply_report(coordinator, kind, state, channel, received, post, safe_find_text(xml, "dateTime"))
    if result != "applied":
        states["alarm_events_ignored"] = states.get("alarm_events_ignored", 0) + 1
    # Never retain XML, images, free text, device addresses or credentials.
    # Replace the list so an earlier HA state remains a point-in-time snapshot.
    summary = {
        "received": received,
        "type": event if re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,39}", event) else "Unknown",
        "state": state if state in ("active", "inactive") else None,
        "channel": channel if re.fullmatch(r"[0-9]{1,8}", channel or "") else None,
        "result": result,
    }
    if kind == "motion" and post is not None:
        summary["post"] = post
    states["alarm_recent_messages"] = [summary, *states.get("alarm_recent_messages", [])[:49]]
    # Other messages are published by the next normal poll.
    if result == "applied":
        coordinator.async_update_listeners()


def _apply_report(coordinator, kind, state, channel, received, post=None, event_time=None):
    """Return the outcome of the exact decision used to update alarm sensors."""
    if not kind:
        return "unsupported_type"
    if state not in ("active", "inactive"):
        return "invalid_state"
    if kind == "alarm_input":
        if not channel or not channel.isdecimal():
            return "invalid_input"
        inputs = coordinator.data["alarm_inputs"]
        if not hasattr(coordinator, "_alarm_input_events"):
            coordinator._alarm_input_events = {}
        coordinator._alarm_input_events[channel] = object()
        if not any(item["id"] == channel for item in inputs):
            inputs.append({"id": channel})
    elif kind not in ("disk_full", "disk_error"):
        camera = coordinator.observed_camera(channel)
        if not channel or not camera:
            return "unknown_channel"
        if kind != "video_loss" and camera.get("identity_uncertain"):
            return "uncertain_identity"
    key = kind if kind.startswith("disk_") else f"{kind}_{channel}"
    if kind == "motion":
        if state == "active":
            if camera.get("online") is False or camera.get("control_offline"):
                return "offline"
            cancel_motion_timeout(coordinator, channel)
            _arm_motion_timeout(coordinator, channel)
            if not coordinator._alarm_states.get(key):
                coordinator.video.signal_motion(channel)
            # Repeated active reports refresh the time without restarting video.
            coordinator.last_motion_at[channel] = received
        else:
            cancel_motion_timeout(coordinator, channel)
            # Preserve pending short motion pulses for the video monitor.
            if camera.get("online") is False or camera.get("control_offline"):
                coordinator.video.clear_motion(channel)
        if coordinator.motion_history:
            coordinator.motion_history.report(channel, received, state == "active", post, event_time)
    coordinator._alarm_states.update(
        {
            key: state == "active",
            "last_event_type": kind,
            "last_event_channel": channel,
            "last_event_state": state,
            "last_event_at": received,
            "alarm_events_applied": coordinator._alarm_states.get("alarm_events_applied", 0) + 1,
        }
    )
    return "applied"


async def listen(coordinator):
    url = coordinator.url("/ISAPI/Event/notification/alertStream")
    timeout = ClientTimeout(total=None, sock_connect=10, sock_read=90)
    states = coordinator._alarm_states
    delay = 2
    while True:
        try:
            # A successful first refresh has already initialized the challenge.
            for attempt in range(2):
                auth = await coordinator.digest.async_get_authorization(
                    coordinator.session, "GET", url, verify_ssl=coordinator.verify_ssl
                )
                async with coordinator.session.get(
                    url,
                    headers={"Authorization": auth},
                    ssl=coordinator.verify_ssl,
                    timeout=timeout,
                    allow_redirects=False,
                ) as response:
                    if response.status == 401 and attempt == 0:
                        coordinator._refresh_digest_from_header(response.headers.get("WWW-Authenticate"))
                        continue
                    if response.status != 200:
                        break
                    states.update(
                        stream_connected=True,
                        stream_connected_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        alarm_messages_received=0,
                        alarm_heartbeats=0,
                        alarm_last_heartbeat=None,
                        alarm_events_ignored=0,
                        alarm_recent_messages=[],
                        alarm_events_applied=0,
                    )
                    coordinator.async_update_listeners()
                    async for xml in iter_alerts(response.content):
                        delay = 2
                        apply_alert(coordinator, xml)
                    break
        except (ClientError, TimeoutError, OSError, ValueError):
            _LOGGER.debug("Recorder event connection interrupted")
        finally:
            cancel_motion_timeouts(coordinator)
            states.clear()
            states["stream_connected"] = False
            coordinator.async_update_listeners()
        await asyncio.sleep(delay)
        delay = min(delay * 2, 120)
