# ZHA test build for zigpy/zigpy#2075

The ZHA integration of Home Assistant Core **2026.12.3** as a custom integration, unchanged except for its `manifest.json`: it also installs zigpy from https://github.com/zigpy/zigpy/pull/2075 at commit 181ed89792fac436aac8e0ac824dad689042fdac. It only works with Home Assistant 2026.12.3.

## Install

1. Copy `custom_components/zha` from this branch into `custom_components` in your Home Assistant config folder, so that `custom_components/zha/manifest.json` exists. Remove any other copy of the `zha` integration from `custom_components` first.
2. Restart Home Assistant. It installs the test build on every start, so it needs to reach GitHub.

## Remove

Delete `custom_components/zha` and restart Home Assistant. The zigpy test build stays installed until the next Home Assistant update, which replaces it with the release. Remove the test build before updating Home Assistant.

## How it was made

`homeassistant/components/zha` from the `2026.12.3` tag of home-assistant/core, plus the generated English translations. In `manifest.json`, `version` and the zigpy requirement were added and `name` was changed.
