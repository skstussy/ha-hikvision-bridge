# HA Hikvision Bridge 1.2.0b12

Update the bridge in HACS and restart Home Assistant. Then install [Card 1.7.0b15](https://github.com/skstussy/ha-hikvision-bridge-card/releases/tag/1.7.0b15) and hard-refresh the dashboard. Existing YAML, microphone selections and automations work unchanged.

## Audio Sentinel

Sentinel now uses the two most recent evaluations to respond to sudden processing slowdowns. It reduces overlap in the next audio window and restores it gradually as the worker catches up. Each microphone still has one pending window at most.

In a simulated two-microphone slowdown, the same workload went from 12 skipped windows to zero. Completed evaluations increased from 96 to 101. Results on your hardware will vary. Brief sounds near a window boundary can be harder to identify when overlap is reduced.

## What to test

Start Sentinel with two microphones and monitor for several minutes. Compare the skipped and analysed counts, check that both inputs stay current and confirm that Stop turns both off. Check dropped capture chunks separately from skipped analysis windows.

[Audio Sentinel guide](https://github.com/skstussy/ha-hikvision-bridge/blob/1.2.0b12/docs/audio-sentinel.md)
