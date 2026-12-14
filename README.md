<p align="center">
  <img src="IMG/applogo-small-ha-hikvision-bridge.png" alt="ha-hikvision-bridge banner" width="500">
</p>

<h1 align="center">ha-hikvision-bridge</h1>
<p align="center"><strong></strong></p>
<a href="https://github.com/skstussy/hikvision-ptz">
  <img src="https://img.shields.io/badge/dynamic/json?url=https://api.github.com/repos/skstussy/ha-hikvision-bridge&query=$.description&label=HA%20Hikvision%20Bridge&style=for-the-badge&logo=github" />
</a>
<p align="center"><em>Bridging the gap between hardware reality and ISAPI standards.</em></p>

<p align="center">
  <a href="https://github.com/skstussy/ha-hikvision-bridge/releases"><img src="https://img.shields.io/github/v/release/skstussy/ha-hikvision-bridge?include_prereleases&sort=semver&style=for-the-badge&logo=github" alt="Latest Release"></a>
  <a href="https://img.shields.io/github/downloads/skstussy/ha-hikvision-bridge/latest/total?style=for-the-badge&logo=home-assistant&logoColor=white"><img src="https://img.shields.io/github/downloads/skstussy/ha-hikvision-bridge/latest/total?style=for-the-badge&logo=home-assistant&logoColor=white" alt="Latest Release Downloads"></a>
  <a href="https://github.com/skstussy/ha-hikvision-bridge"><img src="https://img.shields.io/badge/Home%20Assistant-Custom%20Integration-41BDF5?style=for-the-badge&logo=home-assistant&logoColor=white" alt="Home Assistant Custom Integration"></a>
  <a href="https://www.hacs.xyz/"><img src="https://img.shields.io/badge/HACS-Custom-41BDF5.svg?style=for-the-badge&logo=home-assistant&logoColor=white" alt="HACS Custom"></a>
</p>

<p align="center">
  <a href="https://github.com/skstussy/ha-hikvision-bridge"><img src="https://img.shields.io/github/stars/skstussy/ha-hikvision-bridge?style=social" alt="Stars"></a>
  <a href="https://github.com/skstussy/ha-hikvision-bridge/issues"><img src="https://img.shields.io/github/issues/skstussy/ha-hikvision-bridge" alt="Issues"></a>
  <a href="https://github.com/skstussy/ha-hikvision-bridge/releases"><img src="https://img.shields.io/github/downloads/skstussy/ha-hikvision-bridge/total" alt="Downloads"></a>
</p>

<p align="center">
  <a href="https://github.com/skstussy/ha-hikvision-bridge">Documentation</a> •
  <a href="https://github.com/skstussy/ha-hikvision-bridge/issues">Report Bug</a> •
  <a href="https://github.com/skstussy/ha-hikvision-bridge/issues">Request Feature</a>
</p>

---

## 🔥 Recent Progress Snapshot

- ✅ Full PTZ control stack: Pan, Tilt, Zoom, Focus, and Iris
- Alarm and motion reporting require compatible recorder events. Storage reporting requires ISAPI storage support.
- Stream metadata and NVR storage entities support dashboard configuration.
- ✅ Accent and tint synchronization fixes for storage panels
- ✅ Professional documentation and support links in place
- 🚧 NVR recording playback workflow actively in development
- Recorder-wide Audio Sentinel runs YAMNet with NumPy. The separate single-camera classifier and optional video object detection have their own runtime requirements.
- 🔜 Reboot testing and walkie-talkie features remain on the roadmap

## 1.2.0b4 prerelease

Choose which recorder channels Audio Sentinel monitors in card 1.7.0b7. The selection survives restarts.
Existing all-camera monitoring stays enabled after upgrade. New installations start with monitoring off.
See the [upgrade notes](docs/release-notes-1.2.0b4.md)
and [notification blueprint and setup](docs/audio-sentinel.md).

## Camera registration in 1.2.0b2

