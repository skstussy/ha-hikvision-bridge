# HA Hikvision Bridge 1.2.0b6

This prerelease adds a recent message list to the recorder's Alarm Stream sensor. Pair it with [HA Hikvision Bridge Card 1.7.0b9](https://github.com/skstussy/ha-hikvision-bridge-card/releases/tag/1.7.0b9).

## Upgrade through HACS

1. Back up Home Assistant. Enable prereleases for both repositories.
2. Install **HA Hikvision Bridge 1.2.0b6** and restart Home Assistant. Keep the existing recorder entry.
3. Install **HA Hikvision Bridge Card 1.7.0b9** and hard-refresh the dashboard. Keep your card YAML and JavaScript resource.

## Check alarm reports

Open **Alarms → Recent messages**. The latest 50 summaries show the receipt time, event type, channel or input, state and outcome when available. The recorder may send many messages without reporting a new alarm state for the selected camera. Check the outcome of each message to see which reports were applied.

The list starts fresh on each connection. Earlier messages cannot be recovered from the old counters. The bridge excludes the list from Recorder history and stores no raw notification images or XML in these summaries. See [alarm diagnostics](https://github.com/skstussy/ha-hikvision-bridge/blob/1.2.0b6/docs/entities.md).

To roll back, restore Bridge 1.2.0b5 and Card 1.7.0b8, restart Home Assistant and refresh the dashboard.
