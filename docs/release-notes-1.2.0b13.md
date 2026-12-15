# HA Hikvision Bridge 1.2.0b13

Install the bridge in HACS, restart Home Assistant, then install [Card 1.7.0b16](https://github.com/skstussy/ha-hikvision-bridge-card/releases/tag/1.7.0b16). Hard-refresh each dashboard with **Ctrl + Shift + R**. Existing YAML and microphone selections carry forward.

## Changes

- The system info sensor reports the last successful poll, recorder response time and dashboard compatibility. Administrators can check recorder clock drift and recent recording availability without starting a stream.
- The event centre reads a day of motion and sound history for each permitted camera. The recording timeline uses the same clock conversion as playback. Incomplete recording searches are flagged.
- Audio Sentinel supports per-camera sound lists and individual confidence thresholds. Cameras without a profile use recorder defaults. Saving preferences does not change listening state.
- The optional [notification blueprint](https://github.com/skstussy/ha-hikvision-bridge/blob/1.2.0b13/blueprints/automation/audio_sentinel.yaml) now lists all 60 sounds. Reimport it to update an existing copy.

## What to test

Run diagnostics and compare the clock with the recorder. Check a known event against the recording. Try a camera profile on one microphone, then switch back to recorder defaults. Profiles follow channel numbers when cameras are replaced.

[Sound profile guide](https://github.com/skstussy/ha-hikvision-bridge/blob/1.2.0b13/docs/audio-sentinel.md#camera-profiles)
