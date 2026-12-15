# HA Hikvision Bridge 1.2.0b8

This prerelease resets motion alarms on recorders that send active reports without a matching stop. It preserves the existing recorder entry and motion archive. It leaves recorder settings unchanged.

## Upgrade through HACS

1. Back up Home Assistant and enable prereleases for both repositories.
2. Install **HA Hikvision Bridge 1.2.0b8** and restart Home Assistant.
3. Install [HA Hikvision Bridge Card 1.7.0b11](https://github.com/skstussy/ha-hikvision-bridge-card/releases/tag/1.7.0b11) and hard-refresh the dashboard. Keep your existing YAML and resource.

## What changed

- A motion stop clears its camera immediately. Otherwise, each accepted active report restarts that camera’s 30-second timer. An expired timer resets the sensor and sets `cleared_by_timeout` to true without adding a recorder message. Silence cannot confirm that the scene is empty.
- On recorders that repeatedly send post 1, a gap of at least 10 seconds between those posts starts a separate count. Short repeats stay together. This estimate applies to new reports. Existing totals are preserved.
- For automations that need each burst while the alarm remains active, watch for increases in **Motion today**. See [motion reporting and history](https://github.com/skstussy/ha-hikvision-bridge/blob/1.2.0b8/docs/entities.md#review-the-last-30-days).

## Walk test

Open **Alarms**, trigger motion and leave the view. Confirm the alarm clears immediately on a stop or after 30 seconds without a new active report. Walk past again to verify a new trigger. Compare the recorder log with **Recent messages** if a camera shows no detections.
