# HA Hikvision Bridge 1.2.0b16

This prerelease fixes a connection failure that affected both camera announcements and live Talk. Some recorders list a speaker under one ID and require a different channel to open it. The bridge now uses the recorder's channel assignment and checks the camera, speaker ID, codec and idle state before connecting. It uses the returned session ID for audio and shutdown when available.

If the recorder reports a shared or conflicting route, the bridge blocks audio. The card now distinguishes an unverified route, a busy speaker and a refused connection.

## Upgrade and test

1. Update the integration in HACS and restart Home Assistant.
2. Install [Card 1.7.0b19](https://github.com/skstussy/ha-hikvision-bridge-card/releases/tag/1.7.0b19) and hard-refresh the dashboard. Keep your existing YAML.
3. Open **More → Camera speakers**. Lower the volume on one camera and press **Test**. Check that the chime plays at the intended camera before trying live Talk.

The recorder connection was verified without sending audio. Confirm physical speaker output on your hardware. See the [camera speaker guide](https://github.com/skstussy/ha-hikvision-bridge/blob/1.2.0b16/docs/entities.md#camera-speakers) for setup and permissions.
