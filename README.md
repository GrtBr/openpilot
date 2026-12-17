# Archive of replaced versions

This branch keeps old versions of this fork in one place. It is **not installable**: do not choose it on a device.
Each version is complete and unchanged, with its full history, as a parent of this branch's commit.

| Old branch | Commit | openpilot | Our changes | Replaced by |
|---|---|---|---|---|
| `pre-reset-2026-07-28` | `808a431b7d` | 0.11.2 (7 Jul 2026) | RHD Staria firmware, driver-distracted lockout 30 min to 30 s, e2e accel filter on relaxed | `nightly-dev` after the reset of 28 Jul 2026 |
| `release-mici-staging` | `31848e7aae` | 0.11.1 (5 Jun 2026) | RHD Staria firmware | `nightly-dev` |
| `master` | `1fd43bae20` | 0.11.1 (10 Apr 2026, development version) | opendbc submodule pointed at our fork | `nightly-dev` |

Get one back:

```bash
git fetch origin archive
git checkout -b <name> <commit>
```

Not in here because they are in use: `nightly-dev` (the 0.11.2 fork) and `rollback-0.11.2` (the way back to it).
