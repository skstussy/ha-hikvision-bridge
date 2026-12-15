"""Rolling local-day motion counts and replay instants. No video or credentials."""

from __future__ import annotations

from bisect import bisect_left
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from math import ceil
from statistics import median

from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

DAYS = 30
PAGE_SIZE = 12
QUIET_SECONDS = 30
# Some recorders send only post 1, even for consecutive packets in one burst.
FIRST_POST_GAP_SECONDS = 10


def motion_store(hass, entry_id):
    return Store(hass, 1, f"{DOMAIN}.motion.{entry_id}", private=True, atomic_writes=True)


def sentinel_store(hass, entry_id):
    return Store(hass, 1, f"{DOMAIN}.sentinel.{entry_id}", private=True, atomic_writes=True)


def _identity(camera):
    # Never store the actual camera serial or IP address.
    for key in ("_verified_serial", "serial_number", "_verified_ip", "ip_address"):
        if camera.get(key):
            return sha256(str(camera[key]).encode()).hexdigest()
    return None


def _slot(local):
    return (local.hour * 60 + local.minute) // 5


class DailyHistory:
    """One store per config entry. Individual event times stay out of HA state."""

    days_key = "motion_days"
    last_key = "last_motion_at"

    def __init__(self, store):
        self.store = store
        self.channels = {}
        self.summaries = {}
        self._pending = False
        self.loaded = False

    async def async_load(self):
        if self.loaded:
            return
        saved = await self.store.async_load() or {}
        self.channels = saved.get("channels", {})
        for cam in self.channels.values():
            for row in cam["days"].values():
                row["coverage"] = int(row["coverage"], 16)
        self.loaded = True

    def _snapshot(self):
        self._pending = False
        # Keep the mutable arrays out of the storage worker's snapshot.
        channels = {}
        for key, cam in self.channels.items():
            if not cam["identity"]:
                continue
            # Each day has 288 five-minute slots. JSON encoders can reject
            # integers wider than 64 bits, so persist the mask as hex.
            days = {
                day: {
                    "coverage": format(row["coverage"], "x"),
                    **self._snapshot_events(row),
                }
                for day, row in cam["days"].items()
            }
            channels[key] = {**cam, "days": days}
        return {"channels": channels}

    def _snapshot_events(self, row):
        return {"events": row["events"].copy(), "recorder": row.get("recorder", {}).copy()}

    def _changed(self):
        if not self._pending:
            self._pending = True
            self.store.async_delay_save(self._snapshot, 30)

    async def async_flush(self):
        if self._pending:
            await self.store.async_save(self._snapshot())

    def forget(self, channel):
        self.summaries.pop(channel, None)
        if self.channels.pop(channel, None) is not None:
            self._changed()

    def observe(self, cameras, connected, now):
        """Sample coverage on normal polls, including quiet days and midnight."""
        for key in self.channels.keys() - cameras.keys():
            self.forget(key)
        for key, camera in cameras.items():
            if camera.get("identity_uncertain"):
                self.forget(key)
                continue
            identity = _identity(camera)
            if key in self.channels and self.channels[key]["identity"] != identity:
                self.forget(key)
            cam = self.channels.setdefault(key, {"identity": identity, "days": {}, "last": None})
            monitoring = self._monitoring(key, connected) and camera.get("online") is not False and not camera.get("control_offline")
            if monitoring:
                self._cover(cam, now)
            self._summarize(key, now, monitoring)

    def _monitoring(self, channel, connected):
        return connected

    def _cover(self, cam, now):
        day = cam["days"].setdefault(now.date().isoformat(), {"events": [], "coverage": 0})
        bit = 1 << _slot(now)
        if not day["coverage"] & bit:
            day["coverage"] |= bit
            self._changed()
        return day

    def _count(self, day):
        return len(day["events"])

    def _by_now(self, day, date, now):
        cutoff = datetime.combine(date, now.timetz()).replace(second=0, microsecond=0)
        return bisect_left(day["events"], (cutoff + timedelta(minutes=1)).timestamp())

    def _summarize(self, channel, now, monitoring):
        cam = self.channels[channel]
        today = now.date()
        first = (today - timedelta(days=DAYS - 1)).isoformat()
        for key in list(cam["days"]):
            if key < first:
                del cam["days"][key]
                self._changed()
        if cam["last"] is not None and cam["last"] < datetime.combine(
            today - timedelta(days=DAYS - 1), datetime.min.time(), tzinfo=now.tzinfo
        ).timestamp():
            cam.update(last=None, open=False)
            self._changed()
        rows, samples = [], []
        for offset in range(DAYS):
            date = today - timedelta(days=offset)
            key = date.isoformat()
            day = cam["days"].get(key)
            count = self._count(day) if day else None
            slots = 288 if offset else _slot(now) + 1
            covered = bool(day and day["coverage"].bit_count() >= ceil(slots * .95))
            rows.append({"date": key, "count": count, "complete": covered})
            if covered and offset in (7, 14, 21, 28):
                samples.append(self._by_now(day, date, now))
        typical = median(samples) if len(samples) >= 3 else None
        count = rows[0]["count"]
        threshold = max(ceil(typical * 1.5), ceil(typical + 3)) if typical is not None else None
        self.summaries[channel] = {
            self.days_key: rows, "monitoring": monitoring, "sample_days": len(samples),
            "typical_by_now": typical, "unusual_threshold": threshold,
            "more_than_usual": threshold is not None and count is not None and count >= threshold,
            self.last_key: datetime.fromtimestamp(cam["last"], timezone.utc).isoformat()
            if cam["last"] is not None else None,
        }

    def dashboard(self, channel, day):
        """Bound dashboard traffic, retaining full counts and the existing history pager."""
        page = self.page(channel, day, 0)
        if page is None:
            return None
        row = self.channels[channel]["days"][day]
        return {"total": page["total"], "events": [self._event(row, item) for item in row["events"][-512:]]}

    def page(self, channel, day, offset):
        if day not in {row["date"] for row in self.summaries.get(channel, {}).get(self.days_key, ())}:
            return None
        row = self.channels[channel]["days"].get(day)
        if row is None:
            return None
        events = row["events"]
        end = max(0, len(events) - offset)
        return {"day": day, "total": self._count(row), "offset": offset,
                "events": [self._event(row, item) for item in events[max(0, end - PAGE_SIZE):end][::-1]]}


