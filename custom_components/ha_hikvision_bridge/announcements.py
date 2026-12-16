"""Bounded announcements. Only locally resolved audio reaches the intercom."""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
import math
from pathlib import Path
import struct
import subprocess

from .talk import TalkError, TalkSession

RATE = 8000
FFMPEG = "ffmpeg"
BLOCK = 1024
MAX_SECONDS = 45
MAX_BYTES = 8 * 1024 * 1024
MAX_QUEUE = 16
TEST_SOUND = "hikvision://speaker-test"
LOCAL = "media-source://media_source/"
TTS = "media-source://tts/"
FORMATS = {"wav": "wav", "mp3": "mp3", "ogg": "ogg", "flac": "flac"}


def read_local(path, directories):
    """Only regular audio files under Home Assistant's configured media roots."""
    file = Path(path).resolve(strict=True)
    if not any(file.is_relative_to(Path(root).resolve()) for root in directories):
        raise ValueError("Outside media directory")
    fmt = FORMATS[file.suffix.lower().lstrip(".")]
    if not file.is_file() or file.stat().st_size > MAX_BYTES:
        raise ValueError("Invalid media file")
    with file.open("rb") as handle:
        return fmt, handle.read(MAX_BYTES + 1)


def decode(fmt, data):
    """Decode only a bounded in-memory input using the same FFmpeg as Sentinel."""
    if not data or len(data) > MAX_BYTES:
        raise ValueError("Invalid clip size")
    pcm = subprocess.run(
        [FFMPEG, "-nostdin", "-v", "error", "-protocol_whitelist", "pipe",
         "-f", FORMATS[fmt.lower()], "-i", "pipe:0", "-map", "0:a:0",
         "-t", str(MAX_SECONDS + 0.1), "-ac", "1", "-ar", str(RATE), "-f", "s16le", "pipe:1"],
        input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, check=True,
    ).stdout
    if not pcm or len(pcm) > MAX_SECONDS * RATE * 2:
        raise ValueError("Invalid clip duration")
    return pcm


def chime():
    """Short, low-level local test tone with a smooth envelope."""
    return struct.pack("<4096h", *(round(8000 * math.sin(i * 2 * math.pi * 660 / RATE)
                                         * math.sin(math.pi * i / 4096) ** 2) for i in range(4096)))


def encode(pcm, codec, volume):
    """Encode one mono PCM packet, padding a final short block with silence."""
    alaw = codec == "g.711alaw"
    if not alaw and codec != "g.711ulaw":
        raise ValueError("Unsupported audio codec")
    result = bytearray([0xD5 if alaw else 0xFF]) * BLOCK
    for i, (sample,) in enumerate(struct.iter_unpack("<h", pcm)):
        value = round(sample * volume)
        magnitude = (value if value >= 0 else -value - 1) if alaw else min(32635, abs(value)) + 132
        segment = max(0, magnitude.bit_length() - 8)
        shift = max(4, segment + 3) if alaw else segment + 3
        mask = (0x55 if value < 0 else 0xD5) if alaw else (0x7F if value < 0 else 0xFF)
        result[i] = mask ^ ((segment << 4) | ((magnitude >> shift) & 15))
    return bytes(result)


@dataclass(slots=True, repr=False)
class Job:
    speaker: object
    camera: object
    revision: str
    route: tuple
    media_id: str
    expires: float


class SpeakerQueue:
    """One worker per NVR. Live Talk interrupts the current job, never another user."""

    def __init__(self, coordinator):
        self.c = coordinator
        self.pending = deque()
        self.current = self.task = None
        self.paused = 0

    def enqueue(self, speaker, media_id):
        camera, revision, route = speaker.target()
        if len(self.pending) >= MAX_QUEUE:
            raise ValueError("Announcement queue full")
        self.pending.append(Job(speaker, camera, revision, route, media_id,
                                asyncio.get_running_loop().time() + 180))
        speaker.error = None
        self.kick()
        speaker.publish()

    def kick(self):
        if (self.current or self.paused or self.c.talk_session or self.c.entry_state != "ready"
                or not self.pending):
            return
        self.current = self.pending.popleft()
        self.task = self.c.entry.async_create_background_task(
            self.c.hass, self._play(self.current), "Hikvision speaker announcement"
        )
        self.task.add_done_callback(self._done)

    def _done(self, task):
        speaker = self.current.speaker
        self.current = self.task = None
        speaker.publish()
        self.kick()

    async def interrupt(self):
        """Reserve the next turn for a live intercom request."""
        self.paused += 1
        try:
            if self.current:
                self.current.speaker.error = "Interrupted by live Talk"
                await self._cancel()
        finally:
            self.paused -= 1
            asyncio.get_running_loop().call_soon(self.kick)

    async def _cancel(self):
        task = self.task
        if task:
            if not task.cancelling():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def stop(self, speaker=None):
        cancelled = {job.speaker for job in self.pending if speaker is None or job.speaker is speaker}
        self.pending = deque(job for job in self.pending if job.speaker not in cancelled)
        for target in cancelled:
            target.publish()
        if self.current and (speaker is None or self.current.speaker is speaker):
            await self._cancel()

    @staticmethod
    def _check(job):
        if (job.speaker.target() != (job.camera, job.revision, job.route)
                or asyncio.get_running_loop().time() >= job.expires):
            raise ValueError("Stale announcement")

    async def _play(self, job):
        speaker = job.speaker
        session = None
        failure = "Speaker unavailable or selection changed"
        try:
            speaker.error = None
            speaker.publish()
            self._check(job)
            failure = ("Check the TTS provider and audio format" if job.media_id.startswith(TTS)
                       else "Check the audio file and FFmpeg (45 seconds, 8 MiB maximum)")
            async with asyncio.timeout(25):
                pcm = await speaker.load(job.media_id)
            failure = "Speaker unavailable or selection changed"
            self._check(job)
            failure = "Could not connect to the camera speaker"
            if self.c.talk_session:
                raise TalkError("talk_busy")
            session = TalkSession(self.c, job.camera, self, None, job.revision)
            self.c.talk_session = session
            await session.start()
            failure = "Speaker audio interrupted"
            loop = asyncio.get_running_loop()
            deadline = loop.time()
            for offset in range(0, len(pcm), BLOCK * 2):
                if speaker.camera() is not job.camera:
                    raise ValueError("Camera removed")
                packet = encode(pcm[offset:offset + BLOCK * 2], job.route[1], speaker.volume_level)
                await session.send_audio(packet)
                # Avoid sending a burst if the event loop or recorder stalled.
                deadline = max(deadline + BLOCK / RATE, loop.time())
                await asyncio.sleep(deadline - loop.time())
        except TalkError as err:
            speaker.error = str(err)
        except Exception:
            # Don't put user messages, signed media identifiers or recorder replies in state/logs.
            speaker.error = failure
        finally:
            if session:
                await session.close()
