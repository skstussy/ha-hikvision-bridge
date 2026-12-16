<p align="center">
  <img src="https://raw.githubusercontent.com/skstussy/ha-hikvision-bridge/main/IMG/applogo-small-ha-hikvision-bridge.png" width="320" alt="HA Hikvision Bridge">
</p>

# HA Hikvision Bridge

Connect a Hikvision NVR or DVR to Home Assistant. Watch live cameras, search recordings, move compatible PTZ cameras and use recorder events in automations. **Audio Sentinel** can listen for sounds on selected channels even when your dashboard is closed.

[Installation](docs/installation.md) · [Dashboard card](https://github.com/skstussy/ha-hikvision-bridge-card) · [Actions](docs/services.md) · [Troubleshooting](docs/troubleshooting.md) · [Releases](https://github.com/skstussy/ha-hikvision-bridge/releases)

**Stable release** · Pair [Bridge 1.2.0](docs/release-notes-1.2.0.md) with [Card 1.7.0](https://github.com/skstussy/ha-hikvision-bridge-card/releases). See the [fullscreen HD guide](docs/streaming.md#automatic-fullscreen-hd) to enable a separate main stream for each viewer.

Open **Alarms → Motion today** to compare camera counts, review the [30-day history](docs/entities.md#review-the-last-30-days) and jump to recordings. For a single-stream grid on supported recorders, see [Channel Zero](docs/streaming.md#channel-zero-grid).

**Two-way audio.** The bridge and card support [push-to-talk](docs/entities.md#two-way-audio) on cameras with a compatible recorder audio route. Both components need this update.

**Camera speakers.** Each compatible camera can also appear as a [Home Assistant speaker](docs/entities.md#camera-speakers). Use it in automations for announcements and local sound clips, or open **More → Camera speakers** in the updated card. Live Talk takes priority over queued announcements.

## Start with one camera

1. In HACS, add [this repository](https://github.com/skstussy/ha-hikvision-bridge) as an **Integration** and download it. Restart Home Assistant.
2. Go to **Settings → Devices & services → Add integration → HA Hikvision Bridge**. Enter the recorder address, web port and credentials. Home Assistant needs access to the recorder's ISAPI and video streams.
3. Open a camera from the new integration and check live video. For a simple dashboard, paste the example below and replace `camera.front_yard` with your entity ID.
4. For the grid, in-video controls, playback and microphone panel, install [HA Hikvision Bridge Card](https://github.com/skstussy/ha-hikvision-bridge-card) separately as a **Dashboard** repository.

```yaml
type: picture-entity
entity: camera.front_yard
camera_view: live
```

**Upgrading?** Back up Home Assistant. Update the integration first, restart, then update the card and hard-refresh the dashboard. Keep the existing recorder entry, resource and YAML. See the [1.2.0 upgrade notes](docs/release-notes-1.2.0.md) for older clients, recorder identity checks and rollback.

## What you can do

| Task | What to check |
| --- | --- |
| [Watch live video](docs/streaming.md) | Choose a main or sub-stream, or use JPEG snapshots. The Home Assistant player handles delivery to the browser. |
| [Move a camera](docs/ptz.md) | Use the recorder's PTZ proxy for timed movement, zoom and presets. Lens controls depend on hardware. |
| [Play a recording](docs/playback.md) | Select a time on a channel with stored footage. Seeking changes the source of that camera entity. |
| [Check alarms and storage](docs/entities.md) | Compare event stream connectivity with reported alarm states and disk measurements. Missing reports can leave coverage incomplete. |
| [Recognize sounds](docs/audio-sentinel.md) | Select microphones on one recorder and use the [notification blueprint](https://github.com/skstussy/ha-hikvision-bridge/blob/main/blueprints/automation/audio_sentinel.yaml) to act on a detection. |

Capabilities vary with recorder model, firmware, camera and account permissions. You can use the integration without the companion card.

## Try an action

Use **Developer Tools → Actions** in YAML mode. Run each example separately. Replace the camera ID and choose a timestamp inside a known recording. When idle, this first action selects the lower-bandwidth profile if the recorder provides one.

```yaml
action: ha_hikvision_bridge.set_stream_profile
data:
  entity_id: camera.front_yard
  profile: sub
```

Start playback at an explicit UTC time.

```yaml
action: ha_hikvision_bridge.playback_seek
data:
  entity_id: camera.front_yard
  timestamp: "2026-04-01T12:05:00Z"
```

Return that camera to live view.

```yaml
action: ha_hikvision_bridge.playback_stop
data:
  entity_id: camera.front_yard
```

For actions that take a channel number, specify `entry_id` when recorders share channels. Find it on the camera in **Developer Tools → States**. See the [action reference](docs/services.md) for permissions and examples.

## Optional AI runtime

Audio Sentinel starts **off**. It needs FFmpeg and uses NumPy, which the integration declares as a dependency. The first start downloads and verifies YAMNet weights unless already cached. Recognition runs locally without TensorFlow. Turning on the card speaker plays the selected feed only. Monitoring and notifications are separate choices.

The individual audio classifier and optional snapshot object detector have [separate runtime requirements](docs/optional-runtimes.md). HACS alone does not install TensorFlow or Ultralytics. Treat detections as estimates and review them before relying on an automation.

## Help and contributions

Read the [guides](docs/index.md) or [report an issue](https://github.com/skstussy/ha-hikvision-bridge/issues). Include versions, recorder model, firmware and a redacted error. Remove credentials, stream URLs, serial numbers and private images.

This project grew out of testing recorder proxy controls on real hardware and was developed with extensive generative AI assistance. Supporters receive priority consideration for bug reports and feature requests. [Ko-fi](https://ko-fi.com/skstussy43571) · [PayPal](https://www.paypal.com/donate/?hosted_button_id=G2PU9CH6A53HU) · [License](LICENSE)
