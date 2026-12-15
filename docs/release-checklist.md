# Release checklist

Use this checklist for **Bridge 1.2.0** and **Card 1.7.0**. Record results against the final commits. A local test run cannot verify recorder firmware, stream delivery or HACS upgrades.

## Before tagging

- [ ] Compare the candidate commits with `1.2.0b13` and `1.7.0b16`. Update both release drafts for any changes and remove draft wording at publication.
- [ ] Set the bridge manifest and card frontend version for the intended release. Verify HACS metadata, JavaScript filename and both release targets.
- [ ] Review the bridge and card workflows. The previous prerelease jobs are tied to specific historical pushes. Check release permissions, tags and assets separately.
- [ ] Run backend CI on Python 3.13 and 3.14, including the regression scripts, lint and compilation. Run Node.js 24 syntax and card tests and the optional browser continuity check.
- [ ] Build the documentation with MkDocs Material and `mkdocs build --strict`. Verify action examples against the registered schemas and open the links from both repositories.

## Acceptance on Home Assistant

Record versions, install method, device models, firmware, browser, enabled channel count and outcomes. Use a backup before testing upgrades.

- [ ] Test a clean installation and an upgrade with existing dashboard YAML. Check all expected cameras after restart, including an idle channel and a live channel. Verify identities on installations with overlapping channel numbers.
- [ ] Switch profiles, open and close the grid, scroll below a running player and confirm routine updates preserve playback and scroll. Check mini camera selectors at phone width and both PTZ visibility modes.
- [ ] On a compatible camera, verify timed controls and the in-video pad. Confirm additional controls remain below the full player.
- [ ] Open Playback while idle, play a known clip, pause, seek, try an empty interval and return to live. Verify the camera and time zone.
- [ ] Compare alarm connection counters and known reports with the recorder. Confirm missing reports stay unknown. Compare storage with recorder measurements.
- [ ] Check Sentinel starts disabled on a fresh install. Select two microphones, confirm new analysis and compare processing counters a minute apart. Check a benign sound event, matching caption and blueprint notification. Verify selection after restart, then stop and check independent streams.
- [ ] Record which optional model runtimes were actually tested. Check behavior with optional packages absent. Leave untested combinations explicitly unverified.
- [ ] Verify rollback to the saved versions and configuration on the test installation.

## Publication

- [ ] Publish the tested integration commit first. Verify its archive contains `custom_components/ha_hikvision_bridge/manifest.json` at the correct path.
- [ ] Publish the tested card commit with `ha-hikvision-bridge-card.js` as the release asset. Verify version strings, GitHub notes and links.
- [ ] Download both through HACS on the validation installation. Restart Home Assistant, reload the dashboard and check the installed versions and a live feed.
