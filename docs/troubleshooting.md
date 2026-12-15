# Troubleshooting

First check which layer is failing. Open the camera entity in Home Assistant, then compare it with the dashboard card. A card cannot restore an entity Home Assistant failed to load.

## Only one camera works

1. In **Settings → Devices & services**, open the recorder. Count its expected enabled camera entities. Discovery can populate device information even when camera setup fails.
2. In **Developer Tools → States**, check each camera for `entry_id`, `channel` and `stream_id`. An unavailable entity with `restored: true` may be left over from an earlier session.
3. Check **Settings → System → Logs** for `ha_hikvision_bridge` and camera setup errors. If the traceback mentions deprecated `via_device`, use the bridge with the registry fix introduced in 1.2.0b2 or later and restart Home Assistant. Keep the existing entry.
4. For a single offline camera, check that its recorder channel and profile are enabled. For `identity_uncertain`, follow the [identity checks](configuration.md).

## Cards show configuration errors after an upgrade

Hard-refresh the browser and reopen the card editor to check the loaded version. Confirm there is only one resource for `ha-hikvision-bridge-card.js`. Mixing a manual `/local/` copy with a HACS resource can load the wrong build. If the error persists, record the exact message before editing the card.

## The player refreshes or the dashboard scrolls back

Check for `snapshot` mode, which intentionally updates stills. Try [live video](streaming.md) on a built-in picture entity. Disable competing fixed stream preferences on other cards targeting the same camera. A normal status change should leave the player and scroll position intact. Note whether a camera switch, motion, a mini-card idle cycle or a playback request coincides with a reconnect.

## Mini card has no PTZ

Set **General → PTZ controls → Show PTZ button only** or open the pad by default. Inspect the saved YAML for `show_controls: false`. Return to live video and confirm [PTZ support](ptz.md). For clipped camera names, check the loaded card version and any fixed-height dashboard container.

## Playback shows an empty screen

An idle [Playback](playback.md) panel opens blank. Choose a known recording time and press **Play**. For an already requested clip, check the camera's `playback_error` and the recorder's clock and storage status.

## Incomplete alarm coverage

[Set up per-camera linkage](entities.md#set-up-motion-notifications) and [review daily counts](entities.md#review-the-last-30-days). Open **Alarms** and compare connection status, received messages and applied events. An input inventory and healthy storage can coexist with unreported alarm states. See [how to interpret the counters](entities.md#why-alarms-can-show-incomplete-coverage).

## Microphones are waiting or skipping audio

Check input age and frame counts first. If they advance, compare analysed and skipped windows a minute apart. Try fewer channels and check the worker timings. Recorder-wide analysis uses NumPy. Installing TensorFlow will not fix processing delays in this path. See [Sentinel diagnostics](audio-sentinel.md#check-processing-delays).

## Reporting an issue

Include Home Assistant, bridge and card versions, browser, recorder model and firmware, steps to reproduce, and a short redacted log excerpt. Remove passwords, URLs, tokens, serial numbers and personal footage. Use the [bridge issue tracker](https://github.com/skstussy/ha-hikvision-bridge/issues) for setup or entity problems and the [card issue tracker](https://github.com/skstussy/ha-hikvision-bridge-card/issues) for display problems.
