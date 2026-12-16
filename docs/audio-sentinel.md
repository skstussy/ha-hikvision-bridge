# Audio Sentinel

Audio Sentinel identifies sounds on selected recorder channels and sends events to Home Assistant. It starts **off**. Monitoring continues when you close the dashboard. The speaker only plays the currently selected feed. You can leave it muted while Sentinel listens.

## Start with two microphones

1. Confirm the camera streams have audio and Home Assistant can run FFmpeg. Only monitor audio where you have permission.
2. As an administrator, open **Sentinel → Choose cameras** on the full card. Clear the selection, check two channels and choose **Start monitoring**. Allow time for the first model download, about 15 MB. Recorder-wide recognition runs locally with NumPy and needs no TensorFlow installation.
3. Check the listening count and select a microphone to view its camera. A channel counts as listening when it has completed analysis within the last 15 seconds, even in silence. A detected label appears briefly over the matching live view.
4. [Set up an automation](#trigger-an-automation) for notifications. Compare the processing counters before adding more cameras.

## Talk from Sentinel

Select a microphone tile to view its camera. Administrators on HTTPS can use **Talk to** on a [compatible camera](entities.md#two-way-audio). Check the name beside the button, hold it until **Mic live** appears, then release to stop. With tap mode, press **End talk** to stop. The transmitting camera shows **Talk live** in the microphone list. Selecting a different camera ends talk.

Talking preserves the selected microphones, thresholds and monitoring state. The bridge keeps analysing camera audio. To reduce feedback from the camera speaker, it ignores the `speech` label on that camera for analysis windows ending during transmission or within two seconds of the last outgoing audio block. Those speech results produce no Sentinel detections, history entries or notifications. This also covers real speech from someone near that camera during that interval. Other enabled labels and other cameras continue normally. The filter cannot remove echoes picked up on a neighbouring camera.

## Choose sounds

Open **Sentinel → Choose sounds** as an administrator. Search by name and tick the sounds you want. Search only filters the list. **Clear all** lets you start a new selection, and **Restore defaults** selects the original 30. Select at least one label and press **Save sounds**. Cancel discards edits.

The recorder selection applies to all microphones without a per-camera profile. Saving leaves the monitoring switch and camera selection unchanged. Existing installations keep the original selection. The extra categories use the same local YAMNet inference pass.

### Camera profiles

Select a camera and choose **Sentinel → Camera sounds**. Each profile replaces the recorder sound list for that channel. An omitted threshold uses the existing camera classifier threshold. Profiles follow channel numbers, including when a camera is replaced. Recheck profiles after moving cameras.

Send profile changes separately from recorder-wide settings. The following example sets two labels for channel 1 and removes the override for channel 2. The service accepts confidence fractions from 0.01 to 1. Other channels keep their existing profiles.

```yaml
action: ha_hikvision_bridge.audio_sentinel
data:
  sound_profiles:
    "1":
      sounds: [birdsong, speech]
      thresholds:
        birdsong: 0.85
    "2": inherit
```

### Recorder defaults

To change labels without starting or stopping the microphones, use this action. Replace the example list with `sounds: default` to reset. Supply `entry_id` for multiple recorders.

```yaml
action: ha_hikvision_bridge.audio_sentinel
data:
  sounds: [birdsong, dog_bark, speech, helicopter]
```

## Read sound history

Each microphone shows its daily Sentinel count. Select a camera and choose **30-day history** for the calendar. Select a day to see sounds, confidence and times. Playback requests footage from ten seconds earlier if the recorder has it. Availability of audio in the recording depends on the recorder.

The **Sentinel detections today** sensor counts emitted Sentinel events after confidence and rearm checks. Several labels in one window can produce separate events. A prolonged sound can trigger again after its rearm interval. Individual monitoring, skipped windows and ambient analysis do not count. The sensor exposes `sound_counts`, `last_sound_at`, `monitoring` and `more_than_usual` for automations.

Counts use the Home Assistant time zone. A dash means no observed data. Zero means the microphone was observed without a qualifying event. An asterisk indicates partial coverage. Coverage samples listening at five-minute intervals and cannot guarantee every window was analysed. Comparisons use at least three sufficiently covered matching weekdays. Changing thresholds, microphones or labels can affect comparisons.

History starts when the updated bridge observes each microphone. The private local store retains 30 calendar days of totals and the newest 512 event details per day per camera. It contains no recordings. Earlier detections cannot be reconstructed from the last label.

## Stop individual monitoring

Select the camera and use **Stop monitoring** beside its name. An **Individual session** runs independently of the recorder-wide selection. **Stop Audio Sentinel** stops Sentinel. The speaker button changes only what you hear. A stream warning can coexist with incoming audio. Check the last audio time and frame count.

## Select channels

| Choice | After a restart or a change of camera |
| --- | --- |
| Individual checkboxes and **Apply selection** | Retains those channel numbers. A replacement on a selected channel is included. Checking every existing camera still makes a fixed list. |
| **All cameras, including new ones** | Automatically includes future channels. Existing all-camera installations retain this setting on upgrade. |
| **Stop Audio Sentinel** | Stops recorder-wide analysis and remembers the choice of cameras. Independently started streams can keep running. |

To start Sentinel from **Developer Tools → Actions**, use an administrator account and replace the channel numbers with your own. You can also use this action in an automation. Set `enabled` to `false` to stop. Supply `entry_id` if you have multiple recorders.

```yaml
action: ha_hikvision_bridge.audio_sentinel
data:
  enabled: true
  channels: [1, 2]
```

Use `channels: all` for all cameras. Omitting `channels` keeps the saved selection. With no saved selection, enabling Sentinel includes all channels. An empty list or an unknown channel is rejected.

Sentinel can reuse a compatible 16 kHz stream. When the recorder reports that the active video profile lacks audio, the bridge can select another audio profile without changing the video. Deselecting a camera releases streams started by Sentinel. Stopping an individual stream pauses that channel until the group restarts.

## Check processing delays

In **Developer Tools → States**, open an Audio Stream Status sensor (`bridge_role: audio_native_stream_status`).

| Symptom | Check |
| --- | --- |
| Waiting for a channel | Compare `frames_ingested` and `native_stream_last_audio` over time. Verify the profile has audio and the recorder can provide another RTSP stream. |
| Frames advance but skipped windows rise | Check `sentinel_listening` and `sentinel_missing`. Try fewer microphones to reduce the analysis load. |
| Listening with no alerts | Check the threshold and listen for the event below. A notification requires an automation. |
| Model unavailable | The bridge checks the cached file and downloads a verified replacement if it is damaged. For an offline installation, restore the exact file listed below. |
| Microphone shutdown incomplete | Check `sentinel_cleanup_pending` on Audio Stream Status. While monitoring continues, the bridge retries pending stops. After stopping the group, use **Retry stop**. If the warning persists, check the Home Assistant logs. |

Use the **Audio Stream Status** sensor for `frames_ingested`, `sample_count` and `native_stream_last_audio`. Other audio sensors omit these counters and timestamps. After 15 seconds without a new evaluation, current sound indicators expire. Historical labels and events stay available.

Each channel on the recorder shows the same `sentinel_diagnostics`. Compare two readings taken a minute apart. `windows` counts incoming analysis windows, `analysed` counts completed evaluations and `sentinel_dropped` counts windows replaced before processing. All three reset when Sentinel starts. Changing cameras while running retains the counters.

Timings average up to 32 recent evaluations. `queue_ms` measures time in Sentinel's queue, `executor_wait_ms` measures the wait for a Home Assistant worker, `model_ms` measures classification and `resume_ms` measures the delay before the Home Assistant event loop resumes.

Each microphone starts with a 975 ms analysis window every 480 ms. Sentinel uses the last two evaluations and the number of microphones supplying audio to adjust the interval (`step_ms`). This lets it respond to slowdowns before they show up in the longer diagnostic averages. It reduces overlap up to a maximum interval of 975 ms, then shortens the interval by at most 5% per result as processing speeds up. Less overlap can make brief sounds at window boundaries harder to recognise. If skipped windows keep increasing, try fewer microphones and compare another minute.

The bridge requests the audio track over RTSP and gives queued audio time to drain during startup. Check individual microphones separately. A rising `native_stream_dropped_chunks` means the capture queue overflowed before analysis. Sentinel discards partial windows across those gaps. For FFmpeg problems, compare `native_stream_warning_count`, `native_stream_last_warning` and `native_stream_last_warning_at`. These report a category and time without exposing stream URLs. Five seconds of decoded audio without another warning clears a transient warning from the current error field. The last warning remains available for troubleshooting.

## Trigger an automation

Each matching sound fires `ha_hikvision_bridge_audio_detected`. Filter by `sentinel: true` to match only recorder-wide Sentinel events, including a fixed selection. Use **Developer Tools → Events** to listen for the event. The event includes `entry_id`, `camera_key`, `recorder_serial`, `camera_id`, `channel` (string), `camera_name`, `label`, `confidence`, `threshold`, `source` and `backend`. The existing `ha_hikvision_bridge_gunshot_detected` event is also emitted for a matching label. Results are estimates and can be wrong. Do not rely on them for emergency response.

[Import the notification blueprint](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fskstussy%2Fha-hikvision-bridge%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Faudio_sentinel.yaml) or copy this example into a new automation in YAML mode. Remove the label filter to react to all supported sounds.

```yaml
alias: Audio Sentinel birdsong
mode: parallel
triggers:
  - trigger: event
    event_type: ha_hikvision_bridge_audio_detected
    event_data:
      sentinel: true
      label: birdsong
actions:
  - action: persistent_notification.create
    data:
      title: "Birdsong · Camera {{ trigger.event.data.channel }}"
      message: >
        {{ trigger.event.data.camera_name }} ·
        {{ (trigger.event.data.confidence * 100) | round | int }}% confidence
```

The default template includes these 30 labels.

- `baby_cry`, `birdsong`, `car_alarm`, `cat_meow`, `dog_bark`, `dog_howl`
- `door_slam`, `doorbell`, `engine`, `fire_alarm`, `fireworks`, `footsteps`
- `glass_break`, `gunshot`, `horn`, `impact`, `insect`, `knock`
- `music`, `power_tool`, `rain`, `rooster`, `scream`, `shout`
- `siren`, `smoke_alarm`, `speech`, `thunder`, `vehicle`, `wind`

These 30 additional labels are off by default.

- People and voices include `laughter`, `crying`, `singing`, `whistling`, `snoring`, `cough`, `sneeze` and `clapping`.
- Animals and outdoor sounds include `growling`, `purring`, `horse`, `cricket`, `frog` and `waves`.
- Transport includes `bicycle_bell`, `skidding`, `train`, `helicopter` and `airplane`.
- Home and workshop sounds include `lawn_mower`, `chainsaw`, `sliding_door`, `dishes`, `water_tap`, `vacuum_cleaner`, `keys_jangling`, `typing`, `alarm_clock`, `buzzer` and `hammer`.

The bridge maps selected [YAMNet classes](https://github.com/tensorflow/models/blob/master/research/audioset/yamnet/yamnet_class_map.csv) to stable automation labels. A label is a prediction and can be wrong.

## Operation

The default threshold is 70% per camera. Set it in the Audio panel. Lower values can produce more false alerts. Matching labels repeat at most once per camera per rearm interval (12 seconds by default). Several different sounds can trigger from the same window. The notification blueprint groups repeated notices by channel and label. Events appear without the dashboard open. Phone delivery needs an automation with a configured notify action.

The card reports waiting channels and skipped analysis windows. If the count remains low, check camera audio settings, FFmpeg availability, network capacity and CPU use. The monitor checks streams every 10 seconds and retries stalled connections. Model errors retry after five minutes. For an offline installation, put the exact verified file at `.storage/ha_hikvision_bridge/yamnet-v1.h5` under the Home Assistant config directory before enabling.

## Model

The built-in NumPy implementation uses [Google YAMNet](https://github.com/tensorflow/models/tree/master/research/audioset/yamnet) and its [class map](https://github.com/tensorflow/models/blob/master/research/audioset/yamnet/yamnet_class_map.csv). It reads only the [published weights](https://storage.googleapis.com/audioset/yamnet.h5) with SHA-256 `13c3308955bbfaef262f175ac9c40e47b134573a93984f009220dd7cc12a1744`. This file is cached locally and excluded from the integration package. The model uses 16 kHz mono samples and overlapping windows. Each recorder has one inference worker with a bounded queue. No clips are sent to Google or included in automation events. Home Assistant can retain event metadata, notifications and sensor history.
