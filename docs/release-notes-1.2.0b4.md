# HA Hikvision Bridge 1.2.0b4

Audio Sentinel can now monitor a saved set of camera channels on each recorder. Existing all-camera sessions continue after the upgrade. A saved list follows the channel numbers, so a replacement camera on a selected channel is included.

1. Update HA Hikvision Bridge in HACS and restart Home Assistant.
2. Update HA Hikvision Bridge Card to 1.7.0b7 and hard-refresh your dashboard.
3. Open **Sentinel → Choose cameras**. Clear the selection, check the channels you want and choose **Apply selection** or **Start monitoring**. Only **All cameras, including new ones** automatically adds future channels.

For a busy recorder, start with two cameras. Compare the analysed and skipped counters one minute apart. The new diagnostics separate model runtime, time waiting for a worker and time waiting for Home Assistant to resume. Recorder-wide Sentinel runs locally with NumPy and requires no TensorFlow installation.

Existing automation calls without `channels` reuse the saved setting. Use `channels: all` to return to automatic coverage, or a list such as `channels: [1, 4]` for a fixed selection. Stopping Sentinel preserves the selection and independently started audio streams.

[Audio Sentinel setup and diagnostics](https://github.com/skstussy/ha-hikvision-bridge/blob/1.2.0b4/docs/audio-sentinel.md)