class MotionHistory(DailyHistory):
    def _event(self, row, stamp):
        return {"time": stamp, "playback": row.get("recorder", {}).get(str(stamp), stamp)}

    def close_event(self, channel):
        cam = self.channels.get(channel)
        if cam and cam.get("open"):
            cam["open"] = False
            self._changed()

    def report(self, channel, received, active, post=None, event_time=None):
        cam = self.channels.get(channel)
        if cam is None:
            return
        if not active:
            self.close_event(channel)
            return
        now = dt_util.as_local(datetime.fromisoformat(received))
        stamp = int(now.timestamp())
        day = self._cover(cam, now)
        # A quiet gap bounds a burst even on devices that never send a stop.
        previous = cam.get("post")
        continuing = post and previous and post > previous
        restarted = post == 1 and previous and previous > 1
        gap = stamp - cam["last"] if cam["last"] is not None else None
        threshold = FIRST_POST_GAP_SECONDS if post == previous == 1 else QUIET_SECONDS
        if not cam.get("open") or restarted or gap is None or gap < 0 or (not continuing and gap >= threshold):
            events = day["events"]
            index = bisect_left(events, stamp)
            if index == len(events) or events[index] != stamp:
                events.insert(index, stamp)
                # Use the device clock for playback only if the offset is explicit
                # and close to the HA receipt time. Group days by HA local time.
                if event_time:
                    try:
                        device = datetime.fromisoformat(event_time.strip())
                        if device.tzinfo and abs(device.timestamp() - stamp) <= 900:
                            day.setdefault("recorder", {})[str(stamp)] = int(device.timestamp())
                    except (ValueError, OverflowError, OSError):
                        pass
        cam.update(last=stamp, open=True, post=post)
        self._changed()
        self._summarize(channel, now, True)


class SentinelHistory(DailyHistory):
    """Count emitted sound events. Limit detail storage even with continuous noise."""

    days_key = "sentinel_days"
    last_key = "last_sound_at"
    detail_limit = 512

    def _monitoring(self, channel, listening):
        return channel in listening

    def _snapshot_events(self, row):
        return {key: deepcopy(row[key]) for key in ("events", "labels", "slots") if key in row}

    def _count(self, day):
        return sum(day.get("labels", {}).values())

    def _by_now(self, day, date, now):
        return sum(count for slot, count in day.get("slots", {}).items() if int(slot) <= _slot(now))

    def _summarize(self, channel, now, monitoring):
        super()._summarize(channel, now, monitoring)
        today = self.channels[channel]["days"].get(now.date().isoformat(), {})
        self.summaries[channel]["sound_counts"] = dict(today.get("labels", {}))

    def record(self, channel, timestamp, label, confidence):
        cam = self.channels.get(channel)
        if cam is None:
            return
        now = dt_util.as_local(datetime.fromtimestamp(timestamp, timezone.utc))
        day = self._cover(cam, now)
        slot = str(_slot(now))
        for field, key in (("labels", label), ("slots", slot)):
            counts = day.setdefault(field, {})
            counts[key] = counts.get(key, 0) + 1
        # One analysis window may generate several labels with the same timestamp.
        events = day["events"]
        events.append([int(timestamp), label, confidence])
        del events[:-self.detail_limit]
        cam["last"] = int(timestamp)
        self._changed()
        self._summarize(channel, now, True)

    def _event(self, row, item):
        stamp, label, score = item
        return {"time": stamp, "playback": stamp, "label": label, "confidence": score}

    def page(self, channel, day, offset):
        result = super().page(channel, day, offset)
        if result is not None:
            row = self.channels[channel]["days"][day]
            result.update(retained=len(row["events"]), sound_counts=dict(row.get("labels", {})))
        return result
