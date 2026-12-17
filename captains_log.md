# Captain's Log: `grt-1.0`

Changes to this fork of openpilot 1.x. Newest entry first. Each entry: what changed, why, how it was checked, and whether
it is on the device. This repository is public: no drive data, positions or device details here.

**Base commit:** `dcea7ba334f98dbaf5b7b1cc063010c5b3900a3b` (commaai/openpilot `nightly-dev`, "openpilot v1.0", 2026-12-17).
Needs AGNOS 20.8. Panda firmware is the DEBUG build. Our commits are everything after the base:
`git log dcea7ba334..grt-1.0`.

---

## 2026-12-17: firmware versions for the right-hand-drive Staria, not pushed, not on the device

- **What:** one camera and one radar firmware version added to `HYUNDAI_STARIA_4TH_GEN` in
  `opendbc_repo/opendbc/car/hyundai/fingerprints.py` (commit `8ba4411b2c`), taken unchanged from the 0.11.2 fork.
- **Why:** stock 1.0 only lists the left-hand-drive versions, so it does not recognise this car.
- **Checked on the Pi5:** `match_fw_to_car` with the car's two versions gives no match on stock 1.0 and exactly
  `HYUNDAI_STARIA_4TH_GEN` with the change. `test_fw_fingerprint.py`: 15 passed, 147 skipped.
- **Not checked:** anything on the comma4 or in the car.
