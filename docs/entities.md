# Entities and signals

Use **Developer Tools → States** to inspect an entity. Names vary by installation. Match related entities using `entry_id` for the recorder and `channel` for the camera. The `bridge_role` attribute distinguishes many related sensors.

## Camera

| Attribute | What it tells you |
| --- | --- |
| `channel`, `entry_id` | Which recorder channel the entity controls. Use these values in automations. |
| `online`, `identity_uncertain` | Whether the recorder reports connectivity and whether identity needs confirmation. Missing online data is inconclusive. |
| `identity_revision` | An opaque reference for detecting a changed camera when restoring a PTZ position. |
| `stream_id`, `stream_profile`, `available_stream_profiles` | The current stream and available choices. The channel number and stream ID have different meanings. |
| `stream_settings` | Reported main and sub-stream dimensions, codec, maximum frame rate in hundredths of a frame per second, bitrate mode and configured bitrate in kbps. These are recorder settings. |
| `display_key` | Opaque camera reference for per-user video sizing in the browser. |
| `ptz_supported`, `ptz_unsupported_reason` | Whether the bridge can issue PTZ commands and any reported limitation. |
| `talkback_supported`, `talkback_codec` | Whether the recorder advertises a unique supported speaker route for this camera and which G.711 codec it uses. |
| `playback_supported`, `playback_active`, `playback_error` | Recording support, source selection and playback errors. |

An idle camera can be healthy. A restored unavailable entity can still appear in the registry after a failed setup. Confirm a current channel attribute and then open live video.

