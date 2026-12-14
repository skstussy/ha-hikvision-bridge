# HA Hikvision Bridge 1.2.0b2

Fixes a camera setup failure that can leave only one camera usable even when all recorder channels report online. Home Assistant can reject the deprecated `via_device` parameter while adding the remaining cameras.

The bridge now links cameras and their sensors to the recorder's Home Assistant registry ID using `via_device_id`. Older versions of Home Assistant that only support `via_device` keep the original link. Camera unique IDs and device identifiers stay unchanged.

The event reader now recovers the next complete XML alert after a truncated message. The recorder's **Alarm Stream Connected** sensor reports when the current connection started, the number of parsed notifications, how many were applied and the last event time. Counts reset on reconnect. Updates for ignored notifications can appear on the next recorder poll.

## Upgrade from 1.2.0b1

1. Back up Home Assistant. In HACS, update **HA Hikvision Bridge** to **1.2.0b2** with prereleases enabled.
2. Restart Home Assistant. Keep the existing recorder entry and dashboard YAML. Update the card to 1.7.0b2 for the alarm diagnostics.
3. Check that each enabled camera has a live entity with a channel number. An idle camera can be healthy. Open a live view on a previously unavailable channel to verify video.
4. If any cameras remain unavailable, check the latest Camera log entries for `ha_hikvision_bridge` after the restart.

For upgrades from earlier releases, also read the [1.2.0b1 notes](release-notes-1.2.0b1.md). The registry tests simulate Home Assistant and the recorder. Live video still needs verification on the installation.
