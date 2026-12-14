# Recorder-wide Audio Sentinel

On the full card, open **Sentinel → Choose cameras**. Clear the selection, check the microphones to include and select **Start monitoring** or **Apply selection**. Select **All cameras, including new ones** to include future cameras automatically. Checking individual channels saves those recorder channel numbers, even if you check every current camera. A replacement camera on a selected channel will also be monitored. Use **Stop Audio Sentinel** to stop monitoring without forgetting the selection. Previously enabled recorders keep their existing all-camera setting after upgrading.

Alternatively, call this action as an administrator or from an automation. Set `enabled` to `false` to stop. Supply `entry_id` if you have multiple recorders.

```yaml
action: ha_hikvision_bridge.audio_sentinel
data:
  enabled: true
  channels: [1, 4, 5]
```

Use `channels: all` for all cameras. Omitting `channels` keeps the saved selection, which defaults to all for existing installations. An empty list or an unknown channel is rejected. The switch and selection persist after a restart. Use only where you have permission to monitor audio. Excluded cameras retain their separate monitoring controls. Existing compatible 16 kHz taps can be reused. Deselecting a camera releases streams started by Sentinel and leaves independent streams running. An explicit individual stop excludes that channel until the group restarts. Sentinel uses the active stream and can fall back to another profile when the recorder reports no audio on the active profile.

## Check processing delays

In Developer Tools → States, open an Audio Stream Status sensor. Each channel on the recorder shows the same `sentinel_diagnostics`. Compare two readings taken a minute apart. `windows` counts incoming analysis windows, `analysed` counts completed evaluations and `sentinel_dropped` counts windows replaced before processing. All three reset when Sentinel starts. Changing cameras while running retains the counters.

Timings average up to 32 recent evaluations. `queue_ms` measures time in Sentinel's queue, `executor_wait_ms` measures the wait for a Home Assistant worker, `model_ms` measures classification and `resume_ms` measures the delay before the Home Assistant event loop resumes. A channel supplies a window every 480 ms. With eight channels the worker has about 60 ms per evaluation, including scheduling. If skipped windows increase rapidly, try fewer channels and compare the change in counters over the same interval.

## Trigger an automation

Each matching sound fires `ha_hikvision_bridge_audio_detected`. Filter by `sentinel: true` to limit triggers to all-camera recognition. Use **Developer Tools → Events** to listen for the event. The event includes `entry_id`, `camera_key`, `recorder_serial`, `camera_id`, `channel` (string), `camera_name`, `label`, `confidence`, `threshold`, `source` and `backend`. The existing `ha_hikvision_bridge_gunshot_detected` event is also emitted for a matching label. Results are estimates and can be wrong. Do not rely on them for emergency response.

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

Supported labels include the following groups.

- `baby_cry`, `birdsong`, `car_alarm`, `cat_meow`, `dog_bark`, `dog_howl`
- `door_slam`, `doorbell`, `engine`, `fire_alarm`, `fireworks`, `footsteps`
- `glass_break`, `gunshot`, `horn`, `impact`, `insect`, `knock`
- `music`, `power_tool`, `rain`, `rooster`, `scream`, `shout`
- `siren`, `smoke_alarm`, `speech`, `thunder`, `vehicle`, `wind`

## Operation

A recent successful model evaluation counts as listening even in silence. The default threshold is 70% per camera. Set it in the Audio panel. Lower values can produce more false alerts. Matching labels repeat at most once per camera per rearm interval (12 seconds by default). Several different sounds can trigger from the same window. The notification blueprint groups repeated notices by channel and label. Events appear without the dashboard open. Phone delivery needs an automation with a configured notify action.

The card reports waiting channels and skipped analysis windows. If the count remains low, check camera audio settings, FFmpeg availability, network capacity and CPU use. The monitor checks streams every 10 seconds and retries stalled connections. Model errors retry after five minutes. For an offline installation, put the exact verified file at `.storage/ha_hikvision_bridge/yamnet-v1.h5` under the Home Assistant config directory before enabling.

## Model

The built-in NumPy implementation uses [Google YAMNet](https://github.com/tensorflow/models/tree/master/research/audioset/yamnet) and its [class map](https://github.com/tensorflow/models/blob/master/research/audioset/yamnet/yamnet_class_map.csv). It reads only the [published weights](https://storage.googleapis.com/audioset/yamnet.h5) with SHA-256 `13c3308955bbfaef262f175ac9c40e47b134573a93984f009220dd7cc12a1744`. This file is cached locally and excluded from the integration package. The model uses 16 kHz mono samples and overlapping windows. Each recorder has one inference worker with a bounded queue. No clips are sent to Google or included in automation events.
