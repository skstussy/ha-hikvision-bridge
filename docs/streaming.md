# Live video

Test a single camera first. The bridge supplies a camera entity and Home Assistant delivers the player. A dashboard needs only the entity ID.

```yaml
type: picture-entity
entity: camera.front_yard
camera_view: live
```

## Channel Zero grid

A compatible NVR can combine the cameras into a single video feed. [Hikvision calls this Channel Zero](https://enpinfo.hikvision.com/hkwsen/unzip/20230109114543_28829_doc/GUID-15692715-AE41-45F4-A064-16A438E9A2DE.html). The feature is optional. The default grid uses separate streams.

**Check who can view the whole grid before enabling it.** The composite shows the recorder's entire configured layout, including feeds omitted from a dashboard. Individual camera visibility rules cannot hide part of an encoded picture.

1. Verify that the NVR supplies Channel Zero and note the camera order, rows and columns in its live view settings. The bridge never enables encoding or changes the recorder layout.
2. In **Settings → Devices & services → HA Hikvision Bridge**, open the recorder's options. Enable **Expose Channel Zero camera (001)** and save. The integration reloads and adds a camera on the recorder device. Its stream uses the recorder credentials already in Home Assistant.
3. In the full card editor set **Grid video source** to **Channel Zero**. Set **Channel Zero tile order** to match the recorder. For eight channels in a three-by-three grid with an empty bottom-right tile, add these lines to the card YAML.

```yaml
grid_source: channel_zero
channel_zero_layout: "1,2,3/4,5,6/7,8,0"
```

Separate rows with a slash and columns with commas. Use 0 for a blank cell. Equal-sized cells are supported. Leave the order empty for a square layout in ascending channel order. Confirm the numbered overlay matches the picture before using it. Select a tile to open the corresponding individual camera. The composite stays muted and is excluded from PTZ, playback controls and Sentinel microphone selection.

Select **Individual streams** to switch back for this session. The card also falls back for mixed recorders, playback, a missing composite entity, invalid tile order, or a stream that fails to start within 20 seconds. Use individual streams for asymmetric layouts. To return permanently, set `grid_source: individual`.

## Profile and mode

The **profile** selects an encoded stream on the recorder. The bridge prefers `sub` by default where available. Try it for a multi-camera grid. Select `main` when detail matters more than bandwidth. Check `available_stream_profiles`, `stream_profile`, `stream_id` and the reported resolution on the camera.

The **mode** selects a source for the Home Assistant player.

| Mode | Live source |
| --- | --- |
| `rtsp_direct` (default), `webrtc_direct` | Prefer the recorder's direct RTSP path with unicast requested. |
| `rtsp`, `webrtc` | Prefer the standard recorder RTSP path. |
| `snapshot` | Request still JPEG images. The live image refreshes periodically and has no sound. |

Both RTSP paths use the recorder host. The recorder can send RTSP to Home Assistant while Home Assistant delivers WebRTC to the browser. **More → Stream mode** shows the requested mode and confirms WebRTC when incoming video statistics are available. **Unconfirmed** can appear even with working video. **More → Stream quality** compares the reported profiles without starting video for each camera.

The companion card follows the bridge with `stream_mode: auto` and `stream_channel: auto`. Explicit preferences are applied on first selection in a card instance. Changing the shared profile can reconnect other viewers.

## Automatic fullscreen HD

To keep other viewers on their current stream, the bridge can provide a separate live main-stream camera for each channel. This is optional and disabled by default. **Review user access to the additional camera entities.** They can be viewed independently of the card.

1. Open the recorder options in **Settings → Devices & services → HA Hikvision Bridge**. Enable **Expose separate main-stream cameras for fullscreen HD** and save. The integration reloads.
2. In the companion card editor enable **Automatic fullscreen HD**, or add `fullscreen_hd: true` to the card YAML.
3. Enter fullscreen from a live single-camera sub-stream. The card uses a uniquely matched main-stream camera and returns to the normal player on exit. If the main stream is missing or stalls, the normal player is used. The card leaves grid, snapshot and playback views alone.

Main-stream playback can require more network capacity and browser codec support. The option leaves the recorder's encoding settings unchanged.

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
