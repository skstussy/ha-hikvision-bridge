# HA Hikvision Bridge 1.2.0b9

Install this prerelease first, restart Home Assistant, then install [Card 1.7.0b12](https://github.com/skstussy/ha-hikvision-bridge-card/releases/tag/1.7.0b12) and hard-refresh the dashboard. Keep existing YAML, microphone selections and automation labels.

## Audio Sentinel

- Choose from 60 sound categories per recorder. The existing 30 remain the default. Saving a sound selection by itself leaves monitoring and camera choices unchanged.
- Each camera gets a **Sentinel detections today** sensor. Its count tracks emitted Sentinel events after threshold and rearm checks. Individual monitoring and skipped audio windows do not contribute.
- Review 30 days of daily counts, label totals and weekday comparisons. Each day keeps up to 512 recent event details per camera with recording links. History begins after the upgrade. No audio is stored in this history.
- Cleanly stopped audio streams clear earlier FFmpeg warnings. The card can identify a stream that still needs to be stopped.

## Playback

Automatic mode uses recorder-local search and playback timestamps on the DS-7608NXI-K2/8P(D). Other models retain UTC. Use **Recording search and playback clock** in the integration options to override the mode. Local mode assumes the recorder and Home Assistant share a time zone.

## Verify after upgrading

1. Open **Sentinel → Choose sounds**, save a selection and confirm the same microphones are still listening.
2. Compare **Sentinel detections today** with a new Sentinel event and open its history.
3. Choose a recent motion or sound event and compare the timestamp embedded in the video with the requested time. Allow for the ten-second lead-in and stream startup.
4. Stop an individual session and confirm Sentinel is still listening on the selected cameras.

This release does not change camera sensitivity or night mode. Recorder motion starts and bridge counters can differ when the recorder sends repeated active reports without corresponding stop messages.

[Audio Sentinel guide](https://github.com/skstussy/ha-hikvision-bridge/blob/1.2.0b9/docs/audio-sentinel.md) · [Playback guide](https://github.com/skstussy/ha-hikvision-bridge/blob/1.2.0b9/docs/playback.md)
