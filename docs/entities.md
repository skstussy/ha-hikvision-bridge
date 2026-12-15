# Entities and signals

Use **Developer Tools → States** to inspect an entity. Names vary by installation. Match related entities using `entry_id` for the recorder and `channel` for the camera. The `bridge_role` attribute distinguishes many related sensors.

## Camera

| Attribute | What it tells you |
| --- | --- |
| `channel`, `entry_id` | Which recorder channel the entity controls. Use these values in automations. |
| `online`, `identity_uncertain` | Whether the recorder reports connectivity and whether identity needs confirmation. Missing online data is inconclusive. |
| `identity_revision` | An opaque reference for detecting a changed camera when restoring a PTZ position. |
| `stream_id`, `stream_profile`, `available_stream_profiles` | The current stream and available choices. The channel number and stream ID have different meanings. |
| `ptz_supported`, `ptz_unsupported_reason` | Whether the bridge can issue PTZ commands and any reported limitation. |
| `playback_supported`, `playback_active`, `playback_error` | Recording support, source selection and playback errors. |

An idle camera can be healthy. A restored unavailable entity can still appear in the registry after a failed setup. Confirm a current channel attribute and then open live video.

## Set up motion notifications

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

Check **Events applied** and the channel in **Recent messages**. Another active report may mean new movement. A person passing by can keep the area busy, but an unchanged event count gives no evidence of another report. The bridge waits for an inactive motion report on the same channel. It does not infer a clear from elapsed time or a heartbeat.

Compare **Motion Start** and **Motion Stop** in the recorder’s log with the card’s receipt times. Check the clocks and time zones first. If the recorder logs a stop but the bridge receives no inactive report, the sensor can stay on. An automation triggered only by a transition from off to on cannot fire again until it resets. If an inactive report appears but was skipped, check its channel and the reason shown in the card. Capture the relevant rows before reconnecting, which clears the message history.

For an **HDD Full** alert, check the recorder’s separate **Exception → HDD Full** linkage. A zero free-space reading alone does not establish that the recorder sent an exception. Leave recording and overwrite settings unchanged during testing.

## Why alarms can show incomplete coverage

The **Alarm Stream Connected** binary sensor reports whether the recorder event connection is open. A connection can be healthy before any alarm messages arrive. Each camera alarm, disk alarm and physical input needs its own report on the current connection. The card shows **Awaiting alarm reports** until a state is known, then the number reported. Older cards call this **Incomplete coverage**. An active report can still appear alongside unknown states.

| Attribute | Interpretation |
| --- | --- |
| `stream_connected_at` | Start of this connection. The message and event counters reset on reconnect. |
| `alarm_messages_received` | Parsed recorder notifications, including messages the bridge does not apply. |
| `alarm_events_applied` | Recognized reports assigned to alarm states. |
| `alarm_recent_messages` | Up to 50 summaries, newest first, for this recorder connection. Excluded from Recorder history. |
| `alarm_inventory_available`, `alarm_input_ids` | Whether input discovery succeeded and which inputs are known. An inventory of four inputs says nothing about their current states. |
| `last_event_type`, `last_event_channel`, `last_event_state`, `last_event_at` | Most recent event details available to the bridge. |

Expand **Alarms → Recent messages** for the receipt time, event type, channel or input, state and outcome. The list covers the entire recorder. The reported state count covers only the selected camera and the recorder. For example, five camera alarms, two disk alarms and four inputs add up to eleven states. Repeated messages and unrecognized types can raise the message count without adding any reports. Ignored messages appear on the next regular update. No raw XML or images are stored. The list starts empty on each new connection.

Compare the recorder log with the counters and last event time after normal activity. On disconnect the bridge marks alarm states unavailable. A quiet or unsupported signal can remain unknown.

## Storage

Disk status comes from a separate poll. Healthy storage can coexist with missing disk alarm reports. When a disk lacks a measurement, the corresponding combined total can be unknown. Zero free space is a valid measurement. Confirm disk status on the recorder if a warning appears.

## Monitoring

On the **Audio Stream Status** sensor (`bridge_role: audio_native_stream_status`), compare `native_stream_last_audio` and `frames_ingested` for that camera. Recorder-wide `sentinel_listening` and `sentinel_diagnostics` are repeated on each channel. Read them once per recorder. See [Audio Sentinel](audio-sentinel.md).

Optional [video classification](optional-runtimes.md) reports the latest snapshot result. A previous label can remain after monitoring stops. Use detection events for new observations.
