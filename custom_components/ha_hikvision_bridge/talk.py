"""Recorder-routed intercom. Only explicit, unambiguous camera mappings are usable."""
from __future__ import annotations

import asyncio
import base64
import logging
import re
import ssl
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

from .helpers import safe_find_text

PATH = "/ISAPI/System/TwoWayAudio/channels"
_LOGGER = logging.getLogger(__name__)


class TalkError(ValueError):
    """Fixed, public errors shared by the dashboard and media player."""

    messages = {
        "talk_mapping": "Could not verify the camera speaker route",
        "talk_busy": "Speaker in use · end the other Talk session and retry",
        "talk_open": "Recorder rejected the speaker connection",
        "talk_upload": "Recorder refused the audio stream",
    }

    def __init__(self, code):
        self.code = code
        super().__init__(self.messages[code])


def routes(root, *, idle=False):
    """Ignore local recorder speakers, shared outputs and unverified encodings."""
    candidates = {}
    ids = set()
    if root is None:
        return {}
    for item in root.iter():
        if item.tag.split("}")[-1] != "TwoWayAudioChannel":
            continue
        fields = {}
        for e in item:
            key = e.tag.split("}")[-1]
            if key in ("id", "audioCompressionType", "enabled") and key in fields:
                return {}
            fields[key] = (e.text or "").strip()
        ident = fields.get("id", "")
        if not re.fullmatch(r"[1-9][0-9]{0,9}", ident) or ident in ids:
            return {}
        ids.add(ident)
        inputs = [(e.text or "").strip() for e in item.iter() if e.tag.split("}")[-1] == "videoInputChannelID"]
        codec = fields.get("audioCompressionType", "").lower()
        usable = (len(inputs) == 1 and codec in ("g.711ulaw", "g.711alaw")
                  and (not idle or fields.get("enabled", "").lower() in ("false", "0"))
                  and not any(e.tag.split("}")[-1] == "enabled" and (e.text or "").strip().lower() != "true"
                              for child in item for e in child.iter() if e is not child))
        for channel in inputs:
            if re.fullmatch(r"[1-9][0-9]{0,9}", channel):
                candidates[channel] = (ident, codec) if usable and channel not in candidates else None
    return {k: v for k, v in candidates.items() if v}


async def discover(coordinator, cameras):
    """Probe once per poll, only if the NVR declares proxy talk channels."""
    if not any(c.get("talk_proxy") for c in cameras.values()):
        return
    try:
        async with asyncio.timeout(3):
            mapping = routes(await coordinator._request_xml("GET", PATH))
    except Exception:
        # A failed auxiliary probe must never take down video or retain a stale route.
        _LOGGER.debug("Intercom discovery unavailable")
        return
    for ch, route in mapping.items():
        if proxy := cameras.get(ch, {}).get("talk_proxy"):
            # Bind both IDs to queued jobs and live sessions. The inventory
            # ID describes the output, the proxy ID addresses the endpoint.
            cameras[ch]["talk_route"] = (*route, proxy)


