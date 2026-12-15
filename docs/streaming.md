# Live video

Test a single camera first. The bridge supplies a camera entity and Home Assistant delivers the player. A dashboard needs only the entity ID.

```yaml
type: picture-entity
entity: camera.front_yard
camera_view: live
```

## Profile and mode

The **profile** selects an encoded stream on the recorder. The bridge prefers `sub` by default where available. Try it for a multi-camera grid. Select `main` when detail matters more than bandwidth. Check `available_stream_profiles`, `stream_profile`, `stream_id` and the reported resolution on the camera.

The **mode** selects a source for the Home Assistant player.

| Mode | Live source |
| --- | --- |
| `rtsp_direct` (default), `webrtc_direct` | Prefer the recorder's direct RTSP path with unicast requested. |
| `rtsp`, `webrtc` | Prefer the standard recorder RTSP path. |
| `snapshot` | Request still JPEG images. The live image refreshes periodically and has no sound. |

Both RTSP paths use the recorder host. A WebRTC preference alone cannot guarantee WebRTC delivery. Browser, codecs and the Home Assistant stream environment matter. The companion card can follow the bridge with `stream_mode: auto` and `stream_channel: auto`. A fixed card preference can reapply a setting you change elsewhere.

## Change one camera

Run separately in **Developer Tools → Actions**. Replace the example entity ID.

```yaml
action: ha_hikvision_bridge.set_stream_profile
data:
  entity_id: camera.front_yard
  profile: main
```

```yaml
action: ha_hikvision_bridge.set_stream_mode
data:
  entity_id: camera.front_yard
  mode: rtsp_direct
```

Changing camera, source or [playback](playback.md) can reconnect the player. Routine state updates should preserve the live player and page position. If the view repeatedly resets, compare the built-in player with the companion card and check for a stale or duplicate card resource.

## Sound

Enable the speaker in the card to hear the selected feed when the profile and player support audio. In a grid the primary tile supplies sound. The card has no microphone uplink. [Audio Sentinel](audio-sentinel.md) runs separately on Home Assistant and can stay active while speakers are muted.
