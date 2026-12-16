# HA Hikvision Bridge 1.2.0b15

Update the integration in HACS and restart Home Assistant. Then install [Card 1.7.0b18](https://github.com/skstussy/ha-hikvision-bridge-card/releases/tag/1.7.0b18) and hard-refresh the dashboard. Existing YAML can stay in place.

## Camera speakers

- Each camera with a verified recorder audio route gets a **Speaker** media player. Use it for Home Assistant TTS, short local clips and automations with the dashboard closed.
- Anyone with permission to control the speaker can play sound through that physical camera. Review access before using it. Intercom Talk still requires an administrator.
- Announcements play in sequence on each recorder. Live Talk interrupts the current announcement. Stop clears the selected speaker's queue and leaves live Talk alone.
- Sentinel suppresses speech alerts on the transmitting camera during playback and for two seconds afterward. Other sounds can still trigger automations.

## First test

Check the [setup and examples](https://github.com/skstussy/ha-hikvision-bridge/blob/1.2.0b15/docs/entities.md#camera-speakers). Set a low volume and play a test chime on one camera. Confirm the sound at the camera before trying a group. FFmpeg is required for TTS and files. Use clips up to 45 seconds and 8 MiB.

The offline tests used simulated recorder connections. Physical output still needs testing on your firmware.
