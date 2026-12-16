# HA Hikvision Bridge 1.2.0b14

Install this prerelease in HACS and restart Home Assistant. Then install [Card 1.7.0b17](https://github.com/skstussy/ha-hikvision-bridge-card/releases/tag/1.7.0b17) and hard-refresh the dashboard. Existing card YAML, microphone selections and sound profiles carry forward.

## Changes

- The bridge checks the recorder for an explicit two-way audio route and a supported G.711 codec. Camera attributes expose `talkback_supported` and `talkback_codec`. The bridge ignores unassigned recorder outputs and ambiguous camera mappings.
- Home Assistant administrators can talk to one compatible camera per recorder at a time. Talk stops after 60 seconds or when audio packets stop arriving. The bridge checks camera identity and route availability before opening the session.
- Sentinel keeps monitoring during Talk. To reduce feedback, it ignores the `speech` label on the transmitting channel during Talk and for two seconds after the last audio block. Nearby speech also goes unreported during this interval. Other enabled sounds and channels continue normally.
- **Motion today** now exposes `motion_report_status`. After a reconnect, **Motion Alarm** stays unavailable until that camera reports a motion start or stop. Earlier detections remain in history.

## What to test

Check the [two-way audio setup](https://github.com/skstussy/ha-hikvision-bridge/blob/1.2.0b14/docs/entities.md#two-way-audio) before your first test. Discovery confirms what the recorder advertises. Speaker output still needs confirmation on your hardware. Check that releasing Talk ends transmission and that normal speech detection resumes.