The optional [fullscreen HD camera](streaming.md#automatic-fullscreen-hd) has `bridge_role: fullscreen_main` and `source_channel`. It serves live video only. Use the original camera entity for controls, playback and automations.

## Two-way audio

Open a single live camera as a Home Assistant administrator over HTTPS. Hold the microphone button, grant browser permission if prompted and wait for **Mic live**. Release to stop. If you released the button while granting permission, press it again. Camera sound on this card mutes during talk by default. Audio Sentinel works independently.

The bridge checks the recorder's proxy channels and [ISAPI two-way audio inventory](https://raw.githubusercontent.com/loozhengyuan/hikvision-sdk/master/resources/isapi.pdf#page=123). It requires an explicit video input mapping with G.711 μ-law or A-law. A recorder speaker, a microphone on a video stream or a camera model name alone cannot establish that mapping. If the microphone button is missing, check the camera attributes above and the card's **Show two-way audio** setting.

The bridge checks the mapping and whether the route is idle again when you start. Some recorders use different numbers for the camera, the speaker and the address used to open it. For example, camera 8 can have speaker ID 8008 and use proxy channel 9. The bridge reads the proxy address from the recorder and verifies that it points to the same speaker, camera and codec before sending audio. No channel offset or YAML setting is needed.

One administrator can talk per recorder for up to 60 seconds. The browser sends mono audio through the Home Assistant connection. The bridge forwards it using the recorder connection's existing HTTP or HTTPS settings. Use HTTPS with certificate verification for an authenticated, encrypted recorder connection. The bridge does not save a recording of your voice. Test at the camera to confirm speaker output, as discovery only confirms advertised capabilities.

## Camera speakers

Each camera with a verified two-way audio route gets a **Speaker** media player on the same device. Check the actual entity ID under **Settings → Devices & services → Entities**. The examples below use placeholder IDs. Camera microphones, the recorder's own audio output and Channel Zero do not qualify as speakers. A speaker becomes unavailable if the bridge loses its route or cannot verify the camera.

These are [Home Assistant media players](https://www.home-assistant.io/integrations/media_player/). Users with permission to control these entities can play announcements through the physical speakers. Check who can access them. Live microphone Talk still requires an administrator. The bridge does not publish a Cast, AirPlay or Bluetooth device.

### First test

1. Choose a camera where a short sound will be appropriate. Start with a low announcement volume.
2. Open **More → Camera speakers** in the full card. Press **Test** on that camera only. This plays a short chime without using TTS or your microphone. Check the sound at the camera.
3. Select one or more speakers, choose a TTS engine, enter a short message and press **Announce**. The selected provider processes the text. Use a local provider such as Piper to keep speech generation local.
4. **Stop** interrupts the announcement and clears pending messages for that speaker. It leaves live Talk and listening settings alone.

**Idle** means no announcement is playing. **Last announcement failed** stays visible until the next attempt. If the route cannot be verified, check the camera assignment on the recorder and let the bridge refresh before retrying. If the speaker is in use, end the other Talk session first.

### Automations

For [text to speech](https://www.home-assistant.io/integrations/tts/), target your TTS engine and put the speakers under `media_player_entity_id`. The card and browser can be closed.

```yaml
action: tts.speak
target:
  entity_id: tts.piper
data:
  media_player_entity_id:
    - media_player.main_gate_speaker
    - media_player.garage_speaker
  message: "Your delivery has arrived."
  cache: false
```

For a reusable group across dashboards and automations, create a [media player group](https://www.home-assistant.io/integrations/group/) in HA. You can also use YAML. Merge the following entry with any existing `media_player` configuration. Use the resulting group entity as the speaker target. Card presets are browser-local shortcuts.

```yaml
media_player:
  - platform: group
    name: Outside speakers
    entities:
      - media_player.main_gate_speaker
      - media_player.garage_speaker
```

To play a local chime, upload it to **Media → My media**, then use its media source ID.

```yaml
action: media_player.play_media
target:
  entity_id: media_player.main_gate_speaker
data:
  media_content_id: media-source://media_source/local/chime.wav
  media_content_type: music
```

### Playback limits

- Use short WAV, MP3, Ogg or FLAC clips up to 45 seconds and 8 MiB. HA needs FFmpeg on its executable path. The bridge converts audio to 8 kHz mono G.711. Direct HTTP links and arbitrary filesystem paths are rejected.
- The announcement volume is a software level, initially 50% after startup. It leaves the camera hardware volume, browser speaker volume and intercom gain unchanged.
- Each recorder plays one announcement at a time, in arrival order. Up to 16 more requests can wait. A job expires after three minutes in the queue. Live Talk cuts off the current announcement. Waiting jobs continue when Talk finishes. A camera playing a recording cannot accept an announcement.
- The player shows preparation and playback. Its attributes include `queued`, `talk_active` and `announcement_error`. Acceptance of an action means the request was queued. Confirm playback at the camera during setup.
- Sentinel suppresses speech alerts on the transmitting camera during playback and for two seconds after the last packet. This can suppress nearby speech too. Other sound categories and other cameras remain active, so a chime can still trigger a sound automation.

## Set up motion notifications

For a motion automation, choose the camera's **Motion Alarm** binary sensor. Set **To** to **Detected** (`on`) and leave **From** blank so the first report after a reconnect can trigger it. **Motion today** is a separate numeric sensor for counting detections.

**Why can Motion Alarm be unavailable while the camera is online?** The bridge waits for a motion start or stop for that channel on the current event stream. A restart or reconnect discards the live state. An offline camera also needs a new report when it returns. The daily count and last detection survive a reconnect, so an earlier detection can appear alongside **Awaiting first report**. Heartbeats and other cameras' events do not confirm that this camera is clear.

Inspect `motion_report_status` on **Motion today**. `awaiting_report` means the stream is connected and no current state has been received. `reported` confirms the bridge has a state. `disconnected`, `offline` and `unverified` distinguish a lost event stream, an offline camera and uncertain camera identity. If motion in view still leaves the sensor waiting, check the recorder's motion log and **Notify Surveillance Center** linkage for that channel.

The bridge opens a connection from Home Assistant to the recorder’s [ISAPI event stream](https://enpinfo.hikvision.com/unzip/20210507165058_24612_doc/pdf.pdf#page=15). You do not need to point the recorder’s Alarm Host at port 8123, configure a webhook or change Home Assistant’s HTTPS settings for this connection.

1. On the recorder, choose one channel under **Event → Motion Detection**. Some firmware puts this under **Basic Event**. Check that detection is enabled, the area covers the test location and the arming schedule includes the test time.
2. Under **Linkage Method**, enable **Notify Surveillance Center** (also called **Notify the surveillance center**). Leave **Trigger Recording** and any other actions selected. Save and reopen the channel to verify both settings. Recording alone can leave the bridge receiving only heartbeats.
3. In the bridge card, select that camera and open **Alarms → Recent messages**. Check that the event stream is connected. Walk through the detection area, leave it empty, and check the same channel for both rows below.
4. Repeat for each channel you want to monitor. Avoid copying a whole channel configuration over other cameras’ detection areas, schedules or recording rules.

| Report in Recent messages | Expected result |
| --- | --- |
| `VMD · CH 1 active` with **Applied** | The camera’s **Motion Alarm** turns on. |
| `VMD · CH 1 inactive` with **Applied** | The same sensor turns off. |
| `videoloss · CH 0 inactive` | A recorder heartbeat. It cannot clear camera motion. Some versions show **Channel not found** for this message. |

### If motion stays active

Check **Events applied** and the channel in **Recent messages**. Another active report may mean new movement. A person passing by can keep the area busy, but an unchanged event count gives no evidence of another report. An inactive motion report clears the camera immediately. If no stop arrives, the bridge resets **Motion Alarm** 30 seconds after the most recent accepted active report for that camera. Other channels and heartbeats do not extend the timer. A disconnected stream makes the alarm unavailable.

Compare **Motion Start** and **Motion Stop** in the recorder’s log with the card’s receipt times. Check the clocks and time zones first. If the recorder logs a stop but the bridge receives no inactive report, the card shows **Idle · 30 s timeout** after the timer expires. The binary sensor exposes `cleared_by_timeout: true` until the next accepted motion report. A timeout preserves **Last motion** and adds no event to **Recent messages**. It indicates silence on the stream, so it cannot confirm that the scene is empty. An off-to-on automation can fire again after the reset. To track separate bursts within the same active period, trigger on increases in **Motion today**. If an inactive report appears but was skipped, check its channel and the reason shown in the card. Capture the relevant rows before reconnecting, which clears the message history.

If the recorder itself has no motion entry, verify the channel’s schedule, grid, sensitivity and supported target types. Test one change at a time with the same walk. Some channels expose only basic grid detection. A working video recording alone does not establish that the detector triggered.

If times differ, compare the same event in **Recent messages** and the NVR log. Check UTC offsets and verify that the recorder can synchronize with its configured NTP server. An enabled NTP setting alone does not prove the last synchronization succeeded. Changing the recorder clock can affect how recordings are indexed.

For an **HDD Full** alert, check the recorder’s separate **Exception → HDD Full** linkage. A zero free-space reading alone does not establish that the recorder sent an exception. Leave recording and overwrite settings unchanged during testing.

### Last motion for the selected camera

With a bridge and card that support `last_motion_at`, open **Alarms → Selected camera → Last motion**. The card shows the local date and time when the bridge last received an accepted active motion report for that camera. It uses Home Assistant’s receipt time, so an incorrect recorder clock cannot move it forward or backward.

In **Developer Tools → States**, find the camera’s **Motion Alarm** binary sensor and inspect `last_motion_at` (ISO 8601 UTC). Repeated active reports update the time even if the sensor is already on. A clear, a heartbeat or an event on another camera leaves it unchanged. No report means the bridge has no timestamp yet. This value survives reconnects and is restored from the rolling history for cameras with a verified identity. Replacing the camera resets its history.

### Review the last 30 days

Open **Alarms → Motion today** on the full card. Select a camera to see its daily totals. The calendar covers today and the previous 29 dates in Home Assistant’s time zone. **0** means monitoring ran and the bridge counted no detections. **—** means the bridge has no samples. An asterisk marks a partial day. History starts when the updated bridge begins receiving events. It cannot reconstruct earlier detections from existing recordings.

Choose a day with detections, then select a time to open **Playback** ten seconds before that detection. **Older** and **Newer** page through busy days. The list displays times in the browser’s time zone. The bridge uses the recorder’s event timestamp for replay if it includes a time zone and is within 15 minutes of receipt. Otherwise it uses the bridge’s receipt time. Keep the recorder and Home Assistant clocks synchronized. Playback still requires available footage, recording access and an enabled Playback panel. If motion starts a new recording, the preceding ten seconds may be unavailable. Check pre-record settings on the NVR.

**How counting works.** A valid active motion report starts one detection. Increasing `activePostCount` values extend the same detection. A clear followed by motion starts a new detection. A restart from a higher post number to 1 starts a new detection. On recorders that repeatedly send post 1, a gap of at least 10 seconds between those reports starts a new detection. Faster repeats stay together. This is an estimate when the recorder omits stop reports. The alarm reset timer remains 30 seconds. Reports without post numbers use the 30-second gap. Reports in the same second share one link. Counts describe reported motion episodes, not people.

**More motion than usual** appears when a camera reaches at least 150% of its usual count and at least three detections above it. The comparison uses the median count through this minute on the same weekday over the previous four weeks. It needs at least three matching days with the camera and stream observed in at least 95% of five-minute intervals. Before that, the card shows learning progress. A connected stream cannot establish that the camera’s motion rules are configured. Verify the linkage and a walk test first.

The **Motion today** sensor (`bridge_role: motion_today`) exposes the count as its state. Automations can watch `more_than_usual` and inspect `typical_by_now`, `unusual_threshold`, `sample_days`, `monitoring` and `motion_days`. Individual timestamps are fetched only when a day is opened. The bridge stores counts and timestamps locally without images, video or recorder URLs. It uses a hashed camera identity for reloads. Cameras without a stable serial or address retain history only in memory. Removing the integration deletes its motion archive.

## Why alarms can show incomplete coverage

The **Alarm Stream Connected** binary sensor reports whether the recorder event connection is open. A connection can be healthy before any alarm messages arrive. Each camera alarm, disk alarm and physical input needs its own report on the current connection. The card shows **Awaiting alarm reports** until a state is known, then counts active and unknown states separately. Older cards call this **Incomplete coverage**. An active report can still appear alongside unknown states.

| Attribute | Interpretation |
| --- | --- |
| `stream_connected_at` | Start of this connection. The message and event counters reset on reconnect. |
| `alarm_messages_received` | Total parsed notifications, including heartbeats, applied reports and ignored events. |
| `alarm_heartbeats`, `alarm_last_heartbeat` | Count and most recent receipt time for inactive video-loss heartbeats on channel 0. |
| `alarm_events_ignored` | Other notifications that could not be applied to an alarm state. |
| `alarm_events_applied` | Recognized reports assigned to alarm states. |
| `alarm_recent_messages` | Up to 50 non-heartbeat summaries, newest first, for this recorder connection. Excluded from Recorder history. |
| `alarm_inventory_available`, `alarm_input_ids` | Whether input discovery succeeded and which inputs are known. An inventory of four inputs says nothing about their current states. |
| `last_event_type`, `last_event_channel`, `last_event_state`, `last_event_at` | Most recent event details available to the bridge. |

A heartbeat indicates that the recorder is communicating. It cannot establish whether an alarm is active or clear. An inactive video-loss report for a specific camera still clears that camera's video-loss alarm. The heartbeat count and timestamp refresh on regular polls. The channel 0 heartbeat does not establish whether the optional [Channel Zero video feed](streaming.md#channel-zero-grid) is available.

Expand **Alarms → Recent messages** for the receipt time, event type, channel or input, state and outcome. The list covers the entire recorder. The reported state count covers only the selected camera and the recorder. For example, five camera alarms, two disk alarms and four inputs add up to eleven states. Repeated messages and unrecognized types can raise the message count without adding any reports. Ignored messages appear on the next regular update. No raw XML or images are stored. The list starts empty on each new connection.

Compare the recorder log with the counters and last event time after normal activity. On disconnect the bridge marks alarm states unavailable. A quiet or unsupported signal can remain unknown.

## Storage

Disk status comes from a separate poll. Healthy storage can coexist with missing disk alarm reports. When a disk lacks a measurement, the corresponding combined total can be unknown. Zero free space is a valid measurement. Confirm disk status on the recorder if a warning appears.

## Monitoring

On the **Audio Stream Status** sensor (`bridge_role: audio_native_stream_status`), compare `native_stream_last_audio` and `frames_ingested` for that camera. Recorder-wide `sentinel_listening` and `sentinel_diagnostics` are repeated on each channel. Read them once per recorder. See [Audio Sentinel](audio-sentinel.md).

Optional [video classification](optional-runtimes.md) reports the latest snapshot result. A previous label can remain after monitoring stops. Use detection events for new observations.
