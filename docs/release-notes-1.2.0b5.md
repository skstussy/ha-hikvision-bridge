# HA Hikvision Bridge 1.2.0b5

This prerelease improves Audio Sentinel shutdown, reduces audio sensor updates and adds integration icons. Pair it with [HA Hikvision Bridge Card 1.7.0b8](https://github.com/skstussy/ha-hikvision-bridge-card/releases/tag/1.7.0b8).

## Upgrade through HACS

1. Back up Home Assistant and note both installed versions. Enable prereleases for both repositories.
2. Install **HA Hikvision Bridge 1.2.0b5** and restart Home Assistant. Keep the existing recorder entry.
3. Install **HA Hikvision Bridge Card 1.7.0b8** and hard-refresh the dashboard. Keep your existing resource and card YAML.

**Template change.** Read `frames_ingested`, `sample_count` and `native_stream_last_audio` from each channel's **Audio Stream Status** sensor. Other audio sensors no longer duplicate these frequently changing attributes. Find the sensor by `bridge_role: audio_native_stream_status`.

## Audio Sentinel

- When you deselect microphones, the bridge attempts every requested stop even if one fails. Failed stops remain visible and can be retried without interrupting replacement streams.
- Current sound indications expire after 15 seconds without a fresh evaluation. The last detection remains available for reference.
- If the cached YAMNet model is damaged, the bridge attempts to download a replacement and verifies it before use.
- Your saved monitoring choice and channels persist. If shutdown is incomplete, check `sentinel_cleanup_pending` and use **Retry stop** on the updated card.

Check all expected cameras after restart, then verify the [Sentinel selection and diagnostics](https://github.com/skstussy/ha-hikvision-bridge/blob/1.2.0b5/docs/audio-sentinel.md). For rollback, restore your previous bridge and card versions, restart Home Assistant and refresh the dashboard.
