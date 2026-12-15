# HA Hikvision Bridge 1.2.0b10

Install this prerelease through HACS and restart Home Assistant once. Then install [Card 1.7.0b13](https://github.com/skstussy/ha-hikvision-bridge-card/releases/tag/1.7.0b13) and hard-refresh the dashboard. Keep your existing YAML and camera selections.

## Audio Sentinel

- Listening microphones share a routine status refresh once per second. Short changes in voice, clipping, silence and abnormal audio still update their binary sensors immediately.
- Sentinel reduces the overlap between analysis windows when the worker falls behind. The interval adjusts between 480 and 975 ms. Less overlap can make brief sounds at window boundaries harder to recognise. An overloaded device may still skip windows.
- The Audio Stream Status sensor separates dropped capture chunks from skipped analysis windows. FFmpeg diagnostics show a category, count and last warning time without recording stream URLs. A transient error clears after five seconds of decoded audio without a new warning.
- PCM decoding and model processing use fewer allocations. Sound categories, thresholds and automation event names are unchanged.

## What to test

Start Sentinel with two microphones and compare the analysis interval and skipped count one minute apart. Check that both microphones receive fresh audio. Stop Sentinel and confirm that the recording group shows **Off**. Independent monitoring sessions keep their own controls.

[Audio Sentinel guide](https://github.com/skstussy/ha-hikvision-bridge/blob/1.2.0b10/docs/audio-sentinel.md)
