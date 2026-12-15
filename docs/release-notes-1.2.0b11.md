# HA Hikvision Bridge 1.2.0b11

Update the bridge through HACS and restart Home Assistant. Then install [Card 1.7.0b14](https://github.com/skstussy/ha-hikvision-bridge-card/releases/tag/1.7.0b14) and hard-refresh the dashboard. Keep your YAML, microphone selections and automations.

## Audio Sentinel startup

- FFmpeg now requests just the audio track when it connects to each RTSP stream. This avoids receiving and probing video for microphone monitoring.
- When FFmpeg delivers a burst of audio at startup, the bridge gives the processing task a chance to drain the queue before dropping a chunk. The queue stays bounded if processing stalls.
- The diagnostics distinguish RTSP setup failures, codec problems, irregular timestamps and buffer overruns without exposing recorder credentials.

## What to test

Start Sentinel with two microphones. Check that both show fresh audio. Note the dropped chunks and warning count during startup and again after one minute. Compare these with the recorder-wide skipped window count. Stop Sentinel and check that both microphones return to Off.

The changes passed a local FFmpeg test with a simulated RTSP source. Please report any recurring startup warning with its category and time, omitting stream URLs and credentials.

[Audio Sentinel guide](https://github.com/skstussy/ha-hikvision-bridge/blob/1.2.0b11/docs/audio-sentinel.md)
