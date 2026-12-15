# HA Hikvision Bridge 1.2.0b7

This prerelease adds per-camera motion history and optional Channel Zero video. It leaves your NVR settings unchanged.

## Upgrade through HACS

1. Back up Home Assistant and enable prereleases for both repositories.
2. Install **HA Hikvision Bridge 1.2.0b7** and restart Home Assistant. Keep your existing recorder entry.
3. Install [HA Hikvision Bridge Card 1.7.0b10](https://github.com/skstussy/ha-hikvision-bridge-card/releases/tag/1.7.0b10) and hard-refresh the dashboard. Keep the existing card YAML and resource.

## What to test

- Select a camera under **Alarms**. Check **Last motion** and the **Motion today** sensor. Walk through the detection area and verify a new entry appears. If reports are missing, [check Notify Surveillance Center](https://github.com/skstussy/ha-hikvision-bridge/blob/1.2.0b7/docs/entities.md#set-up-motion-notifications) on each channel.
- Select a day and a detection to review footage starting ten seconds earlier. The recorder must still have footage for that time. Counts start with the upgrade. There is no historical import.
- The bridge keeps 30 days of local motion history for identified cameras. The weekday comparison needs three sufficiently monitored matching days. Check [counting and retention](https://github.com/skstussy/ha-hikvision-bridge/blob/1.2.0b7/docs/entities.md#review-the-last-30-days) before using these values in automations.
- Recorder heartbeats have separate counters. Recent messages include motion post numbers when available. Grouping repeated reports for counting does not force a live motion alarm to clear.
- On supported recorders, [Channel Zero](https://github.com/skstussy/ha-hikvision-bridge/blob/1.2.0b7/docs/streaming.md#channel-zero-grid) exposes the recorder mosaic as one optional camera. Review access to all feeds before enabling it.

To roll back, restore Bridge 1.2.0b6 and Card 1.7.0b9, restart Home Assistant and refresh the dashboard.
