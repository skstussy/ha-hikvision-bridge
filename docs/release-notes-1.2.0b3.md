# HA Hikvision Bridge 1.2.0b3

Audio Sentinel can now listen to every available camera on one recorder using a local sound model. It starts off and remembers your choice after restarts. No paid account is needed.

1. Install this integration through HACS and restart Home Assistant. Update the dashboard card to 1.7.0b5 and hard-refresh your browser.
2. Open **More → Audio → Enable for all cameras** as an administrator. The speaker can stay muted. Allow time for the first model download and startup.
3. Check the listening count. Only channels with recent successful analysis count as listening. If a channel stays missing, check that its stream includes audio and that the recorder and Home Assistant can support another RTSP connection.
4. [Import the notification blueprint](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fskstussy%2Fha-hikvision-bridge%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Faudio_sentinel.yaml) and create an automation. By default it posts local notifications. Select sounds and channels or supply your own actions.

Each enabled camera uses an FFmpeg audio stream. The first use fetches Google's 15 MB YAMNet weights over HTTPS and verifies their SHA-256 before use. Audio analysis runs on your Home Assistant machine using NumPy. Audio samples stay in memory. Home Assistant may retain events and sensor history. Stop monitoring with **Stop Audio Sentinel**. Previously running manual streams remain under individual control.

See [setup, model details and automation examples](audio-sentinel.md).