This update fixes camera registration when Home Assistant rejects the deprecated
`via_device` field. Back up Home Assistant, update HA Hikvision Bridge in HACS
with prereleases enabled, then restart Home Assistant. Keep your current recorder
entry and dashboard YAML. If you already have
[Bridge Card 1.7.0b1](https://github.com/skstussy/ha-hikvision-bridge-card/releases/tag/1.7.0b1)
installed, no card update is needed. See the [upgrade notes](docs/release-notes-1.2.0b2.md).

## Changes for existing installations

- Live and playback URLs containing credentials are private. Use the camera entity for playback. The WebRTC helper now accepts an entity_id and identifies the native HA camera provider. Clients using the previous signed URL response must switch to Home Assistant camera playback. Review previously retained state and rotate credentials if they were exposed.
- Service calls need camera control permission. Admin access is required for diagnostics, sample injection, audio summaries and runtime overrides. Configure trusted executable and model locations in integration options. Service overrides must match these settings. Saving options reloads the integration.
- Supply entry_id whenever channels overlap. Events include entry_id and camera_key. PTZ controls support timed moves of 1 to 5000 ms. Unsupported continuous and stop flags are rejected before movement.
- Alarm entities become available when their state is observed on the authenticated event stream. They become unavailable on disconnect. A recorder without per-channel online information may show unknown connectivity.
- audio_capture_clip returns buffer statistics when a service response is requested. For audio_ingest_samples choose pcm16, normalized or uint8 explicitly. Auto interprets an integer batch as PCM16.
- New HTTPS entries verify certificates by default. Reconfiguration checks recorder identity and rejects duplicate entries.
- Legacy entries need a saved serial or a verified parent recorder in the device registry. If both are missing, use Reconfigure. A different old address may confirm the recorder. Otherwise enter the original serial from the label or installation records. Setup refuses missing or mismatched recorder serials.
- Both bare and bracketed IPv6 recorder addresses work for connection, live video, native audio and playback. Camera identity comparisons use normalized IP addresses and ignore source port descriptors.
- Camera removal or replacement stops its audio and video monitoring. Start monitoring again for the replacement. To stop a removed channel explicitly, provide its original `entry_id` and channel number.
- Services accept new work only after setup completes. Unloading blocks new starts and pending controls. If an unload fails after removing entities, controls stay blocked. The bridge retries failed worker cleanup automatically and checks again before accepting a replacement entry. If cleanup remains incomplete or Home Assistant marks unload as failed, check the logs and restart Home Assistant. A delayed Stop cannot cancel a replacement monitor or audio stream.
- Discovering the first serial at the same address preserves monitoring. A changed address with no serial sets `identity_uncertain` on the camera info sensor and suspends capture and controls. Check the device mapping and restore serial reporting before restarting monitoring.
- A recorder serial mismatch blocks media and controls. After a successful poll of the original recorder, recorder alerts resume automatically. Restart camera monitoring and audio capture explicitly. Legacy entries check the registered parent recorder before saving a serial.
- Automatic audio selection can use another available profile if audio is disabled on the live video profile. Explicitly named profiles with disabled audio are rejected. Video selection stays unchanged.
- When discovery reports a stream disabled or missing, the bridge blocks new audio starts on that stream immediately and ends its current capture. After the profile is available again, start capture explicitly. An interrupted unload preserves an attached stream if the same camera and all platforms remain intact.
- Revocation follows the actual audio stream ID across profile changes. Queued start requests expire when that stream disappears or is disabled. With continuous classification off, a one-shot classification uses only the supplied samples. Clip summaries still include the raw history.
- Camera entities expose an opaque `identity_revision`. Pass the revision saved with the position to `ptz_return_to_center` to prevent applying stored counters to a replacement. Refresh the home reference after changing presets. Timed moves can only approximate a physical position.
- The alarm stream reports input IDs and inventory availability. An event received during inventory collection survives that refresh. A later authoritative inventory can remove a retired input.
- Storage health is unknown without complete live disk status unless a failure is reported. Each capacity total is unknown if any disk lacks the corresponding measurement. A measured zero remains zero. Playback skips recording windows too short to represent within the clip at whole-second precision.
- Movement and lens commands require a successful poll. A newly observed outage clears motion immediately. A camera identity conflict blocks controls and media even if the rest of the poll fails. Restore serial reporting to confirm the camera, then explicitly restart monitoring. Confirmation does not override a known outage.
- Snapshot mode uses direct JPEG capture for stills. Playback uses the recording stream. A recorder mismatch detaches the current camera streams, including preloaded streams.
- Failed camera stream stops are retried before identity recovery and during unload. Disabling only the audio classifier keeps raw levels and clipping active. Automatic classification resumes with fresh audio after re-enable.
- Audio startup rechecks the profile after waiting for another stream to stop. Disabling audio or ending capture clears live alarms. Samples queued before disabling audio or read while disabled are discarded. Historical labels remain visible without reactivating alarms on restart.
- The newest snapshot request supersedes earlier downloads and predictions. Disk health and playback readiness use live disk status only.
- Probe reports show logical reads in `endpoint_count` and HTTP attempts in `request_count`, including Digest challenges and retries. The endpoint limit applies to logical reads.

## Optional AI runtime

Video AI is disabled by default and analyzes JPEG snapshots, not a continuous
video stream. It needs `ultralytics` (including its PyTorch, torchvision, NumPy
and image-processing dependencies) and Pillow **inside the Python environment
running Home Assistant**. The integration's empty `requirements` list installs
none of these packages. HACS downloads integration files; it does not provision
this optional AI runtime. Ordinary integration setup does not import these ML
packages.

There is currently **no validated automatic AI installation procedure or pinned
runtime combination** for this candidate. Installing packages in a terminal app
or on the host does not establish that Home Assistant can import them. For a
maintainer-controlled test container/environment, provision compatible packages
there, record all versions, run `python -m pip check`, and verify imports of
`ultralytics`, `torch`, `torchvision` and `PIL.Image` using that environment's Python.
This is a deployment validation task, not a supported HA OS installation recipe.
Do not modify a managed Home Assistant installation just to experiment with pip.

The default `model_source: yolov8n.pt` can download weights on first use and needs
a writable cache and network access. For offline validation, provision a trusted
local detection model and pass its absolute path, for example
`/config/models/yolov8n.pt`. Keep model files outside the integration directory so
upgrades do not replace them. Only load trusted model weights. `runtime_preference`
is passed to Ultralytics: `auto` leaves device selection to it, `cpu` requests CPU,
and GPU availability depends on the installed runtime and drivers. The exposed
runtime device attribute reflects the request; it is not proof of GPU use.

A missing runtime or failed inference produces `runtime_status: error` and a
`runtime_error` on the Video Runtime Status sensor. No video detection event is
emitted for failed inference. There is no video heuristic fallback. Stop the
monitor after a persistent setup failure; it otherwise retries at the configured
cadence. Transient snapshot failures retry with a delay of up to a minute. For authentication errors or a missing endpoint, correct the settings and restart the monitor.

The separate single-camera classifier attempts YAMNet through `numpy`, `tensorflow` and
`tensorflow_hub`, also imported lazily and not installed by this integration.
The default TensorFlow Hub model can require an initial download. If YAMNet fails,
signal heuristics still run; audio sensor attributes identify `signal_heuristic`
and expose the failure in `classifier_runtime_error` and fallback metrics.
Heuristic results can still emit audio events and are not evidence of YAMNet
inference. Native audio capture additionally requires an accessible `ffmpeg`
executable and now defaults to 16 kHz mono PCM. Signed PCM16 integers and
normalized floating-point samples retain their sign for the model.

## Video AI services

All service names below use the `ha_hikvision_bridge` domain. Pass `channel` as a
string and supply `entry_id` when multiple recorders are configured.

| Service | Behavior |
| --- | --- |
| `video_enable` / `video_disable` | Enable the camera's video state, or disable it and stop its monitor. Enable alone does not start monitoring. |
| `video_enable_classifier` / `video_disable_classifier` | Change classification state without starting/stopping the monitor. |
| `video_set_threshold` | Set thresholds, cadence, cooldown, model, device and label filter. |
| `video_start_monitor` | Enable video and start one loop per camera. Classification defaults to enabled on first use. Subsequent starts preserve the classifier setting unless explicitly overridden. |
| `video_stop_monitor` | Stop the loop while retaining configured enable flags and last observations. |
| `video_analyze_snapshot` | Enable video/classification and analyze one snapshot immediately. `classifier: false` instead disables classification and skips fetching/inference. |

Set the trusted model path in integration options first. This example assumes an
administrator has approved /config/models/yolov8n.pt and validated the runtime.

```yaml
action: ha_hikvision_bridge.video_start_monitor
data:
  channel: "1"
  runtime_preference: cpu
  model_source: /config/models/yolov8n.pt
  object_threshold: 0.45
  frame_interval_seconds: 2.5
  idle_interval_seconds: 15
  cooldown_seconds: 10
  motion_gated: true
  target_labels:
    - person
    - car
```

With motion gating enabled, cameras are sampled at the idle interval without
motion and the frame interval with motion. Disabling gating always uses the frame
interval. Intervals are at least one second and inference adds to elapsed time;
this is not a frame-rate guarantee. Cooldown limits accepted events per camera
across all labels; zero allows every successful detection to emit. Snapshot
analysis bypasses scheduling intervals but still respects event cooldown.
Thresholds accept 0 through 1, image size 32 through 2048, and maximum detections
1 through 100. Only the `ultralytics` video backend is implemented.

The initial label filter is person, car, truck, bus, motorcycle, bicycle, dog and
cat. Omit `target_labels` to retain it; an explicit empty list accepts every model
class. The generic Object binary sensor covers that initial class set; custom
classes are available in detection attributes/events. The event is
`ha_hikvision_bridge_video_detected` with camera ID, top label, confidence,
backend, requested device, motion state and up to five detection records.

Six video sensors expose the top label/confidence, runtime status, last event,
last accepted detection time and detected labels. Six binary sensors expose video
and classifier enablement plus object/person/vehicle/animal observations. Detection
states describe the last analyzed snapshot; they are not occupancy timers and can
remain unchanged when monitoring stops. Configuration and monitor enablement are
in memory and must be reapplied after integration reload/restart.

## 🚀 Priority Support

Support this project to receive priority attention and direct influence on the roadmap.

- 🥇 Bug reports investigated first
- 🧠 Feature requests reviewed first
- 🔍 Faster feedback on your use case
- 🎯 Direct input on what gets built next

## ☕ Wall of Fame

These legends help fuel development.

- 🥇 This could be you
- 🥈 This could be you
- 🥉 This could be you

[![Ko-fi](https://img.shields.io/badge/Ko--fi-Support%20Me-ff5e5b?style=for-the-badge&logo=ko-fi&logoColor=white)](https://ko-fi.com/skstussy43571)
[![PayPal](https://img.shields.io/badge/PayPal-Donate-00457C?style=for-the-badge&logo=paypal&logoColor=white)](https://www.paypal.com/donate/?hosted_button_id=G2PU9CH6A53HU)

## Why this integration exists

A lot of Hikvision setups expose a gap between what the documentation says should work and what actually works on real hardware.

In practice, users often run into one or more of these problems:

- PTZ works poorly or not at all through ONVIF
- Standard ISAPI capability queries report PTZ as unsupported
- The official Hikvision app still cannot reliably control PTZ on some systems
- DVR and NVR proxy routing behaves differently from direct camera endpoints
- Main stream, sub-stream, RTSP, and WebRTC paths do not all behave the same way

This integration is written with those realities in mind. Instead of assuming the cleanest documented path is the correct one, it is built around tested ISAPI proxy endpoints and working behavior observed on real devices.

## 🤖 Built with GenAI

This project is also a practical example of what modern AI-assisted development can make possible.

> This repository was written approximately **99% with Generative AI**, across hundreds of prompted rewrites, code reviews, bug-fix passes, UI iterations, and architecture corrections.

The human behind the project is not a Home Assistant application developer and does not consider himself a strong coder. With curiosity, persistence, testing, and AI collaboration, he was still able to build a working custom integration in a short time.

That is worth stating plainly because it reflects the moment we are living in: people with enough curiosity and enough iteration can now build things that used to feel out of reach.

## ✨ Features

### 🎮 PTZ control
- Directional **Pan / Tilt**
- **Zoom + / -**
- **Focus + / -**
- **Iris + / -**
- PTZ services for automations and scripts
- Preset navigation
- PTZ return-to-center and correction flow

### 🎥 Live streaming
- **RTSP**
- **Direct RTSP**
- **WebRTC**
- **WebRTC via direct RTSP path**
- Snapshot fallback mode
- Main-stream and sub-stream handling where supported

### 📼 Recording playback
- ISAPI recording search route: `POST /ISAPI/ContentMgmt/search`
- Start playback from a requested date and time
- Playback stop service
- Playback-aware UI behavior for switching between live and recorded content
- Planned robust seeking approach: re-query and restart playback at the requested timestamp instead of relying on fragile native scrubbing inside one continuous session
- Planned configurable skip presets such as 1s, 5s, 10s, 30s, 1m, 5m, 10m, and 60m

### 🚨 System visibility
- Alarm sensors via `/ISAPI/System/IO/inputs`
- Motion and event sensor support where available
- Alarm dashboard support
- NVR and DVR information surfaced into Home Assistant
- Storage, disk, and HDD visibility
- Camera and stream metadata exposed through entity attributes

### 🧩 Home Assistant friendly
- Config flow support
- Local polling architecture
- Entity-driven UI support
- Service-based actions for dashboards, scripts, and automations
- Structured backend data for a dedicated Lovelace frontend

## 🧠 Development status

### ✅ Completed
- Enable and validate Iris and Focus controls
- Alarm sensors
- HDD sensors
- Disk space visibility
- Motion and related sensors where supported
- Restore DVR and storage sensors to their proper sections
- Move Channel Stream selector into Stream Info
- Add Stream Mode Info section
- Move Stream Mode selector into Stream Mode Info
- Improve Alarm Dashboard display
- Fix accent selector support on HDD elements inside NVR Storage Info
- Professional README upgrade
- Payment and support links setup

### 🚧 In progress

#### Access to NVR recordings
- Query recordings using `POST /ISAPI/ContentMgmt/search`
- Start playback using the returned `playbackURI`
- Add UI controls for back, forward, pause, and preset seek sizes
- Use the robust restart-at-timestamp approach for seeking

## 📦 What the integration provides

Depending on your hardware and configuration, the integration can expose:

- camera entities
- stream-related sensors
- alarm-related sensors
- binary sensors
- DVR and NVR information entities
- storage information entities
- playback service controls

The exact entity set depends on device model, firmware behavior, enabled streams, and channel availability.

## 🛠 Services

### Core PTZ services
- `ha_hikvision_bridge.ptz`
- `ha_hikvision_bridge.goto_preset`
- `ha_hikvision_bridge.zoom`
- `ha_hikvision_bridge.focus`
- `ha_hikvision_bridge.iris`
- `ha_hikvision_bridge.ptz_return_to_center`

### Playback services
- `ha_hikvision_bridge.playback_seek`
- `ha_hikvision_bridge.playback_stop`

## 🚀 Installation

### Option 1 — HACS (recommended)

1. Open **HACS**
2. Go to **Integrations**
3. Open the menu in the top-right corner
4. Select **Custom repositories**
5. Add:

   ```text
   https://github.com/skstussy/ha-hikvision-bridge
   ```

6. Choose category: **Integration**
7. Install the repository
8. Restart Home Assistant

### Option 2 — Manual install

1. Download the latest release archive
2. Extract the folder:

   ```text
   custom_components/ha_hikvision_bridge
   ```

3. Copy it into your Home Assistant config directory:

   ```text
   /config/custom_components/ha_hikvision_bridge
   ```

4. Restart Home Assistant

## ⚙️ Configuration

After installation:

1. Go to **Settings → Devices & Services**
2. Click **Add Integration**
3. Search for **HA Hikvision Bridge**
4. Enter the DVR or NVR connection details
5. Complete setup and allow entity creation

## 🧠 Usage

### Dashboard usage
Use the built-in [Home Assistant picture entity card](https://www.home-assistant.io/dashboards/picture-entity/).
Replace the example entity ID with a camera from this integration.

The optional [Hikvision Bridge card](https://github.com/skstussy/ha-hikvision-bridge-card) is installed separately. Use a compatible card build that plays video through Home Assistant camera entities and reads `playback_active`. Each camera and its related sensors expose the recorder's `entry_id`. Use that ID to restrict card discovery to one recorder, or specify `camera_entity` in a manual camera list when recorders share a channel number. The bridge supports listening through the camera player when audio is available. It does not provide a microphone uplink.

```yaml
type: picture-entity
entity: camera.front_yard
camera_view: live
```

### Automation usage
These services can be used in:

- automations
- scripts
- dashboard button cards
- custom panels

### Example service call: playback seek

```yaml
service: ha_hikvision_bridge.playback_seek
target:
  entity_id: camera.front_yard
data:
  timestamp: "2026-04-01T14:05:00"
```

### Example service call: playback stop

```yaml
service: ha_hikvision_bridge.playback_stop
target:
  entity_id: camera.front_yard
```

## 🔐 ISAPI prerequisites

These are strongly recommended for stable setup.

- Authentication set to **Digest / Basic**
- **Virtual Host** enabled on the DVR or NVR
- Camera Virtual Host endpoints enabled and reachable
- DVR and camera credentials synced manually where possible
- Main and sub streams configured consistently across cameras
- PTZ channels mapped correctly

### Recommended setup pattern

1. Configure and validate the DVR or NVR first
2. Confirm Virtual Host access for each camera
3. Confirm live stream availability
4. Install this integration
5. Configure a picture entity card
6. Test PTZ, stream mode switching, and playback
7. Refine the dashboard once the backend is stable

## 📌 Roadmap / backlog

### Test rebooting and add reboot feature if stable
Endpoint under evaluation:

```xml
POST /ISAPI/System/reboot
<?xml version="1.0" encoding="UTF-8"?>
<reboot/>
```

### Add controls for speaker and microphone
- Speaker volume control
- Microphone volume control
- Fix volume mismatch compared with the Hikvision app
- Required groundwork before JavaScript PTZ and audio control expansion

### Walkie-talkie over ISAPI and WebRTC
- Build a native implementation instead of depending on WebRTC Camera Card
- Refer to go2rtc and WebRTC Camera Card patterns only as implementation references

### PTZ control element refinement
- Build a cleaner one-object control experience in the custom Lovelace card using LitElement

### Auto tracking
- Add Frigate support first
- Then evaluate plug-and-play tracking via Frigate topics or built-in tracking approaches

### Debug system
- Filterable logging for categories such as playback, PTZ, and streaming
- Focus on non-200 request and response logging

## ⚠️ Notes and limitations

- Hikvision behavior varies significantly by model and firmware
- Some ISAPI features are documented but not actually supported in practice
- Some cameras do not support autofocus or other advanced functions over ISAPI
- Playback depends on recordings actually existing at the requested timestamp
- WebRTC behavior can still depend on your Home Assistant stream environment and network path

## 🧪 Best fit

This integration is especially useful for users who:

- need PTZ to work on Hikvision systems where ONVIF is not enough
- prefer observed working behavior over clean spec assumptions
- want a Home Assistant-native workflow for both live and recorded views
- are building a polished dashboard around Hikvision camera control

## 🙌 Final note

This repository exists because of persistence, testing, many rewrites, and a willingness to keep going until the behavior matched the real hardware.

> With enough curiosity and enough iteration, people can now build far more than they could before.

If this project helps you, a star, issue report, support, or contribution is appreciated.
