# HA Hikvision Bridge 1.2.0b1

This prerelease is for testing with [Bridge Card 1.7.0b1](https://github.com/skstussy/ha-hikvision-bridge-card/releases/tag/1.7.0b1). Live hardware and optional AI runtimes still need validation.

## Before upgrading

1. Back up Home Assistant and record the versions you currently use. Use a test instance where possible.
2. Enable prereleases for both repositories in HACS. Install Bridge 1.2.0b1 and restart Home Assistant.
3. Check the integration and camera availability, then upgrade the card and refresh the dashboard.

## Changes since 1.1.50

- Camera commands check recorder and channel identity. Timed lens cleanup checks for replacements even after authentication retries.
- Playback searches respect camera tracks, clip boundaries and time zones. A lost stream detaches its player and invalidates pending seeks.
- Missing alarm coverage and inconsistent disk measurements stay unknown. Monitoring clears stale detections after disable.
- Optional snapshot classification adds video sensors, events and per-camera settings. Audio classification can use YAMNet with a signal processing fallback.

## Compatibility and rollback

Use camera entities for playback. Older clients that relied on URL responses must switch to the Home Assistant camera player. Supply `entry_id` when channels overlap. Some older entries without a verified recorder identity require reconfiguration. Monitor settings are temporary and may need to be reapplied after restart.

HACS does not install Ultralytics or TensorFlow. Check the [runtime requirements](https://github.com/skstussy/ha-hikvision-bridge/blob/1.2.0b1/README.md#optional-ai-runtime) before enabling inference. Models may require a separate download.

The offline suite covers 234 backend cases using simulated Home Assistant, recorder and model interfaces. For rollback, restore the previous versions of both components, restart Home Assistant and reload the dashboard. Use your backup if configuration changes also need to be reversed.
