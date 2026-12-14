"""Bounded ISAPI event decoding and reconnecting recorder subscription."""

from __future__ import annotations

import asyncio
import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

from aiohttp import ClientError, ClientTimeout

from .helpers import safe_find_text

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


def apply_alert(coordinator, xml):
    if coordinator.recorder_mismatch or coordinator.entry_state not in ("ready", "setting_up", "unloading"):
        return
    kind = _EVENTS.get((safe_find_text(xml, "eventType") or "").lower())
    state = (safe_find_text(xml, "eventState") or "").lower()
    if not kind or state not in ("active", "inactive"):
        return
    channel = safe_find_text(xml, "dynChannelID") or safe_find_text(xml, "channelID")
    if kind == "alarm_input":
        channel = safe_find_text(xml, "inputIOPortID") or channel
        if not channel or not channel.isdecimal():
            return
        inputs = coordinator.data["alarm_inputs"]
        if not hasattr(coordinator, "_alarm_input_events"):
            coordinator._alarm_input_events = {}
        coordinator._alarm_input_events[channel] = object()
        if not any(item["id"] == channel for item in inputs):
            inputs.append({"id": channel})
    elif kind not in ("disk_full", "disk_error"):
        camera = coordinator.observed_camera(channel)
        if not channel or not camera:
            return
        if kind != "video_loss" and camera.get("identity_uncertain"):
            return
    key = kind if kind.startswith("disk_") else f"{kind}_{channel}"
    if kind == "motion":
        if state == "active":
            if camera.get("online") is False or camera.get("control_offline"):
                return
            if not coordinator._alarm_states.get(key):
                coordinator.video.signal_motion(channel)
        elif camera.get("online") is False or camera.get("control_offline"):
            coordinator.video.clear_motion(channel)
    coordinator._alarm_states.update(
        {
            key: state == "active",
            "last_event_type": kind,
            "last_event_channel": channel,
            "last_event_state": state,
            "last_event_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "alarm_events_applied": coordinator._alarm_states.get("alarm_events_applied", 0) + 1,
        }
    )
    coordinator.async_update_listeners()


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
                        alarm_events_applied=0,
                    )
                    coordinator.async_update_listeners()
                    async for xml in iter_alerts(response.content):
                        delay = 2
                        # Count parsed notifications, including unsupported types.
                        # The next normal poll publishes counts for ignored messages.
                        states["alarm_messages_received"] = states.get("alarm_messages_received", 0) + 1
                        apply_alert(coordinator, xml)
                    break
        except (ClientError, TimeoutError, OSError, ValueError):
            _LOGGER.debug("Recorder event connection interrupted")
        finally:
            states.clear()
            states["stream_connected"] = False
            coordinator.async_update_listeners()
        await asyncio.sleep(delay)
        delay = min(delay * 2, 120)
