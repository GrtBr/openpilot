# Rolling back to openpilot 0.11.2 (the car's setup on 2026-12-17)

| What | Where on GitHub |
|---|---|
| Code, frozen | `GrtBr/openpilot`, branch `rollback-0.11.2` (do not push to it) |
| Map tiles | release `map-tiles-2026-12-17` in the same repo: `ver4` (new) and `ver3b` (on the car until 2026-12-17) |
| mapd program | in the code: `third_party/mapd/mapd`; source `GrtBr/mapd`, branch `fix/shared-route-straight`, `f389f05` |
| Tile generator | `GrtBr/sunnypilot`, branch `precompute-curvature-and-added-stop-signs`, `300e6f1975` |

System software: 0.11.2 needs AGNOS 18.7. If the device has another version it downloads 18.7 on first start and
**waits for you to confirm on its screen**. Use Wi-Fi and keep it powered.

## 1. Code

**From the screen** (after an uninstall or reset): choose custom software and enter `GrtBr/rollback-0.11.2`.

**Or over ssh**, parked:

    cd /data && git clone --depth 1 -b rollback-0.11.2 https://github.com/GrtBr/openpilot.git openpilot_0112
    mv openpilot openpilot_1.0 && mv openpilot_0112 openpilot && sudo reboot

Delete `/data/openpilot_1.0` once the car drives well. Never run scons on this branch, it is prebuilt.

## 2. Map tiles

Only needed if `/data/media/0/osm/offline` is missing, or to change tile set. On the device, parked, on Wi-Fi:

    curl -fsSLO --output-dir /tmp https://github.com/GrtBr/openpilot/releases/download/map-tiles-2026-12-17/restore_tiles.sh
    bash /tmp/restore_tiles.sh ver4      # or ver3b for the tiles that were on the car
    sudo reboot

It checks every file before swapping and keeps the old tiles beside the new ones.

## 3. Fork settings

Two switches live outside the code, and both were on:

    mkdir -p /data/media/0/grt
    echo 1 > /data/media/0/grt/SmartCruiseControlMap
    echo 1 > /data/media/0/grt/SmartCruiseControlSetSpeed

Set the normal openpilot toggles again on the screen if the device was reset. They are not stored here.

## Using the tiles on a newer openpilot

Stock openpilot does not read these tiles. They need mapd plus this fork's hooks (`openpilot/grt/`, see `GRT_MODS.md`)
ported to the new version. The tile files themselves do not depend on the openpilot version, only on the mapd build.

## Not on GitHub

Drive recordings, `mapd_debug.log`, the logs in `/data/media/0/grt`, and the device's settings and keys.
