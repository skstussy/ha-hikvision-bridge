# HA Hikvision Bridge 1.2.0b17

This prerelease adds optional main-stream cameras for fullscreen viewing and reports the settings for both video profiles. The companion card can compare cameras without opening additional feeds. When the recorder reports two bitrate settings, the bridge selects the one for the active rate control mode.

## Upgrade

1. Install the bridge in HACS and restart Home Assistant.
2. Update to [Card 1.7.0b20](https://github.com/skstussy/ha-hikvision-bridge-card/releases/tag/1.7.0b20) and hard-refresh your browser. Existing YAML and camera IDs continue to work.
3. Open **More → Stream quality** to compare the main and sub-stream settings.

## Optional fullscreen HD

In the recorder options, enable **Expose separate main-stream cameras for fullscreen HD**. Review access to the additional camera entities, which can also be viewed outside the card. Enable **Automatic fullscreen HD** in the card editor.

Open a live sub-stream in fullscreen and then exit. The card switches only that viewer and leaves the shared profile unchanged. The feature is off by default. See the [streaming guide](https://github.com/skstussy/ha-hikvision-bridge/blob/1.2.0b17/docs/streaming.md#automatic-fullscreen-hd) for setup and fallback behavior.
