# ZHA test build: zigpy/zigpy#1968 for Home Assistant 2026.12.2

This branch holds only a test build. It is Home Assistant 2026.12.2's ZHA integration
(`homeassistant/components/zha` from the 2026.12.2 tag, plus its generated English
translations), unchanged except for `custom_components/zha/manifest.json`:

- `name` says it is a test build, and `version` is `2026.12.2-zigpy1968` (a custom
  integration needs one);
- `requirements` also lists zigpy from zigpy/zigpy#1968 at commit
  0c5624c134662903a429f64a1606f55795765d56, which Home Assistant installs at every start.

It only works with Home Assistant 2026.12.2. Remove it before updating Home Assistant.

## Install

Copy `custom_components/zha` into the `custom_components` folder of your Home Assistant
config folder (the one with `configuration.yaml`), so that the result is
`custom_components/zha/manifest.json`, then restart Home Assistant. Home Assistant needs to
reach GitHub at startup to install the build.

## Remove

Delete `custom_components/zha` and restart. The zigpy test build stays installed until the
next Home Assistant update replaces it with the release.

## How it was made

`git archive` of `homeassistant/components/zha` at the 2026.12.2 tag, the translations
generated with `python -m script.translations develop --integration zha`, and the manifest
edited as above. Load-checked with `homeassistant==2026.12.2`'s own loader and requirements
manager before it was pushed.
