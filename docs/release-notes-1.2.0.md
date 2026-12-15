# HA Hikvision Bridge 1.2.0

**Draft for the stable release** · Changes since 1.1.50. Pair with [HA Hikvision Bridge Card 1.7.0](https://github.com/skstussy/ha-hikvision-bridge-card).

## Highlights

- **Audio Sentinel** recognizes 30 sound categories locally. Choose specific recorder channels or automatically include new ones. The saved selection and switch survive restarts. A [notification blueprint](https://github.com/skstussy/ha-hikvision-bridge/blob/main/blueprints/automation/audio_sentinel.yaml) connects detections to Home Assistant automations.
- **Camera setup** uses the recorder's device registry ID on newer Home Assistant versions, fixing a failure that could leave only the first camera available. Older registries retain the compatible link.
- **Alarm diagnostics** distinguish a connected stream from individual alarm reports. The counters and latest 50 message summaries show what the bridge received, applied or skipped. Missing disk measurements and unreported alarms stay unknown.
- **Playback and PTZ** check recorder and camera identity, handle recording boundaries and time zones, and discard obsolete playback requests. Timed lens adjustments are stopped by the bridge.
- **Optional snapshot detection** adds object classification actions, sensors and the `ha_hikvision_bridge_video_detected` event. This feature starts disabled and requires an independently provisioned [runtime](https://github.com/skstussy/ha-hikvision-bridge/blob/main/docs/optional-runtimes.md).

## Upgrade

1. Back up Home Assistant and record the installed bridge and card versions. Update the integration in HACS and restart Home Assistant.
2. Keep the existing recorder entry. Confirm each enabled camera has a current channel and can open live video. If a legacy entry needs identity verification, use **Reconfigure** with the original recorder serial.
3. Update the companion card if installed, keep your dashboard resource and YAML, then hard-refresh the dashboard.
4. Check automations and any existing Sentinel selection. New installations start with audio monitoring off. Existing enabled installations resume. A replacement camera on a selected channel is included.

## Compatibility and resource use

- Clients that consumed signed playback URLs must switch to Home Assistant camera entities. Stream credentials stay private. Use `entry_id` for ambiguous channel numbers. User actions require camera control permission, with administrator access for recorder-wide monitoring and trusted runtime changes.
- The integration declares NumPy. Recorder-wide Sentinel uses FFmpeg and downloads verified YAMNet weights on first use unless cached. It does not require TensorFlow. Budget for one audio stream per monitored channel. Start with two and compare analysed and skipped windows. [Setup and diagnostics](https://github.com/skstussy/ha-hikvision-bridge/blob/main/docs/audio-sentinel.md).
- An individual audio classifier can fall back to signal heuristics. Optional video monitor settings are held in memory and may need to be reapplied after restart. Detection results can be wrong.
## Changes since 1.2.0b4

- Deselecting microphones releases every Sentinel-owned stream even if another stop fails. An unconfirmed stop stays visible until cleanup succeeds. Repeated stops leave replacement streams alone.
- A stalled classifier clears current sound indications after 15 seconds and keeps the last event for reference. A damaged model cache triggers a fresh download with the same integrity checks.
- For custom templates, read `frames_ingested`, `sample_count` and `native_stream_last_audio` from **Audio Stream Status**. The other audio sensors no longer repeat these rapidly changing attributes.
- The integration includes square camera and bridge icons for Home Assistant.

## Rollback

Restore the previous integration and card versions together. Restart Home Assistant and hard-refresh the dashboard. Restore the pre-upgrade backup if configuration also needs to be reverted.
