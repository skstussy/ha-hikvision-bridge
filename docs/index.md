# HA Hikvision Bridge

The integration connects Home Assistant to a Hikvision recorder. The optional [dashboard card](https://github.com/skstussy/ha-hikvision-bridge-card) adds a live grid, camera controls, a recording player and Audio Sentinel.

## First connection

1. [Install the integration](installation.md) and restart Home Assistant.
2. [Connect a recorder](configuration.md) and verify one camera.
3. [Choose a stream](streaming.md) and add a dashboard card.

## Guides

| I want to… | Open |
| --- | --- |
| Move a camera, use a preset or reset home | [PTZ and lens controls](ptz.md) |
| Find a recording or return to live video | [Playback](playback.md) |
| Monitor microphones or trigger a notification | [Audio Sentinel](audio-sentinel.md) |
| Speak through a camera from the dashboard | [Two-way audio](entities.md#two-way-audio) |
| Understand alarm coverage, storage or camera availability | [Entities and signals](entities.md) |
| Call the bridge from an automation | [Actions and events](services.md) |
| Evaluate optional snapshot or individual audio classification | [Optional runtimes](optional-runtimes.md) |
| Diagnose a problem | [Troubleshooting](troubleshooting.md) |

## Upgrades and development

For prerelease testing, install [Bridge 1.2.0b15](release-notes-1.2.0b15.md) and restart Home Assistant before updating to [Card 1.7.0b18](https://github.com/skstussy/ha-hikvision-bridge-card/releases/tag/1.7.0b18).

Read the [1.2.0 release notes](release-notes-1.2.0.md) before upgrading from the 1.1 series. Contributors can explore the [architecture](architecture.md) and [release checklist](release-checklist.md).
