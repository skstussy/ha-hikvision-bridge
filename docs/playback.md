# Play a recording

Playback uses the same Home Assistant camera entity as live video. Other viewers of that entity can see the source change. Opening the panel alone leaves the recorder untouched.

## Find a clip

1. On the full card select a camera and open **Playback**. When no recording is active the player is blank. This is the idle state.
2. Choose a date and time in your browser's time zone, or use a shortcut to fill the field. Press **Play** or **Go to time**. Editing the field alone does not start a recording.
3. Watch the player status. Searching, seeking, loading and buffering indicate work in progress. Check for moving video once playback starts.
4. Use the jump buttons to move through the recording. A 5-second jump at 2× moves 10 seconds. The multiplier changes the jump distance only. A timeline is available when the recorder supplies valid clip boundaries.
5. **Pause** keeps the decoded picture on screen and saves the position reported by your local player. The card holds the frame in memory while paused. If the player has no decoded picture yet, the card shows a message instead. Resume and jumps use the elapsed media time. If the player has no usable clock yet, the last confirmed start is the fallback. Grid tiles show **Playback** while a camera is playing a recording. Choose **Return to live** to stop playback on the camera and reconnect to live video.

## Check the recording clock

The upper-right badge shows playback status and the recording start time. Compare the timestamp embedded in the footage with the current position above the timeline. Pausing preserves the player's framing, including any margins around the picture.

In integration options, **Recording search and playback clock** controls how the bridge communicates with the recorder. **Automatic** uses local wall time on the DS-7608NXI-K2/8P(D) and UTC on other models. Use **UTC** to override the model default or **Recorder local time** for a recorder that expects local time in its search and playback timestamps. Local mode assumes Home Assistant and the NVR share a time zone.

Keep the device clocks synchronized. The bridge converts search boundaries, recording windows and seek times together. No manual offset is needed on the dashboard.

## Start from an automation

Use a known recording time and replace the entity ID. The card converts a local selection to UTC. For automations, include `Z` or an explicit offset to avoid ambiguity.

```yaml
action: ha_hikvision_bridge.playback_seek
data:
  entity_id: camera.front_yard
  timestamp: "2026-04-01T14:05:00+02:00"
```

```yaml
action: ha_hikvision_bridge.playback_stop
data:
  entity_id: camera.front_yard
```

## Diagnose a blank player

- **Before Play** — an empty player is expected. To see live video, return to live.
- **No recording found** — compare with the recorder's footage for that channel and instant. Check the time zone and try the middle of a longer clip. Very short windows can be skipped at whole-second precision.
- **Playback unavailable** — verify `playback_supported`, the card's `show_playback_panel` setting and storage availability. A successful live stream alone does not establish recording support.
- **Loading indefinitely** — inspect `playback_error`, `playback_active`, `playback_requested_time` and clip timestamps on the camera. An active source confirms the bridge selected a recording. Only the player can confirm decoded video.
