"""Local tests for health, recording discovery and per-camera Sentinel configuration."""
import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

import voluptuous as vol
import yaml

import test_integration as t
from test_video import load_video_modules

model, = load_video_modules(("audio_model",))


class DashboardTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = t.IntegrationTests.asyncSetUp

    def connection(self):
        self.c.entities = {"camera.demo": self.entity}
        self.c.hass.data = {t.m.DOMAIN: {"A": self.c}}
        return Mock(), {"id": 1, "entity_id": "camera.demo", "day": "2026-04-01"}

    async def test_authorization_and_replacement(self):
        conn, msg = self.connection()
        conn.user.permissions.check_entity.return_value = False
        with self.assertRaises(PermissionError):
            await t.ws.async_handle_dashboard(self.c.hass, conn, msg)
        conn.user.permissions.check_entity.return_value = True
        self.c.recorder_mismatch = True
        await t.ws.async_handle_dashboard(self.c.hass, conn, msg)
        conn.send_error.assert_called_once()
        conn.send_result.assert_not_called()

    async def test_event_read_does_not_contact_recorder(self):
        conn, msg = self.connection()
        self.c._request_xml.reset_mock()
        self.c.motion_history = Mock(channels={"1": {}})
        self.c.motion_history.dashboard.return_value = {"total": 1, "events": [{"time": 1, "playback": 2}]}
        await t.ws.async_handle_dashboard(self.c.hass, conn, msg)
        self.assertEqual(conn.send_result.call_args.args[1]["motion"]["events"][0]["playback"], 2)
        self.c._request_xml.assert_not_awaited()

    async def test_changed_camera_cannot_return_old_day(self):
        conn, msg = self.connection()

        async def replaced(*args):
            self.c.data["cameras"][0]["identity_revision"] = "replaced"
            return {"windows": []}

        self.c.async_day_windows = replaced
        await t.ws.async_handle_dashboard(self.c.hass, conn, dict(msg, recordings=True))
        conn.send_error.assert_called_once()
        conn.send_result.assert_not_called()

    async def test_recording_ranges_use_same_clock_and_never_return_uris(self):
        conn, msg = self.connection()
        self.c.entry.options["playback_clock"] = "utc"
        self.responses["/ISAPI/ContentMgmt/search"] = t.CLIP.format(status="OK", hour="12")
        now = datetime(2026, 4, 1, 12, tzinfo=timezone.utc)
        with patch.object(t.m.dt_util, "now", return_value=now, create=True):
            await t.ws.async_handle_dashboard(self.c.hass, conn, dict(msg, recordings=True))
        result = conn.send_result.call_args.args[1]
        self.assertEqual(result["windows"], [(now.timestamp(), now.timestamp()+1800)])
        self.assertNotIn("rtsp", str(result))
        self.assertFalse(self.c._playback_debug_by_camera)
        self.assertIn("last_poll", self.c.data["nvr"])
        self.assertGreaterEqual(self.c.data["nvr"]["device_info_ms"], 0)

    async def test_wrong_track_never_becomes_playable(self):
        start = int(datetime(2026, 4, 1, 12, tzinfo=timezone.utc).timestamp())
        self.responses["/ISAPI/ContentMgmt/search"] = t.CLIP.format(status="OK", hour="12").replace(
            "/channel?", "/tracks/201?"
        )
        result = await self.c.async_recording_windows("1", start, start+3600)
        self.assertEqual(result, {"windows": [], "partial": True})
        with self.assertRaises(t.m.UpdateFailed):
            await self.c.async_recording_windows("1", start, start+90001)

    async def test_diagnostics_drop_raw_errors_and_reject_naive_clock(self):
        conn, msg = self.connection()
        self.responses["/ISAPI/System/time"] = "<Time><localTime>2026-04-01T12:00:00</localTime></Time>"
        self.responses["/ISAPI/ContentMgmt/search"] = RuntimeError("private recorder path")
        await t.ws.async_handle_diagnostics(self.c.hass, conn, msg)
        self.assertEqual(conn.send_result.call_args.args[1], {"clock_seconds": None, "search": "Unavailable"})

    async def test_empty_confirmed_search_is_distinct_from_incomplete_results(self):
        conn, msg = self.connection()
        for partial, expected in [(True, "Unavailable"), (False, "No clips in the last hour")]:
            self.c.async_recording_windows = AsyncMock(return_value={"windows": [], "partial": partial})
            await t.ws.async_handle_diagnostics(self.c.hass, conn, msg)
            self.assertEqual(conn.send_result.call_args.args[1]["search"], expected)

    async def test_camera_threshold_does_not_affect_other_microphones(self):
        self.c.data["cameras"] = [{"id": "1"}, {"id": "2"}]
        self.c.entry.options["audio_sentinel_profiles"] = {
            "1": {"sounds": ["speech","cough"], "thresholds": {"speech": 0.9, "cough": 0.4}}
        }
        sentinel = t.m.AudioSentinel(self.c)
        for cam in ("1","2"):
            self.c.audio.ensure_camera(cam)
            session = {"state": self.c.audio.get_state(cam), "cooldown": {}}
            sentinel.sessions[cam] = session
            self.addCleanup(sentinel._cancel_expiry, session)
            sentinel._publish(cam, session, {"speech": 0.8, "cough": 0.5})
        reports = [call.args[1] for call in self.c.hass.bus.async_fire.call_args_list if call.args[0].endswith("audio_detected")]
        self.assertEqual([(r["channel"],r["label"],r["threshold"]) for r in reports],
                         [("1","cough",0.4), ("2","speech",0.7)])
        sentinel.select_sounds(["dog_bark"])
        self.assertTrue(sentinel.sessions["1"]["state"]["classifier_current"])
        self.assertFalse(sentinel.sessions["2"]["state"]["classifier_current"])

    def test_blueprint_covers_every_sound(self):
        source = (Path(__file__).parents[1]/"blueprints/automation/audio_sentinel.yaml").read_text("utf-8")
        document = yaml.safe_load(source.split("mode: parallel")[0])
        labels = document["blueprint"]["input"]["sounds"]["selector"]["select"]["options"]
        self.assertCountEqual(labels, model.SOUNDS.keys())


class ProfileServiceTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = t.release.ServiceTests.asyncSetUp

    async def test_profiles_validate_atomically_and_inherit(self):
        handler, schema = self.registered["audio_sentinel"]
        self.coordinator.sentinel = NS(lock=asyncio.Lock(), sounds={"speech"}, select_sounds=Mock())
        self.hass.config_entries = NS(async_update_entry=Mock())
        self.hass.auth = NS(async_get_user=AsyncMock(return_value=NS(is_admin=True, is_active=True)))

        async def save(profiles):
            await handler(NS(context=NS(user_id="user"), service="audio_sentinel",
                             data=schema({"sound_profiles": profiles})))

        profile = {"sounds":["speech"],"thresholds":{"speech":0.84}}
        for bad in (True, 0, 1.1, float("nan")):
            with self.assertRaises(vol.Invalid):
                await save({"1": dict(profile, thresholds={"speech":bad})})
        for bad in ({"1": profile, "9":"inherit"}, {"1":dict(profile,sounds=["cough"])}, {"1":{"sounds":[]}}):
            with self.assertRaises(t.release.services.ServiceValidationError):
                await save(bad)
        update = self.hass.config_entries.async_update_entry
        update.assert_not_called()
        await save({"1":profile})
        self.coordinator.entry.options = update.call_args.kwargs["options"]
        self.assertEqual(self.coordinator.entry.options, {"audio_sentinel_profiles":{"1":profile}})
        await save({"1":"inherit"})
        self.assertEqual(update.call_args.kwargs["options"], {})
