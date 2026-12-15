# Optional runtimes

For microphone selection and sound notifications, start with [Audio Sentinel](audio-sentinel.md). It runs YAMNet with NumPy and needs FFmpeg to capture audio. The integration manifest requests `numpy>=1.26.0,<3`. The two features below use different packages.

| Feature | Requirements inside the Home Assistant runtime | On failure |
| --- | --- | --- |
| Recorder-wide Sentinel | NumPy, FFmpeg and the verified YAMNet weights | Check model and stream status. The monitor retries. |
| Separate individual audio classifier | NumPy, TensorFlow and TensorFlow Hub for YAMNet | Signal heuristics can still emit events. Check `classifier_runtime_backend` and `classifier_runtime_error`. |
| Snapshot object detection | Ultralytics, compatible PyTorch and torchvision, Pillow and a trusted detection model | A failed inference emits no detection event. Check the Video Runtime Status sensor. |

Installing HACS files or packages in a separate terminal app does not supply the optional ML libraries to Home Assistant. There is no validated automatic installation path for these optional libraries on managed Home Assistant OS. For a controlled test environment, verify imports and dependency compatibility in the process environment that runs Home Assistant. Keep model files outside the integration directory.

## Individual audio

Start a stream on the selected camera and check that the frame count advances. Enable the individual classifier if you need classification. The default TensorFlow Hub source may require a download. A `signal_heuristic` result indicates fallback. Levels and clipping can still be useful with classification off. Stop recorder-wide monitoring on that channel before changing its input manually.

## Snapshot detection

Video analysis starts disabled. The default `yolov8n.pt` can require a download. For local weights, set the trusted video model in integration options first. This example assumes an administrator has approved the exact path below and has verified the optional runtime.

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

With motion gating, the monitor samples at the idle interval until motion is reported. It then uses the frame interval. Disabling gating uses the frame interval throughout. Inference adds time to each cycle. The requested device setting alone does not confirm GPU use.

- Thresholds range from 0 to 1. The cooldown applies across labels on a camera, including one-shot checks. Zero allows every accepted detection to emit.
- The initial labels are person, car, truck, bus, motorcycle, bicycle, dog and cat. Omit `target_labels` to retain the filter. An empty list accepts all model classes. Inspect detection attributes and events for custom labels.
- `ha_hikvision_bridge_video_detected` carries the top label and confidence plus up to five detection records. Sensor results represent the last analyzed snapshot. They can remain after the monitor stops.
- The monitor and video settings are held in memory. Reapply them after a reload or restart. Stop a persistently failing monitor and check `runtime_status` and `runtime_error` before retrying.

```yaml
action: ha_hikvision_bridge.video_stop_monitor
data:
  channel: "1"
```
