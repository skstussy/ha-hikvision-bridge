# Architecture

One configuration entry represents one recorder. A channel number identifies a camera within that recorder. The dashboard runs in a browser and interacts with Home Assistant through entities, actions and bridge WebSocket commands.

## From recorder to dashboard

1. `config_flow.py` validates the connection and recorder identity. `__init__.py` sets up the entry, registers actions and links the parent device.
2. `coordinator.py` polls recorder and channel information, resolves stream profiles and handles recording searches. `helpers.py` provides shared discovery and device helpers.
3. `camera.py` supplies live and playback sources to Home Assistant. Browser clients use the camera entity. Credentials and playback URIs stay out of public camera attributes.
4. `sensor.py` and `binary_sensor.py` publish state for the selected recorder and its channels. The card matches identities using recorder entry and channel. An entity's friendly name is for display.

## Independent updates

- **Alarms** arrive on the recorder event connection. A successful inventory poll cannot establish the current state of an input. See [alarm coverage](entities.md).
- **Audio** runs independently of dashboard playback. `audio.py` handles capture and levels. `sentinel.py` manages selected channels and queues analysis for `audio_model.py`. The per-recorder worker can replace a pending window with fresher samples from the same channel.
- **Video analysis** uses optional snapshot processing in `video.py` and `video_classifier.py`. It does not require a dashboard player.
- **Playback** uses the camera's source and maintains request ordering so a late response cannot take over a newer selection.

## State and lifecycle

The bridge checks identity and availability before starting controls or media. A recorder mismatch blocks access until verified again. Camera identity changes invalidate outstanding work. During unload the bridge blocks new starts and cleans up streams and monitors.

The Sentinel switch and channel selection persist in entry options. A replacement on a selected channel is included. Individual capture sessions and optional video monitoring should be checked after reload. The card's layout and controls belong to dashboard YAML.

See the [release checklist](release-checklist.md) for tests that cross these boundaries.
