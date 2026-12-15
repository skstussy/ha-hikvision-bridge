# Installation and upgrades

You need Home Assistant, a compatible Hikvision NVR or DVR, and a recorder account with access to the channels and features you plan to use. Home Assistant must be able to reach the recorder. Start with one live feed before enabling additional tools.

## Install with HACS

| Repository | Type | Purpose |
| --- | --- | --- |
| [skstussy/ha-hikvision-bridge](https://github.com/skstussy/ha-hikvision-bridge) | Integration | Connects the recorder, creates entities and runs actions |
| [skstussy/ha-hikvision-bridge-card](https://github.com/skstussy/ha-hikvision-bridge-card) | Dashboard | Optional full and mini cards |

1. Search for **HA Hikvision Bridge**. If missing, use **Add from link** where available, or **⋮ → Custom repositories**. Paste the repository URL and select its type. See [HACS custom repositories](https://www.hacs.xyz/docs/faq/custom_repositories/).
2. Download the **Integration** and restart Home Assistant. If testing a beta, enable prereleases for that repository and verify the version before downloading.
3. [Configure the recorder](configuration.md). Check a live camera before proceeding.
4. Download the **Dashboard** repository if you want the companion card. Hard-refresh the dashboard. Add a manual card with the following YAML.

```yaml
type: custom:ha-hikvision-bridge-card
auto_discover: true
```

The card uses Home Assistant entities. Keep recorder credentials out of dashboard YAML. A [built-in picture entity card](streaming.md) also works.

## Manual installation

1. Download the source archive for the chosen [bridge release](https://github.com/skstussy/ha-hikvision-bridge/releases). Copy the entire `custom_components/ha_hikvision_bridge` directory into your Home Assistant configuration directory under `custom_components`.
2. Check that `/config/custom_components/ha_hikvision_bridge/manifest.json` exists when your configuration directory is `/config`. Avoid an extra nested folder. Restart Home Assistant.
3. For the optional card, follow its [manual installation instructions](https://github.com/skstussy/ha-hikvision-bridge-card#manual-installation). Load only one copy of the JavaScript module.

## Upgrade an existing installation

1. Back up Home Assistant, save dashboard YAML and record both installed versions. Read the [upgrade notes](release-notes-1.2.0.md).
2. Update the bridge first. Restart Home Assistant and check **Settings → Devices & services**. Keep the existing entry unless you are adding a different recorder.
3. Update the card using the same installation method as before. Hard-refresh every browser or reload the companion app. Check the version shown in the card editor.
4. Verify the expected cameras, a known clip and any saved Sentinel selection. Check automations that depend on channel numbers.

For rollback, restore the previous pair of versions, restart Home Assistant and refresh the dashboard. Restore the backup if the earlier version cannot use the current configuration. See [Troubleshooting](troubleshooting.md) before removing any devices.
