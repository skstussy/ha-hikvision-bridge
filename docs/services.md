# Actions and events

The bridge registers 30 actions under `ha_hikvision_bridge`. In **Developer Tools → Actions**, select an action to see its fields or use YAML mode. The [service descriptions](https://github.com/skstussy/ha-hikvision-bridge/blob/main/custom_components/ha_hikvision_bridge/services.yaml) list options and examples.

## Address the right device

- Stream and playback actions use a camera `entity_id` such as `camera.front_yard`.
- Movement, individual audio and video actions use `channel`, for example `"1"`. Add `entry_id` if multiple recorders expose the same channel.
- `audio_sentinel` targets a recorder. Include `entry_id` whenever more than one recorder is configured. Use `channels` for a list of channel numbers or `all`.
- User-initiated camera actions require control permission. Recorder-wide Sentinel, sample injection, clip summaries and runtime overrides require an administrator for interactive calls. Trusted paths are configured in [integration options](configuration.md).

## Live video and recordings

| Action | Input and effect |
| --- | --- |
| `set_stream_profile` | `profile` selects `main` or `sub` on the camera. |
| `set_stream_mode` | `mode` selects `rtsp`, `rtsp_direct`, `webrtc`, `webrtc_direct` or `snapshot`. |
| `playback_seek` | `timestamp` requests a recording on the camera. Include a time zone. |
| `playback_stop` | Restore the camera's live source. |

See [live video](streaming.md) and [playback](playback.md) for examples. Read the camera state for results. Clients should use the camera player and keep recorder URLs private.

## Movement and lens

| Action | Purpose |
| --- | --- |
| `ptz` | Apply a timed pan or tilt movement. |
| `zoom` | Move the zoom lens for a specified duration. |
| `focus`, `iris` | Apply a timed adjustment where the device supports it. |
| `goto_preset` | Recall an existing camera preset by number. |
| `ptz_return_to_center` | Reverse estimated movement using a `state` mapping of axis counters. Pass the stored `identity_revision` to check the reference still belongs to this camera. |

Use timed commands for [PTZ](ptz.md). The bridge rejects `continuous: true` and `stop: true` on movement and lens actions.

## Sound

| Action | Purpose |
| --- | --- |
| `audio_sentinel` | Change recorder monitoring, channels or sounds. Send [camera profiles](audio-sentinel.md#camera-profiles) in a separate call. |
| `audio_enable`, `audio_disable` | Enable or disable analytics on one channel. |
| `audio_start_stream`, `audio_stop_stream` | Start or stop a single FFmpeg audio stream. |
| `audio_enable_classifier`, `audio_disable_classifier` | Toggle individual classification separately from levels. |
| `audio_set_threshold` | Adjust detection settings for one channel. |
| `audio_recalibrate`, `audio_apply_calibration` | Refresh the ambient baseline or apply a calibration preset. |
| `audio_capture_clip` | Request a response containing buffer statistics. No audio file is returned. |
| `audio_ingest_samples` | Submit samples for analysis. Use `pcm16`, `uint8` or `normalized` explicitly. Auto mode treats integer batches as PCM16. |

This example stops Sentinel on a single-recorder installation and retains the saved selection. Streams started independently can continue. For starting, filtering and notification examples see [Audio Sentinel](audio-sentinel.md).

```yaml
action: ha_hikvision_bridge.audio_sentinel
data:
  enabled: false
```

## Optional video analysis

| Action | Purpose |
| --- | --- |
| `video_enable`, `video_disable` | Enable video analysis or disable it and stop the monitor. Enabling alone leaves the loop stopped. |
| `video_enable_classifier`, `video_disable_classifier` | Toggle classification independently of the monitor. |
| `video_set_threshold` | Configure labels, threshold, timing and runtime settings. |
| `video_start_monitor`, `video_stop_monitor` | Start or stop periodic snapshot checks. |
| `video_analyze_snapshot` | Request one check. Setting `classifier: false` disables classification and skips inference. |

Read the [runtime requirements](optional-runtimes.md) before enabling analysis.

## Events

In **Developer Tools → Events**, listen for `ha_hikvision_bridge_audio_detected` or `ha_hikvision_bridge_video_detected`. Use `entry_id` and `camera_key` to identify the source across recorders. For recorder-wide sound recognition, filter for `sentinel: true` and optionally a label such as `birdsong`. The [blueprint](https://github.com/skstussy/ha-hikvision-bridge/blob/main/blueprints/automation/audio_sentinel.yaml) can create local notifications or run actions of your choice.
