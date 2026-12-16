"""Exercise the real bridge code without a recorder or a microphone."""
import asyncio
import base64
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch
from xml.etree import ElementTree as ET

import test_integration as t

talk = t.m.talk
PROXY_PATH = "/ISAPI/ContentMgmt/InputProxy/channels"
PROXY = t.PROXY.replace("</online>", "</online><twoWayAudioChannelIDList>"
                        "<twoWayAudioChannelID>1001</twoWayAudioChannelID></twoWayAudioChannelIDList>")


def output(route, ch=None, codec="G.711ulaw"):
    link = "" if not ch else (f"<videoInputChannelList><videoInputChannel><enabled>true</enabled>"
                              f"<videoInputChannelID>{ch}</videoInputChannelID></videoInputChannel></videoInputChannelList>")
    return (f"<TwoWayAudioChannel><id>{route}</id><enabled>false</enabled>"
            f"<audioCompressionType>{codec}</audioCompressionType>{link}</TwoWayAudioChannel>")


def inventory(*items):
    return '<TwoWayAudioChannelList xmlns="urn:demo">' + ''.join(items) + '</TwoWayAudioChannelList>'


def garage_output():
    return ('<TwoWayAudioChannel xmlns="urn:nvr"><id>8008</id><enabled>false</enabled>'
            '<audioCompressionType>G.711ulaw</audioCompressionType>'
            '<associateVideoInputs><enabled>true</enabled><videoInputChannelList>'
            '<videoInputChannelID>8</videoInputChannelID></videoInputChannelList>'
            '</associateVideoInputs></TwoWayAudioChannel>')


class TalkTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await t.IntegrationTests.asyncSetUp(self)
        self.c.sentinel = t.m.AudioSentinel(self.c)
        self.responses[PROXY_PATH] = PROXY
        self.responses[talk.PATH] = inventory(output(1), output(1001, 1))
        await self.c.async_request_refresh()
        self.c.entities = {"camera.gate": self.entity}
        self.c.hass.data = {t.m.DOMAIN: {"A": self.c}}
        self.c.hass.async_create_task = asyncio.create_task
        self.c._send_put_xml = AsyncMock(return_value="<TwoWayAudioSession/>")
        self.c.use_https = False
        self.c.digest = Mock()
        self.c.digest.build.return_value = "Digest example"
        self.conn = Mock()
        self.msg = dict(id=1, entity_id="camera.gate", session="a"*32,
                        revision=self.c.media_camera("1")["identity_revision"])
        self.writer = Mock(drain=AsyncMock(), is_closing=Mock(return_value=False))
        self.reader = NS(readuntil=AsyncMock(return_value=b"HTTP/1.1 200 OK\r\n\r\n"), at_eof=lambda: False)
        self.dial = self.enterContext(patch.object(talk.asyncio, "open_connection", AsyncMock(return_value=(self.reader, self.writer))))
        self.addAsyncCleanup(self.cleanup_session)

    async def cleanup_session(self):
        if self.c.talk_session:
            await self.c.talk_session.close()

    async def send(self, action, conn=None, **kwargs):
        await t.ws.async_handle_talk(self.c.hass, conn or self.conn, {**self.msg, "action": action, **kwargs})

    def test_eight_channel_mapping_excludes_local_and_unknown(self):
        root = ET.fromstring(inventory(output(1), *(output(i*1001, i, "G.711ulaw" if i in (1, 2, 4, 8) else "UNKOWN")
                                                   for i in range(1, 9))))
        self.assertEqual(talk.routes(root), {str(i): (str(i*1001), "g.711ulaw") for i in (1, 2, 4, 8)})

    def test_no_broadcast_ambiguous_or_disabled_mapping(self):
        for xml in (inventory(output(1)), inventory(output(1, 1), output(2, 1)),
                    inventory(output(1, 1), output(1, 2)), inventory(output(1, 1)).replace("true", "false"),
                    inventory(output(1, 1)).replace("</videoInputChannel>", "<videoInputChannelID>2</videoInputChannelID></videoInputChannel>")):
            self.assertEqual(talk.routes(ET.fromstring(xml)), {})

    async def test_discovery_denied_does_not_affect_video_or_leave_target(self):
        self.assertTrue(self.entity.extra_state_attributes["talkback_supported"])
        self.responses[talk.PATH] = TimeoutError()
        await self.c.async_request_refresh()
        self.assertTrue(self.entity.available)
        self.assertFalse(self.entity.extra_state_attributes["talkback_supported"])
        await self.send("start")
        self.dial.assert_not_awaited()

    async def test_requires_proxy_evidence(self):
        self.responses[PROXY_PATH] = t.PROXY
        await self.c.async_request_refresh()
        self.assertNotIn("talk_route", self.c.media_camera("1"))

    async def test_permission_revision_and_playback_gate(self):
        self.conn.user.permissions.check_entity.return_value = False
        with self.assertRaises(PermissionError):
            await self.send("start")
        self.conn.user.permissions.check_entity.return_value = True
        await self.send("start", revision="stale")
        self.entity._playback_active = True
        await self.send("start")
        self.c._send_put_xml.assert_not_awaited()
        self.assertIsNone(self.c.talk_session)

    async def test_changed_route_and_busy_speaker_are_not_opened(self):
        for xml in (inventory(output(777, 1)), inventory(output(1001, 1)).replace("false", "true")):
            self.responses[talk.PATH] = xml
            await self.send("start")
            self.c._send_put_xml.assert_not_awaited()
            self.assertIsNone(self.c.talk_session)

    async def test_garage_proxy_and_session_used_for_every_request(self):
        self.responses[PROXY_PATH] = PROXY.replace("<id>1", "<id>8").replace(">1001<", ">9<")
        self.responses["/ISAPI/Streaming/channels"] = t.STREAMS.replace(">10", ">80")
        self.responses[talk.PATH] = inventory(output(1), garage_output())
        path = talk.PATH + "/9"
        self.responses[path] = garage_output()
        await self.c.async_request_refresh()
        camera = t.camera.HikvisionCameraEntity(self.c, "TEST", "8")
        self.c.entities = {"camera.garage": camera}
        self.msg.update(entity_id="camera.garage", revision=self.c.media_camera("8")["identity_revision"])
        self.c._send_put_xml.side_effect = [
            '<TwoWayAudioSession xmlns="urn:nvr"><sessionId>456</sessionId></TwoWayAudioSession>', ""]
        await self.send("start")
        self.conn.send_result.assert_called_once_with(1, {"codec": "g.711ulaw"})
        self.assertEqual(self.c._send_put_xml.await_args.args, (path + "/open", None))
        upload = path + "/audioData?sessionId=456"
        self.c.digest.build.assert_called_with("PUT", upload)
        self.assertTrue(self.writer.write.call_args.args[0].startswith(f"PUT {upload} HTTP/1.1".encode()))
        await self.send("stop")
        self.assertEqual(self.c._send_put_xml.await_args.args, (path + "/close?sessionId=456", None))

    async def test_proxy_rejects_wrong_camera_codec_id_busy_or_unreadable_detail(self):
        self.responses[PROXY_PATH] = PROXY.replace(">1001<", ">2<")
        await self.c.async_request_refresh()
        for detail, code in [
            (output(1001, 8), "talk_mapping"), (output(1001, 1, "G.711alaw"), "talk_mapping"),
            (output(999, 1), "talk_mapping"), (output(1001), "talk_mapping"),
            (output(1001, 1).replace("false", "true"), "talk_busy"),
            (RuntimeError("private detail"), "talk_mapping"),
        ]:
            self.responses[talk.PATH + "/2"] = detail
            await self.send("start")
            self.conn.send_error.assert_called_with(1, code, talk.TalkError.messages[code])
            self.c._send_put_xml.assert_not_awaited()
            self.assertIsNone(self.c.talk_session)
        self.dial.assert_not_awaited()

    async def test_shared_or_ambiguous_proxy_does_not_offer_speakers(self):
        for proxy in (PROXY.replace("1001", "2/other"),
                      PROXY.replace("</twoWayAudioChannelIDList>", "<twoWayAudioChannelID>3</twoWayAudioChannelID></twoWayAudioChannelIDList>"),
                      "<channels>"+PROXY+PROXY.replace("<id>1", "<id>2")+"</channels>"):
            self.responses[PROXY_PATH] = proxy
            await self.c.async_request_refresh()
            self.assertNotIn("talk_route", self.c.media_camera("1"))

    async def test_bad_session_id_released_without_forwarding(self):
        self.c._send_put_xml.side_effect = ["<TwoWayAudioSession><sessionId>x&amp;y</sessionId></TwoWayAudioSession>", ""]
        await self.send("start")
        self.dial.assert_not_awaited()
        self.assertEqual(self.c._send_put_xml.await_args.args[0], talk.PATH + "/1001/close")
        self.assertIsNone(self.c.talk_session)

    async def test_raw_audio_owner_binding_and_close(self):
        await self.send("start")
        self.assertIsNone(self.c.sentinel.summary()["talkback_channel"])
        self.conn.send_result.assert_called_once_with(1, {"codec": "g.711ulaw"})
        path = talk.PATH + "/1001/"
        self.assertEqual(self.c._send_put_xml.await_args.args[0], path+"open")
        request = self.writer.write.call_args.args[0]
        self.assertTrue(request.startswith(("PUT "+path+"audioData HTTP/1.1").encode()))
        self.assertIn(b"Content-Length: 0", request)
        self.assertNotIn(b"chunked", request)
        other = Mock()
        await self.send("stop", conn=other)
        await self.send("audio", session="b"*32, audio="bad")
        await self.send("start")
        other.send_error.assert_called_once()
        self.writer.close.assert_not_called()
        payload = b"\xff"*1024
        await self.send("audio", audio=base64.b64encode(payload).decode())
        self.assertEqual(self.c.sentinel.summary()["talkback_channel"], "1")
        self.assertFalse(self.c.sentinel.enabled)
        self.writer.write.assert_called_with(payload)
        await self.send("stop")
        self.assertIsNone(self.c.sentinel.summary()["talkback_channel"])
        self.assertTrue(self.c.sentinel._guard_speech("1", self.msg["revision"]))
        self.writer.close.assert_called_once()
        self.assertEqual(self.c._send_put_xml.await_args.args[0], path+"close")
        self.assertIsNone(self.c.talk_session)

    async def test_failed_upload_closes_route_without_transmitting(self):
        self.reader.readuntil.return_value = b"HTTP/1.1 403 Forbidden\r\n\r\n"
        await self.send("start")
        self.conn.send_error.assert_called_once()
        self.writer.write.assert_called_once()
        self.writer.close.assert_called_once()
        self.assertTrue(self.c._send_put_xml.await_args.args[0].endswith("/close"))

    async def test_fresh_digest_challenge_reopens_only_transport(self):
        first = Mock(drain=AsyncMock())
        reader = NS(readuntil=AsyncMock(return_value=(
            b'HTTP/1.1 401 Unauthorized\r\nWWW-Authenticate: Digest realm="a", nonce="new"\r\n\r\n')))
        self.dial.side_effect = [(reader, first), (self.reader, self.writer)]
        await self.send("start")
        self.c.digest.parse.assert_called_once_with('Digest realm="a", nonce="new"')
        first.close.assert_called_once()
        self.c._send_put_xml.assert_awaited_once()
        self.conn.send_result.assert_called_once()
        await self.send("stop")
        self.writer.close.assert_called_once()

    async def test_cancel_during_open_releases_route(self):
        self.c._send_put_xml.side_effect = [asyncio.CancelledError(), ""]
        with self.assertRaises(asyncio.CancelledError):
            await self.send("start")
        self.assertIsNone(self.c.talk_session)
        self.assertTrue(self.c._send_put_xml.await_args.args[0].endswith("/1001/close"))
        self.dial.assert_not_awaited()

    async def test_unload_releases_intercom(self):
        await self.send("start")
        self.c.entry_state = "unloading"
        await self.c.async_stop_alarm_stream()
        self.assertIsNone(self.c.talk_session)
        self.writer.close.assert_called_once()
        self.assertTrue(self.c._send_put_xml.await_args.args[0].endswith("/1001/close"))

    async def test_invalid_block_and_playback_end_session(self):
        for playing in (False, True):
            await self.send("start")
            self.entity._playback_active = playing
            await self.send("audio", audio="bad" if not playing else base64.b64encode(bytes(1024)).decode())
            self.assertIsNone(self.c.talk_session)
        self.assertEqual(self.writer.write.call_count, 2)

    async def test_inactivity_callback_closes_session(self):
        await self.send("start")
        session = self.c.talk_session
        self.assertLessEqual(session.timer.when()-asyncio.get_running_loop().time(), 2)
        session.expire()
        await asyncio.sleep(0)
        self.assertIsNone(self.c.talk_session)
        self.writer.close.assert_called_once()
