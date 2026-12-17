# Roll back / restore openpilot 0.11.2 (the car's setup on 2026-12-17)

Part A is for doing it by hand. Part B is for doing it over ssh, by a person or by Claude.
Tested on the Pi5: the download from GitHub, the restore script, and the Part B commands in a simulated folder.
**A full rollback on the comma4 itself has not been tried yet.**

| What | Where on GitHub |
|---|---|
| Code, frozen | `GrtBr/openpilot`, branch `rollback-0.11.2` (driving code must not change) |
| Map tiles | release `map-tiles-2026-12-17`, same repo: `ver3b` (on the car on 2026-12-17) and `ver4` (fixes false braking on Knysna Street; not driven yet when this was written) |
| mapd program | in the code: `third_party/mapd/mapd`, md5 `5003bea85d60b8666b649bd11abead4b`; source `GrtBr/mapd`, branch `fix/shared-route-straight`, `f389f05` |
| Tile generator | in the code: `tile_generator/` (see its README) |

Not on GitHub: drive recordings, logs, and the device's settings and keys.

**Good to know**
- 0.11.2 needs system software (AGNOS) 18.7. If the device has another version, it downloads 18.7 on the first start and
  **waits for a confirmation on its screen**. Over ssh it looks like a hang.
- **Coming from openpilot 1.0 or newer? Read the next section first.** Its system software is newer than 18.7, and going
  back down has never been tried.
- Car parked, device on Wi-Fi and on steady power until it has restarted.
- Never run scons on this branch. It is prebuilt.

## Risk: going back from openpilot 1.0 (added 2026-12-17)

openpilot 1.0 runs on AGNOS 20.8. Rolling back therefore also means installing the older 18.7. Found by reading the code of
both versions; **nothing here has been tried on a device**.

- **Do not switch to `rollback-0.11.2` with 1.0's own updater** (choosing the branch on the screen). It looks for the list of
  system files in two places, and this branch has it in neither, so the update should fail. Use Part B.
- **0.11.2 may not manage the step down by itself.** It uses its own old installer, which was made for 18.x. A comment in 1.0's
  start script says some older releases cannot change the system software from a newer one. Whether that includes 0.11.2 is
  unknown. If the installer fails, 0.11.2 tries to start anyway, on the wrong system version. Part A depends on this step too.
- **Possibly safer: let 1.0 install 18.7 before the swap.** Do B1, then the download and `CODE OK` check of B2. Then, with 1.0
  still in `/data/openpilot`:

  ```bash
  # block: agnos (untried; only when coming from 1.0 or newer; downloads about 1.1 GB)
  nohup /data/openpilot/openpilot/common/hardware/comma/agnos.py --swap /data/openpilot_0112/openpilot/system/hardware/tici/agnos.json > /data/agnos.log 2>&1 &
  ```

  It is done when the command has ended and `tail /data/agnos.log` shows `Swap successful`. **Do not reboot yet**: with 1.0 still
  in place, the device would go back to 20.8. Do the B2 swap, B3 and B4 first, then reboot. If it does not show
  `Swap successful`, stop: do not swap the folders.
- **Before starting:** the owner is at the device, it has steady power and Wi-Fi, and everything worth keeping is saved. Be ready
  for a full reset of the device if it does not start.
- The 18.7 files come from comma's server. They were still there on 2026-12-17. If comma removes them, this rollback no
  longer works.

## Part A: by hand

1. On the device: uninstall openpilot in the settings. At setup choose custom software and enter `GrtBr/rollback-0.11.2`.
2. Confirm the system software update if the screen asks.
3. Turn on ssh in the settings with GitHub username `GrtBr`. Then do B3 (tiles) and B4 (switches).
4. Set the normal openpilot settings again on the screen.

## Part B: over ssh

Run the blocks on the device. The connection can drop, so the long steps run in the background and write a log.

### B1. Look first

```bash
cat /VERSION; df -h /data | tail -1
cd /data/openpilot && git remote -v && git log -1 --format='%H %ad' && git status --short | head
ls -d /data/openpilot*; ls /data/media/0/osm /data/media/0/grt
```

Needs about 2 GB free on `/data`. If files show as changed in `git status`, work on the car exists that is not on GitHub:
keep the old folder. Ask the owner which tile set they want, and whether to save recordings or logs first.

