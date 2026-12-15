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
