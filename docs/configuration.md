# Connect a recorder

Open **Settings → Devices & services → Add integration → HA Hikvision Bridge**. Add one entry per recorder. Its channels are discovered together.

| Field | What to enter |
| --- | --- |
| Host or IP address | Recorder address reachable from Home Assistant, without a URL path. DNS, IPv4 and IPv6 are supported. |
| Port | The recorder's web port. Common defaults are 443 for HTTPS and 80 for HTTP. RTSP typically uses 554 separately. |
| Username and password | Recorder credentials with the necessary channel permissions. The bridge uses Digest authentication. |
| Use HTTPS | Enabled by default. Match the recorder's network settings. |
| Verify SSL certificate | Enabled by default. Use a trusted certificate that matches the configured host. |

## Check discovery

Open the entry and select a camera device. Under **Developer Tools → States**, inspect the `camera.*` entity. A loaded camera has a `channel` and `entry_id`. Open live view to verify the image. An idle state on a camera nobody is viewing is normal.

If two recorders both have channel 1, copy the relevant `entry_id` into channel-based [actions](services.md) and into the dashboard card to limit discovery. Entity names can change when Home Assistant resolves duplicates. Use the actual entity ID.

## Change credentials or address

Choose **Reconfigure** on the existing entry. The bridge compares the recorder serial with the saved identity. An older entry may need the original serial from the label or installation records if the previous address is unreachable. A serial mismatch blocks setup for that recorder. Add a different recorder separately.

For a camera with `identity_uncertain: true`, check the channel assignment and camera serial reporting. Wait for a successful poll before retrying controls. Check saved Sentinel channels after any replacement because they follow channel numbers.

## Options

The [Channel Zero grid](streaming.md#channel-zero-grid) is opt-in. It exposes the entire recorder mosaic as a separate camera. Check viewing permissions before enabling it.

Open **Diagnostics and trusted runtimes** in the integration options to select debug categories and trusted FFmpeg, video model or individual audio model locations. Leave paths blank for the defaults. Service overrides must match the approved locations. Saving options reloads the integration. Check manually started monitors afterwards.

See [Audio Sentinel](audio-sentinel.md) for the separate recorder-wide model cache and [Optional runtimes](optional-runtimes.md) for additional dependencies.