### B2. Code

Download next to the running version (about 600 MB; it took 6 minutes on the Pi5):

```bash
# block: download
cd /data && rm -rf openpilot_0112
nohup git clone --depth 1 -b rollback-0.11.2 https://github.com/GrtBr/openpilot.git openpilot_0112 > /data/rollback.log 2>&1 &
```

When it has finished, check it. Go on only if this prints `CODE OK`:

```bash
# block: check
cd /data/openpilot_0112 && git fsck --no-progress && [ -z "$(git status --porcelain)" ] && [ -f prebuilt ] \
  && [ "$(git rev-parse HEAD)" = "$(git ls-remote origin refs/heads/rollback-0.11.2 | cut -f1)" ] \
  && echo "5003bea85d60b8666b649bd11abead4b  third_party/mapd/mapd" | md5sum -c --quiet && echo CODE OK
```

Coming from 1.0 or newer: do the `agnos` block from the risk section now, before the swap.

Swap. The old version stays beside it as `openpilot_before_rollback_<date>`:

```bash
# block: swap
cd /data && sync && mv openpilot "openpilot_before_rollback_$(date +%Y%m%d_%H%M%S)" && mv openpilot_0112 openpilot && sync && echo SWAPPED
```

Do B3 and B4 before the reboot if they are needed. Then `sudo reboot`, and confirm on the screen if it asks.

### B3. Map tiles

Only needed if the tiles are missing or another set is wanted. An openpilot upgrade normally leaves them alone; a reset
removes them. Use `ver3b` or `ver4`. It checks every file before swapping and keeps the old tiles.

```bash
curl -fsSLO --output-dir /tmp https://github.com/GrtBr/openpilot/releases/download/map-tiles-2026-12-17/restore_tiles.sh
nohup bash /tmp/restore_tiles.sh ver4 > /data/tiles.log 2>&1 &
```

It can take 10 minutes or more. It is done when `tail -2 /data/tiles.log` starts with `OK: 2049 tiles`. Then reboot.

### B4. Fork switches

Both were on. They live outside the code and are lost in a reset:

```bash
# block: switches
mkdir -p /data/media/0/grt
echo 1 > /data/media/0/grt/SmartCruiseControlMap
echo 1 > /data/media/0/grt/SmartCruiseControlSetSpeed
sync
```

### B5. Check after the reboot

```bash
# block: verify
cat /VERSION    # must be 18.7; if not, do not drive: see the risk section
cd /data/openpilot && git branch --show-current    # must be rollback-0.11.2
export GIT_INDEX_FILE=/tmp/verify_index; git read-tree HEAD && git status --porcelain --untracked-files=no; unset GIT_INDEX_FILE    # reads every file again: must print nothing
cat /data/media/0/grt/SmartCruiseControl*    # 1 and 1
find /data/media/0/osm/offline -type f | wc -l    # 2049
```

```bash
ps -eo args | grep -E '[m]apd|[m]odeld|[p]lannerd|[c]ontrolsd|[c]ard|[s]elfdrived' | cut -c1-100
grep -cE 'Traceback|CRITICAL' "$(ls -t /data/log/swaglog.* | head -1)"
curl -fsSL https://github.com/GrtBr/openpilot/releases/download/map-tiles-2026-12-17/tiles_ver4.sha256 | (cd /data/media/0/osm && sha256sum --quiet -c - && echo TILES OK)
```

mapd and the manager run when parked; some of the others only start with the ignition on. On the first drive, be ready to
take over. When the car drives well, delete `/data/openpilot_before_rollback_*` and `/data/media/0/osm/offline_before_*`.

### Undo

```bash
cd /data && mv openpilot openpilot_0112 && mv openpilot_before_rollback_<date> openpilot && sync && sudo reboot
```

If the old version is 1.0 or newer, it installs its own system software again on the first start and may wait for a
confirmation on the screen.

## Using the tiles on a newer openpilot

Stock openpilot does not read these tiles. They need mapd plus this fork's hooks (`openpilot/grt/`, see `GRT_MODS.md`)
moved to the new version. The tile files do not depend on the openpilot version, only on the mapd build.