class TalkSession:
    """One short-lived authenticated backchannel per recorder, bound to a HA connection."""

    def __init__(self, coordinator, entity, owner, token, revision):
        self.c, self.entity, self.owner, self.token = coordinator, entity, owner, token
        self.channel, self.revision = entity._cam_id, revision
        self.route = coordinator.media_camera(self.channel).get("talk_route")
        self.writer = self.reader = self.timer = None
        self.opened = False
        self.session_query = ""
        self.transmitting = False
        self.lock = asyncio.Lock()
        self.deadline = asyncio.get_running_loop().time() + 60

    def check(self):
        c = self.c
        c._check_control_target(self.channel, self.revision)
        if (c.entry_state != "ready" or c.talk_session is not self or not self.route
                or c.media_camera(self.channel).get("talk_route") != self.route
                or self.entity._playback_active or asyncio.get_running_loop().time() >= self.deadline):
            raise ValueError("Intercom unavailable")

    def arm(self):
        if self.timer:
            self.timer.cancel()
        loop = asyncio.get_running_loop()
        self.timer = loop.call_later(min(2, self.deadline - loop.time()), self.expire)

    def expire(self):
        self.c.hass.async_create_task(self.close())

    async def _verified_path(self):
        inventory = await self.c._request_xml("GET", PATH)
        self.check()
        ident, codec, proxy = self.route
        expected = (ident, codec)
        if routes(inventory).get(self.channel) != expected:
            raise TalkError("talk_mapping")
        if routes(inventory, idle=True).get(self.channel) != expected:
            raise TalkError("talk_busy")
        path = PATH + "/" + proxy
        if proxy != ident:
            # Some NVRs list output 8008 for video input 8 but address it
            # via proxy 9. Never infer an offset or try a different speaker.
            try:
                detail = await self.c._request_xml("GET", path)
            except Exception as err:
                raise TalkError("talk_mapping") from err
            self.check()
            if (detail.tag.split("}")[-1] != "TwoWayAudioChannel"
                    or routes(detail) != {self.channel: expected}):
                raise TalkError("talk_mapping")
            if routes(detail, idle=True).get(self.channel) != expected:
                raise TalkError("talk_busy")
        return path

    async def start(self):
        async with self.lock:
            self.check()
            async with asyncio.timeout(8):
                self.path = await self._verified_path()
                try:
                    reply = await self.c._send_put_xml(self.path + "/open", None, control_target=(self.channel, self.revision))
                    if reply.strip():
                        root = ET.fromstring(reply)
                        if root.tag.split("}")[-1] != "TwoWayAudioSession" and safe_find_text(root, "statusCode") != "1":
                            raise TalkError("talk_open")
                        session = safe_find_text(root, "sessionId")
                        if session:
                            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", session):
                                self.opened = True
                                raise TalkError("talk_open")
                            self.session_query = "?sessionId=" + session
                except (asyncio.CancelledError, TimeoutError, ET.ParseError):
                    # An interrupted reply can leave our previously idle route open.
                    self.opened = True
                    raise
                except TalkError:
                    raise
                except Exception as err:
                    raise TalkError("talk_open") from err
                self.opened = True
                self.check()
                await self.connect()
                self.check()
                self.arm()

    async def connect(self):
        # ISAPI audioData uses raw G.711 after a zero-length PUT, never HTTP
        # chunk framing. Keep this socket entirely separate from HA's pool.
        path = self.path + "/audioData" + self.session_query
        c = self.c
        context = None
        if c.use_https:
            context = await c.hass.async_add_executor_job(ssl.create_default_context)
            if not c.verify_ssl:
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
        authority = urlsplit(c.url(path)).netloc
        for attempt in range(2):
            self.reader, self.writer = await asyncio.open_connection(c.host, c.port, ssl=context)
            self.check()
            authorization = c.digest.build("PUT", path)
            if any(ch in authority + authorization for ch in "\r\n"):
                raise ValueError("Invalid headers")
            request = (f"PUT {path} HTTP/1.1\r\nHost: {authority}\r\nAuthorization: {authorization}\r\n"
                       "Content-Type: application/octet-stream\r\nContent-Length: 0\r\n\r\n")
            self.writer.write(request.encode("utf-8"))
            await self.writer.drain()
            headers = await self.reader.readuntil(b"\r\n\r\n")
            if re.match(rb"HTTP/1\.[01] 200\b", headers):
                return
            challenge = re.search(rb"\r\nwww-authenticate:[ \t]*(Digest [^\r\n]+)", headers, re.I)
            if attempt or not re.match(rb"HTTP/1\.[01] 401\b", headers) or not challenge:
                raise TalkError("talk_upload")
            self.writer.close()
            self.writer = None
            c._refresh_digest_from_header(challenge[1].decode("latin-1"))

    async def send(self, data):
        await self.send_audio(base64.b64decode(data, validate=True))

    async def send_audio(self, audio: bytes):
        """Use the same route checks and Sentinel guard for speech and clips."""
        async with self.lock:
            self.check()
            if not self.writer or self.reader.at_eof() or self.writer.is_closing():
                raise ValueError("Intercom closed")
            if len(audio) != 1024:
                raise ValueError("Invalid audio block")
            self.c.sentinel.note_talk(self.channel, self.revision)
            self.writer.write(audio)
            if not self.transmitting:
                self.transmitting = True
                self.c.async_update_listeners()
            async with asyncio.timeout(1):
                await self.writer.drain()
            self.arm()

    async def close(self):
        async with self.lock:
            if self.timer:
                self.timer.cancel()
            if self.writer:
                self.writer.close()
                self.writer = None
            try:
                if self.opened and self.c._same_lens_target(self.channel, self.revision):
                    self.opened = False
                    async with asyncio.timeout(3):
                        await self.c._send_put_xml(self.path + "/close" + self.session_query, None,
                                                   cleanup_target=(self.channel, self.revision))
            except Exception:
                _LOGGER.warning("Could not confirm intercom shutdown for channel %s", self.channel)
            finally:
                if self.c.talk_session is self:
                    self.c.talk_session = None
                    if queue := getattr(self.c, "speaker_queue", None):
                        queue.kick()
                    if self.transmitting:
                        self.transmitting = False
                        self.c.async_update_listeners()
