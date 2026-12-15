# PTZ and lens controls

Open one live camera with PTZ support. The bridge sends timed commands through the recorder's PTZ proxy. Some cameras support movement but lack presets, focus or iris control.

## Use the pad

1. In the card editor choose **General → PTZ controls**. Select **Show PTZ button and open pad** or **Show PTZ button only**.
2. Use **PTZ** in the video window to open or close the pad. Both full and mini views place direction, home and zoom over the image.
3. On the full card use the controls below the video for speed, **Set home**, available presets, focus and iris.

If the mini card lacks a PTZ button, check both YAML settings. `show_controls: false` hides the pad even when `controls_mode: always` is present.

```yaml
type: custom:ha-hikvision-bridge-card
card_mode: mini
auto_discover: true
show_controls: true
controls_mode: toggle
```

## Understand home and presets

**Set home** establishes a reference for relative pan, tilt and zoom counters. **Return home** estimates reverse movements from recorded commands. It cannot measure absolute lens position. After a preset, external movement or an interrupted command, check the view and set a fresh reference. A stored preset belongs to the camera and must already exist.

Holding a direction queues another movement after the previous request completes. Releasing prevents repeats. The current pulse can finish. The card bounds PTZ duration to 100–5,000 ms. Bridge movement and lens actions accept timed pulses of 1–5,000 ms.

## Automation example

This action **moves** channel 1 to preset 2. Check the channel and preset before running it. Include `entry_id` if that channel exists on more than one recorder.

```yaml
action: ha_hikvision_bridge.goto_preset
data:
  channel: "1"
  preset: 2
```

When automating `ptz_return_to_center`, preserve the `identity_revision` from the camera at the time the reference was established. See the [action reference](services.md). For unavailable controls, inspect `ptz_supported`, `ptz_unsupported_reason`, `online` and `identity_uncertain` on the live camera.
