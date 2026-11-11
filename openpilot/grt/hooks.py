"""Thin shims called from upstream files. Keep the upstream side to ONE line per hook.

Injection design for THIS openpilot version
-------------------------------------------
`longitudinal_planner.update()` no longer feeds a speed target to the MPC (`long_mpc.update()`
lost its `v_cruise` parameter). Instead it builds a list of acceleration candidates and takes
the `min()`:

    candidates = [(a_mpc, mpc, ...), (a_cruise, cruise, ...)]  (+ e2e in experimental mode)
    output_a_target, source, _ = min(candidates, key=lambda c: c[0])

where `a_cruise = clip(v_cruise - v_ego, A_CRUISE_MIN, max_accel)` and `A_CRUISE_MIN = -1.2`.

That `min()` is the whole injection surface. Hooks 1 and 2 were the first two points found;
hooks 5-10 were added later and are listed further down.

  hook 1  `limit_v_cruise()`          — lower the v_cruise ceiling before `get_cruise_accel`.
                                        A lower ceiling makes `a_cruise` negative and the
                                        `min()` selects it. This delivers curve, speed-limit
                                        and hazard *targets*.
  hook 2  `extra_accel_candidates()`  — append one more accel candidate before the `min()`.

IMPORTANT — how hook 2 differs from sunnypilot: sunnypilot threads `a_min_override` into the
MPC to *loosen its slack floor* (permissive: the MPC may brake harder). Here we append a
candidate (imperative: this accel competes in the `min()`). The net effect is equivalent in
the direction that matters, because `a_cruise` saturates at A_CRUISE_MIN = -1.2 while the
adaptive hazard decel ranges over [-1.5, -0.3]: the candidate therefore only *binds* when it
is harder than -1.2, i.e. it grants decel authority beyond the cruise floor, which is exactly
what loosening the slack floor achieved. When it is softer than -1.2 the `min()` ignores it,
so hook 2 can never make braking weaker than stock. The final value is still clipped to
ACCEL_MIN downstream.

Hook 2 is gated behind its own param (`SmartCruiseControlMapHazardAccel`, default off) so it
can be enabled separately during on-car testing, per the phased rollout.

  hook 3  `track_set_speed()`          — a DIFFERENT process (card, 100 Hz) and a different
                                        variable: it moves the driver-facing set speed
                                        (`VCruiseHelper.v_cruise_kph`) to follow the posted
                                        limit. See grt/set_speed.py. Hooks 1/2 shape how the
                                        car drives; hook 3 changes what the driver reads.

THE LONGITUDINAL-COMFORT HOOKS (5-10)
-------------------------------------
Hooks 1/2/3 are about WHERE the car should slow down. Hooks 5-10 are about HOW the commanded
acceleration is delivered, and they came out of on-road reports rather than map data.

  hook 5  `soften_cruise_decel()`      — after `get_cruise_accel`. Raises the cruise branch's
                                        braking floor to `-COAST_DECEL` (0.5) for PLAIN
                                        overspeed, so coasting back to the set speed does not
                                        brake at the full A_CRUISE_MIN = -1.2. Skipped when
                                        hook 1 lowered v_cruise this frame, and when v_cruise
                                        is ~0 (forceDecel). KNOWN DEFECT: that skip-guard is
                                        `target < v_cruise`, which reads False once hook 3 has
                                        moved the set speed itself down to the posted limit --
                                        so a mapd-driven approach IS softened when the
                                        docstring promises it is not.

  hook 6  `floor_e2e_accel()`          — grt/e2e_floor.py. Offers back headroom the model
                                        leaves unused below the set speed. AGGRESSIVE ONLY.
                                        **The only hook in this fork that can make the car
                                        less cautious** -- it raises a candidate, and raising
                                        a candidate is how it stops winning the `min()`.

  hook 8  `HoldSpeed`                  — grt/hold_speed.py, invoked from inside the same shim
                                        as hook 6 and combined with `max()`. A disturbance-
                                        rejection servo: makes the car actually DELIVER what
                                        the model asked, correcting the droop on grades and
                                        into headwinds. AGGRESSIVE ONLY.

  hook 9  `AggressiveCandidateRamp`    — grt/accel_ramp.py, applied at the END of the same
                                        shim. Rising-edge jerk cap on the combined candidate,
                                        BEFORE the `min()`. Can only LOWER the candidate, so
                                        the planner can only become more conservative.
                                        AGGRESSIVE ONLY.

  hook 7  `ramp_relaxed_accel()`       — grt/accel_ramp.py. Rising-edge jerk cap on the FINAL
                                        command, AFTER the `min()`, so it shapes delivery of
                                        whichever candidate won rather than biasing the
                                        choice. RELAXED ONLY. Note hook 7 and hook 9 share a
                                        module and a shape but never both apply.

  hook 10 `deadband_cruise_accel()`    — grt/throttle_hold.py, layer B. On the CRUISE
                                        candidate, after hook 5, before the `min()`. At or
                                        below the set speed the cruise branch stands down
                                        (returns ACCEL_MAX) so it cannot veto a raised e2e
                                        candidate. ALL PERSONALITIES.
       `hold_throttle()`                — same file, layers A + C. On the FINAL command, after
                                        the `min()` and after hook 7. A is a SIGN DEBOUNCE
                                        that holds the pre-glitch command through a dip
                                        shorter than 0.30 s; C refuses a mild coast while
                                        >= 5 km/h of set-speed headroom is unused. ALL
                                        PERSONALITIES -- the SCC deadband chatter it fixes
                                        was measured in relaxed too.

WHY HOOK 10 EXISTS: on this car `aReq ~ 0` is the SCC throttle DEADBAND, so a command that
crosses zero is throttle OFF then ON. That is a SIGN CHANGE, not a sharp step -- the worst
single-frame step on 2026-08-22 was 0.058 m/s^2 and CAN already clips jerk at 5 m/s^3, so
smoothing the slope cannot help and was measured not to. Separately, at the set speed
`a_cruise = 0`, so `min(raised_e2e, 0) = 0` and hooks 6 and 8 were STRUCTURALLY VETOED --
at 17:34-17:40 cruise won 77% of frames while the hooks reached the wheels on 7%.

PERSONALITY IS THE SWITCH for 6/8/9 -- operator's explicit decision (2026-08-14): no feature
param, because selecting a different personality is a control the driver already has on the
wheel and can use mid-drive. Do not add a param gate without asking. Hook 10 is deliberately
NOT personality-gated; its layers are bounded so they are safe in every personality.

TWO SEAM CHANGES ON 2026-08-25, recorded here because they alter documented contracts:
  * hook 8's zero-cap moved from `a_e2e < 0.0` to `a_e2e < -0.20`. The old threshold made the
    servo a no-op on grades, where the model sits at -0.02..+0.02 and the car bleeds speed.
    A request at or beyond -0.20 still folds the cap.
  * hook 8's handoff no longer fires at 1 km/h of headroom ("cruise owns the set speed") but
    only when the car is actually OVER the set speed. Cruise cannot hold a speed on a hill;
    the 1 km/h handoff was what produced the ~5 s pump.

WHY 6/8/9 EXIST AT ALL: `modeld` never receives the set speed (its inputs are `desire_pulse`,
`traffic_convention`, `action_t` and frames), so the model CANNOT hold a speed -- it emits a
comfortable acceleration for the scene. The planner's only speed controller is the cruise
candidate, which `min()` discards whenever the model is more conservative. The component that
knows the target cannot win; the component that wins does not know the target.

  hook 11 `far_lead_candidates()`     — grt/far_lead.py. PAUSED 2026-11-11 (shadow only, see
                                        _HOOK11_PAUSED). One more `min()` candidate, same
                                        family as hook 2. RELAXED ONLY. Fills a hole measured
                                        2026-08-25 10:49: on this vision-only car,
                                        `radarState.leadOne.vRel` averaged -1.56 m/s while the
                                        true (position-derived) closing rate averaged
                                        -8.16 m/s over the same 8 s, so the MPC/e2e candidates
                                        stayed near 0 until dRel had already collapsed under
                                        65 m. Arms on a filter over `leadOne.dRel` (position),
                                        NOT on `leadOne.vRel` -- an early cut that gated arming
                                        on `vRel` false-armed on a single noisy sample and on
                                        an unrelated noisy blip elsewhere in the same log. Once
                                        armed, clamped to [-1.2, -0.40] (the floor is -0.40, not
                                        softer, because hook 10 layer C's ABANDON=-0.20 would
                                        eat anything weaker). See far_lead.py for the full
                                        design, including why its call needs a `stock_min`
                                        argument the other hooks do not take.
  hook 12 `danger_candidates()`       — grt/danger_hook.py. One more `min()` candidate, RELAXED
                                        ONLY, independent of hook 11. Triggers on the driving
                                        model's brake prediction (p at 6 s) + speed + a lead
                                        published beyond 100 m, brakes at -A1 at once, decides
                                        after 2 s whether the lead is stopped (escalate, up to
                                        -2.5) or moving (release). Returns [] when inert, so it
                                        can never make braking weaker. Logs every trigger,
                                        verdict and release to danger_hook.log. Hand-off:
                                        DANGER_HOOK_HANDOFF.md. Also here: hook 11's driver-pedal
                                        outcome records (D4/D5) around its fl.step() call.
"""
import json
import os
import time

from openpilot.selfdrive.car.cruise import V_CRUISE_UNSET
from openpilot.grt.registry import GRT_CONFIG_DIR

_scc = None
_scc_broken = False          # set if the controller cannot even be constructed
_hazard_accel_enabled: bool | None = None

_set_speed = None
_set_speed_broken = False

# Set by limit_v_cruise() each frame: True when the mapd controller actually LOWERED v_cruise
# (curve / speed limit / hazard). soften_cruise_decel() must not soften in that case — the
# approach profile relies on being able to escalate to full braking authority if a hazard shows
# up late.
_v_cruise_lowered = False

# Per-hook exception counters. A bug that throws every frame must not also flood swaglog: the
# `lead.status` incident logged 38,300 exceptions in one drive from a 20 Hz loop, and hook 3
# runs at 100 Hz in the process that has to hold the CAN deadline. Log the first, then rarely,
# carrying the running count so nothing is hidden.
_exc_counts: dict[str, int] = {}
_EXC_LOG_EVERY = 2000        # 20 s at 100 Hz, 100 s at 20 Hz


def _log_exception(tag: str) -> None:
  n = _exc_counts.get(tag, 0) + 1
  _exc_counts[tag] = n
  if n != 1 and n % _EXC_LOG_EVERY != 0:
    return
  try:
    from openpilot.common.swaglog import cloudlog
    cloudlog.exception(f"grt: {tag} failed (occurrence {n})")
  except Exception:
    pass


def _scc_singleton():
  """Return the controller, or None if it cannot be built.

  Construction is allowed to fail (e.g. Params raises UnknownKeyName when grt_params_keys.inc
  has not been compiled in yet). We latch that so we do not retry — and every hook then
  degrades to a no-op rather than taking plannerd down with it.
  """
  global _scc, _scc_broken
  if _scc_broken:
    return None
  if _scc is None:
    try:
      from openpilot.grt.scc_map import SmartCruiseControlMap
      _scc = SmartCruiseControlMap()
    except Exception:
      _scc_broken = True
      try:
        from openpilot.common.swaglog import cloudlog
        cloudlog.exception("grt: scc_map unavailable; mapd control disabled")
      except Exception:
        pass
      return None
  return _scc


def limit_v_cruise(sm, v_cruise: float, v_ego: float, long_enabled: bool,
                   long_override: bool, a_ego: float) -> float:
  """Hook 1. Runs the controller for this frame and returns a possibly-lowered v_cruise.

  This is the ONLY place the controller is updated per frame; hook 2 reuses the result, so
  hook 1 must be called first (it is — it sits earlier in `update()`).

  Never raises v_cruise: a `forceDecel` v_cruise of 0.0 still wins.
  """
  scc = _scc_singleton()
  if scc is None:
    return v_cruise
  try:
    scc.update(sm, long_enabled, long_override, v_ego, a_ego, v_cruise)
  except Exception:
    # Never let the fork's controller take down plannerd.
    _log_exception("scc_map update")
    return v_cruise

  global _v_cruise_lowered
  _v_cruise_lowered = False
  target = scc.output_v_target
  if 0 < target < V_CRUISE_UNSET:
    _v_cruise_lowered = target < v_cruise
    return min(v_cruise, target)
  return v_cruise


def extra_accel_candidates(v_ego: float) -> list:
  """Hook 2. Extra acceleration candidates to fold into the planner's min().

  Returns [] unless the hazard branch is actively in charge and the feature param is on.
  """
  global _hazard_accel_enabled
  scc = _scc_singleton()
  if scc is None:
    return []

  if _hazard_accel_enabled is None or scc.frame % 60 == 0:
    from openpilot.grt.scc_map import get_bool_safe
    _hazard_accel_enabled = get_bool_safe(scc.params, "SmartCruiseControlMapHazardAccel")
  if not _hazard_accel_enabled:
    return []

  a = scc.output_hazard_accel
  if a is None:
    return []

  from openpilot.selfdrive.controls.lib.longitudinal_mpc_lib.long_mpc import LongitudinalPlanSource
  from openpilot.selfdrive.controls.lib.drive_helpers import should_stop
  return [(float(a), LongitudinalPlanSource.cruise, should_stop(v_ego, float(a)))]


def _set_speed_singleton():
  """Return the set-speed tracker, or None if it cannot be built (latched, as above)."""
  global _set_speed, _set_speed_broken
  if _set_speed_broken:
    return None
  if _set_speed is None:
    try:
      from openpilot.grt.set_speed import SetSpeedLimitTracker
      _set_speed = SetSpeedLimitTracker()
    except Exception:
      _set_speed_broken = True
      _log_exception("set_speed construction; set-speed tracking disabled")
      return None
  return _set_speed


# Deceleration floor when the car is simply ABOVE its set speed and coasting back down to it.
# Stock openpilot clips a_cruise at A_CRUISE_MIN = -1.2 m/s^2, so letting off the throttle at
# 110 with cruise set to 100 brakes at the full -1.2 — the operator asked for the same gentle
# rate the map approach profile uses. Set this to 1.2 to restore stock behaviour exactly.
COAST_DECEL = 0.5          # m/s^2, magnitude

# Below this v_cruise we never soften: forceDecel sets v_cruise = 0.0 to demand a stop, and that
# must keep full braking authority.
_COAST_MIN_V_CRUISE = 1.0  # m/s


def soften_cruise_decel(a_cruise: float, v_cruise: float, v_ego: float) -> float:
  """Hook 5. Limit how hard the CRUISE branch brakes when merely returning to the set speed.

  Safety argument, and why this cannot make the car less able to stop:
    * it only ever RAISES a_cruise (softer), and a_cruise is one candidate in the planner's
      `min()`. With a lead the MPC candidate is harder and wins; with a hazard, hook 2's
      candidate wins. So this can only bind when the cruise branch is already the sole reason
      for braking — i.e. plain overspeed on a clear road.
    * it is skipped entirely when the mapd controller lowered v_cruise this frame, so the
      approach profile keeps full authority and its late-hazard self-escalation still works.
    * it is skipped when v_cruise is ~0, which is how `forceDecel` demands a stop.
  """
  # The TEMPORARY cruise recorder that lived here from 2026-08-19 was REMOVED on 2026-08-25.
  # It did its job -- the 08-20 set-speed stepping and the hook 3 / hook 5 guard defect are
  # only visible in the internal v_cruise, which reaches no logged message -- but it filled
  # its 50 MB cap and latched off mid-drive on 08-22, silently freezing at
  # `v_cruise 110.0 / a_cruise +0.593`. That stale data made a replay claim a 110 set speed on
  # a road where the car was on 60. If the internal value is ever needed again, prefer
  # publishing it on `longitudinalPlan` over a CSV that goes stale without saying so.
  try:
    if a_cruise >= -COAST_DECEL:
      return a_cruise                     # already gentler than the floor
    if _v_cruise_lowered:
      return a_cruise                     # map/curve/hazard is shaping this — do not touch
    if v_cruise < _COAST_MIN_V_CRUISE:
      return a_cruise                     # forceDecel / stop request
    return -COAST_DECEL
  except Exception:
    _log_exception("soften_cruise_decel")
    return a_cruise


def set_speed_state_msg(v_cruise_helper):
  """Build the fork's card -> selfdrived status message, or None if there is nothing to say.

  Published from card because that is where the set speed and the pending state live; consumed
  by selfdrived because that is the only process that can raise a driver-facing alert.
  """
  try:
    if v_cruise_helper.CP.pcmCruise:   # symmetric with track_set_speed: nothing to report
      return None
  except Exception:
    return None

  tracker = _set_speed_singleton()
  if tracker is None:
    return None
  try:
    import openpilot.cereal.messaging as messaging
    msg = messaging.new_message('grtSetSpeedState')
    msg.valid = True
    s = msg.grtSetSpeedState
    s.pending = tracker.pending_limit_kph is not None
    s.pendingLimit = float(tracker.pending_limit_kph or 0.0)
    s.secondsLeft = float(tracker.pending_seconds_left)
    s.setSpeed = float(v_cruise_helper.v_cruise_kph)
    s.tracking = bool(tracker.tracking)
    s.authorisedLimit = tracker.authorised_limit_kph
    s.active = bool(tracker.enabled)
    s.pendingIsIncrease = bool(tracker._pending_is_increase)
    s.authorisedNextLimit = tracker.authorised_next_limit_kph
    return msg
  except Exception:
    _log_exception("set_speed state publish")
    return None


def set_speed_alerts(sm, is_metric: bool) -> list:
  """Hook 4. Alerts to fold into selfdrived's AlertManager. Returns [] unless a limit change is
  awaiting confirmation.

  Deliberately builds a plain `Alert` with a fork-owned `alert_type` string rather than adding
  an `EventName` enumerant: `AlertManager.add_many` keys on `alert.alert_type`, and
  `selfdriveState.alertText1` is free-form Text with `alertSound` reusing the existing
  `AudibleAlert` enum. So the driver gets text and a chime with NO schema addition — which
  matters on a prebuilt branch where nothing can be recompiled.

  `ET.WARNING` is correct here: `update_alerts` only clears WARNING when the state machine is
  not in a warning-capable state, i.e. when not engaged, and this feature only runs engaged.
  """
  try:
    if not sm.alive.get('grtSetSpeedState', False):
      return []
    s = sm['grtSetSpeedState']
    if not s.pending:
      return []

    from openpilot.selfdrive.selfdrived.events import Alert, AlertStatus, AlertSize, Priority
    from openpilot.selfdrive.selfdrived.events import AudibleAlert, VisualAlert
    from openpilot.common.constants import CV

    limit = s.pendingLimit if is_metric else s.pendingLimit * CV.KPH_TO_MPH
    unit = "km/h" if is_metric else "mph"
    # Direction-matched: push the switch the way the speed is going. The direction comes from the
    # message, not from comparing against the live set speed, so the instruction cannot flip
    # mid-prompt if the driver nudges their own speed.
    btn = "RES/+" if s.pendingIsIncrease else "SET/-"
    alert = Alert(
      f"Speed limit {round(limit)} {unit}",
      f"Press {btn} to accept",
      AlertStatus.normal, AlertSize.mid, Priority.LOW,
      VisualAlert.none, AudibleAlert.prompt, 1.0,
    )
    alert.alert_type = "grtSetSpeedPending"
    alert.event_type = "warning"
    return [alert]
  except Exception:
    _log_exception("set_speed alert")
    return []


def track_set_speed(sm, CS, v_cruise_helper, enabled: bool, engage_edge: bool = False) -> None:
  """Hook 3. Runs in `card`, after `update_v_cruise`/`initialize_v_cruise` and before the
  `CS.vCruise` assignment, so an adopted limit is what gets published for this frame.

  Writes BOTH `v_cruise_kph` and `v_cruise_cluster_kph`: upstream keeps them equal in the
  non-pcm path (cruise.py sets cluster = kph inside `update_v_cruise`), and we run after that,
  so setting only one would make the cluster and the planner disagree.

  No-op on any failure — this must never be able to break the car daemon. `card` publishes
  carState; if it dies, everything downstream dies with it.
  """
  try:
    # PCM cars read the set speed off CAN every frame, so an adopted value would be overwritten
    # immediately and flap. The Staria is pcmCruise=False (verified), but card.py is shared by
    # every car and this hook has to survive a rebase.
    if v_cruise_helper.CP.pcmCruise:
      return
  except Exception:
    return

  tracker = _set_speed_singleton()
  if tracker is None:
    return
  try:
    v_cruise = float(v_cruise_helper.v_cruise_kph)
    new_v_cruise = tracker.update(sm, CS, v_cruise, enabled, engage_edge)
    if new_v_cruise != v_cruise:
      v_cruise_helper.v_cruise_kph = new_v_cruise
      v_cruise_helper.v_cruise_cluster_kph = new_v_cruise
  except Exception:
    _log_exception("set_speed update")


# ----------------------------------------------------------------------------------------
# Hook 6 — temporary acceleration FLOOR on the e2e candidate (default OFF).
# ----------------------------------------------------------------------------------------
_e2e_floor = None
_e2e_floor_broken = False


def _e2e_floor_singleton():
  """Return the e2e floor state machine, or None if it cannot be built (latched)."""
  global _e2e_floor, _e2e_floor_broken
  if _e2e_floor_broken:
    return None
  if _e2e_floor is None:
    try:
      from openpilot.grt.e2e_floor import E2EAccelFloor
      _e2e_floor = E2EAccelFloor()
    except Exception:
      _e2e_floor_broken = True
      _log_exception("e2e_floor construction; e2e floor disabled")
      return None
  return _e2e_floor


def floor_e2e_accel(a_e2e: float, sm, v_ego: float, v_cruise: float) -> float:
  """Hook 6. Offer back the headroom the model leaves unused below the set speed.

  READ openpilot/grt/e2e_floor.py BEFORE CHANGING ANYTHING HERE. Unlike hooks 1/2/5 this
  hook CANNOT claim "it can never make braking weaker" — raising the e2e candidate is
  exactly how it stops winning the planner's min(), and in experimental mode the e2e
  candidate is the only vision-based caution in the chain. That trade is deliberate and
  the safety argument rests entirely on the arm condition (the model must have just
  accelerated for real and tapered off) plus instant, latched release.

  ALWAYS ON — no feature param, unlike hook 2. This is the operator's explicit decision
  (2026-08-14): the AGGRESSIVE PERSONALITY IS THE SWITCH. Selecting any other personality
  disables this hook completely, which is a control the driver already has on the wheel and
  can use mid-drive without stopping. Do not reintroduce a param gate without asking —
  a second switch was considered and deliberately rejected.

  Called with v_cruise AFTER hook 1 has run, so a mapped curve / speed limit / hazard that
  lowered v_cruise also shrinks the headroom this hook sees and stops it arming. That
  ordering is load-bearing — keep this call after limit_v_cruise().

  Never raises: any failure returns the model's own value unchanged.
  """
  try:
    if not sm['selfdriveState'].experimentalMode:
      return a_e2e            # the e2e candidate is not even in the min() in this mode

    fl = _e2e_floor_singleton()
    if fl is None:
      return a_e2e

    cs = sm['carState']
    model = sm['modelV2']
    probs = model.meta.disengagePredictions.gasPressProbs
    aggressive = _enum_is_aggressive(sm['selfdriveState'].personality)
    long_pid = str(sm['controlsState'].longControlState) == 'pid'
    driver_input = bool(cs.gasPressed or cs.brakePressed or cs.standstill)

    # HOOK 8 -- hold-speed servo. Runs alongside hook 6 and the two are combined with max()
    # below. PRECEDENCE, stated once here rather than left implicit: both raise the same e2e
    # candidate, both are positive-only, and neither may lower it, so the larger simply wins.
    # They can legitimately be active at the same instant -- hook 6's taper settles into
    # `quiet`, which overlaps hook 8's band -- and that is fine: hook 6 is taking unused
    # headroom, hook 8 is holding a speed, and whichever asks for more is the binding one.
    hs = _hold_speed_singleton()
    a_hold = a_e2e
    if hs is not None:
      # The lag reference is the ACTUAL commanded accel, not a_e2e: aEgo responds to whatever
      # won the planner's min() last cycle, so measuring against the e2e candidate would read
      # a lead branch's braking as a huge "under-delivery". See hold_speed.py.
      a_hold = hs.update(a_e2e=float(a_e2e),
                         a_commanded=float(sm['carControl'].actuators.accel),
                         a_ego=float(cs.aEgo),
                         v_ego=float(v_ego), v_cruise=float(v_cruise),
                         aggressive=aggressive, long_pid=long_pid,
                         driver_input=driver_input, experimental=True)

    a_floor = fl.update(
      a_e2e=float(a_e2e),
      v_ego=float(v_ego),
      v_cruise=float(v_cruise),
      lead=bool(sm['radarState'].leadOne.present),
      throttle_prob=float(probs[1]) if len(probs) > 1 else 1.0,
      curvature=float(model.action.desiredCurvature),
      aggressive=aggressive,
      long_pid=long_pid,
      driver_input=driver_input,
      experimental=True,
    )
    out = max(a_floor, a_hold)

    # HOOK 9 -- rising-edge jerk cap on the combined candidate, aggressive only. Sits here
    # rather than at the planner call site so it shapes the candidate AFTER hooks 6 and 8 have
    # raised it but BEFORE min() sees it. It can only lower `out`, so the planner can only
    # become more conservative. See AggressiveCandidateRamp for the sizing measurement.
    rp = _aggr_ramp_singleton()
    if rp is not None:
      out = rp.update(out, aggressive and long_pid and not driver_input)
    return out
  except Exception:
    _log_exception("floor_e2e_accel")
    return a_e2e


def _enum_is_aggressive(personality) -> bool:
  try:
    return str(personality) == 'aggressive'
  except Exception:
    return False


# ----------------------------------------------------------------------------------------
# Hook 7 — rising-edge jerk cap on the final accel command, RELAXED personality only.
# ----------------------------------------------------------------------------------------
_hold_speed = None
_hold_speed_broken = False

_accel_ramp = None
_accel_ramp_broken = False

_throttle_hold = None
_throttle_hold_broken = False


def _throttle_hold_singleton():
  """Return hook 10's state, or None if it cannot be built (latched, as above)."""
  global _throttle_hold, _throttle_hold_broken
  if _throttle_hold_broken:
    return None
  if _throttle_hold is None:
    try:
      from openpilot.grt.throttle_hold import ThrottleHold
      _throttle_hold = ThrottleHold()
    except Exception:
      _throttle_hold_broken = True
      _log_exception("throttle_hold construction; hook 10 disabled")
      return None
  return _throttle_hold


def deadband_cruise_accel(a_cruise: float, v_ego: float, v_cruise: float) -> float:
  """Hook 10 layer B. Runs on the CRUISE candidate, after hook 5, before the `min()`.

  At or below the set speed the cruise branch stands down, so a positive e2e candidate raised
  by hooks 6/8 is no longer vetoed by `min(raised_e2e, 0) = 0`. Above the set speed nothing
  changes. See openpilot/grt/throttle_hold.py -- including the UNTESTED DIRECTION note, since
  this removes the cruise approach taper.

  Never raises: any failure returns the cruise candidate unchanged.
  """
  try:
    th = _throttle_hold_singleton()
    if th is None:
      return a_cruise
    return th.deadband_cruise_accel(float(a_cruise), float(v_ego), float(v_cruise))
  except Exception:
    _log_exception("deadband_cruise_accel")
    return a_cruise


def hold_throttle(a_target: float, sm, v_ego: float, v_cruise: float,
                  long_active: bool) -> float:
  """Hook 10 layers A + C. Runs on the FINAL command, after the `min()` and after hook 7.

  All personalities -- unlike hooks 6/8/9 this is not gated on aggressive, because the SCC
  deadband chatter it fixes was measured in relaxed too (15:28 on 2026-08-22).

  `sm` is accepted for symmetry with the other shims and for future gating; the layers need
  only the command, the speeds and `long_active`.

  Never raises: any failure returns the planner's own command unchanged.
  """
  try:
    th = _throttle_hold_singleton()
    if th is None:
      return a_target
    return th.update(float(a_target), float(v_ego), float(v_cruise), bool(long_active))
  except Exception:
    _log_exception("hold_throttle")
    return a_target


_aggr_ramp = None
_aggr_ramp_broken = False


def _aggr_ramp_singleton():
  """Return hook 9's candidate ramp, or None if it cannot be built (latched, as above)."""
  global _aggr_ramp, _aggr_ramp_broken
  if _aggr_ramp_broken:
    return None
  if _aggr_ramp is None:
    try:
      from openpilot.grt.accel_ramp import AggressiveCandidateRamp
      _aggr_ramp = AggressiveCandidateRamp()
    except Exception:
      _aggr_ramp_broken = True
      _log_exception("aggr_ramp construction; aggressive candidate ramp disabled")
      return None
  return _aggr_ramp


def _hold_speed_singleton():
  """Return the hold-speed servo, or None if it cannot be built (latched, as above)."""
  global _hold_speed, _hold_speed_broken
  if _hold_speed_broken:
    return None
  if _hold_speed is None:
    try:
      from openpilot.grt.hold_speed import HoldSpeed
      _hold_speed = HoldSpeed()
    except Exception:
      _hold_speed_broken = True
      _log_exception("hold_speed construction; hold-speed servo disabled")
      return None
  return _hold_speed


def _accel_ramp_singleton():
  """Return the ramp, or None if it cannot be built (latched, as above)."""
  global _accel_ramp, _accel_ramp_broken
  if _accel_ramp_broken:
    return None
  if _accel_ramp is None:
    try:
      from openpilot.grt.accel_ramp import RelaxedAccelRamp
      _accel_ramp = RelaxedAccelRamp()
    except Exception:
      _accel_ramp_broken = True
      _log_exception("accel_ramp construction; relaxed ramp disabled")
      return None
  return _accel_ramp


_far_lead = None
_far_lead_broken = False

# PAUSED 2026-11-11, operator's request. The state machine and its recorders (11b/11c/11d, D4/D5)
# still run every frame so lead_filter.log keeps measuring what hook 11 WOULD have done, but its
# candidate never reaches the planner's min(): far_lead_candidates() returns []. Its arm/fr/driver
# records are therefore VIRTUAL from this date -- each process run writes one {"ev": "paused"} record
# first so an analysis can tell. Set False (and reboot) to resume.
_HOOK11_PAUSED = True
_hook11_paused_logged = False


def _far_lead_singleton():
  """Return hook 11's state, or None if it cannot be built (latched, as above)."""
  global _far_lead, _far_lead_broken
  if _far_lead_broken:
    return None
  if _far_lead is None:
    try:
      from openpilot.grt.far_lead import FarLeadPreBrake
      _far_lead = FarLeadPreBrake()
    except Exception:
      _far_lead_broken = True
      _log_exception("far_lead construction; hook 11 disabled")
      return None
  return _far_lead


def far_lead_candidates(sm, v_ego: float, stock_min: float) -> list:
  """Hook 11. Far-lead pre-brake, RELAXED personality only. See openpilot/grt/far_lead.py.

  Fills the 115 m -> ~75 m hole measured 2026-08-25 10:49: on this vision-only car the
  planner's own candidates trust `leadOne.vRel`, which is unreliable at range and high closing
  speed. This appends one more `min()` candidate built from a filter on `leadOne.dRel` instead.

  `stock_min` is the best (most negative) of the OTHER candidates already built this frame,
  including hook 2's if it fired -- needed so this hook can hand off once something else has
  genuinely caught up, rather than on a bare distance cutoff (see far_lead.py for why the
  original distance cutoff was replaced, and why this could not just read `sm` for it).

  Never raises: any failure returns [], and personality/longActive/driver-input are re-checked
  every frame inside the state machine, so a wedged state cannot outlive one bad frame.
  """
  try:
    fl = _far_lead_singleton()
    if fl is None:
      return []
    relaxed = str(sm['selfdriveState'].personality) == 'relaxed'
    long_active = bool(sm['carControl'].longActive)
    cs = sm['carState']
    driver_input = bool(cs.gasPressed or cs.brakePressed)
    lead = sm['radarState'].leadOne
    observe_lead_filter(lead, v_ego)       # hook 11b: A/B shadow, observe-only, never returns a value
    # Hook 11's band-slope gate needs a CONTINUOUS range series, spanning the frames where radar
    # reports no lead -- `radarState.leadOne.dRel` is 0.0 on those (struct default), so it cannot
    # supply one. modelV2 publishes leadsV3 every frame, and this is the same conversion radard
    # applies (radard.py:139). The offset lives in far_lead.MODEL_RANGE_OFFSET rather than being
    # imported from radard: pulling a whole service module into the planner process to read one
    # mounting constant is coupling the fork does not need.
    # NB: `fl` above is the FarLeadPreBrake INSTANCE, not the module -- the offset has to be
    # imported, not read off it, or this raises AttributeError and the except below silently
    # disables hook 11 rather than crashing. Caught by test_hook11_wiring.
    from openpilot.grt.far_lead import MODEL_RANGE_OFFSET
    dRel_model = None
    prob_model = None
    leads_v3 = sm['modelV2'].leadsV3
    if len(leads_v3) > 0 and len(leads_v3[0].x) > 0:
      dRel_model = float(leads_v3[0].x[0]) - MODEL_RANGE_OFFSET
      # prob MUST travel with the range: below PROB_GATE the range head has no target and its
      # wander differentiates into phantom closing. Dropping this argument leaves the band
      # ungated (prob=None reads as always-confident) -- the 2026-09-22 bug. See far_lead.
      prob_model = float(leads_v3[0].prob)
    was_armed = bool(fl.armed)
    out = fl.step(bool(lead.present), float(lead.dRel), float(lead.vRel), float(v_ego),
                  relaxed, long_active, driver_input, float(stock_min), dRel_model, prob_model)
    # D4/D5 outcome records. Its OWN try: the outer except below would otherwise turn a logging error into
    # `return []`, silently dropping hook 11's candidate for the frame -- a control change caused by logging.
    try:
      _hook11_pedal_log(fl, was_armed, bool(cs.gasPressed), bool(cs.brakePressed), lead, float(v_ego), out,
                        time.monotonic())
    except Exception:
      _log_exception("hook 11 pedal log")
    observe_front_run(out, float(stock_min), lead, float(v_ego))   # hook 11c: measurement only
    observe_severity(fl)                                            # hook 11d: measurement only
    if _HOOK11_PAUSED:
      global _hook11_paused_logged
      if not _hook11_paused_logged:
        _hook11_paused_logged = True
        _lead_write({"ev": "paused", "t": round(time.monotonic(), 2), "hook": 11,
                     "why": "hook 11 paused: shadow only, its candidate is not in the min()"})
      return []
    return out
  except Exception:
    _log_exception("far_lead_candidates")
    return []


# ----------------------------------------------------------------------------------------
# LEAD-FILTER SHADOW (A/B instrumentation, 2026-09-03). NOT a control path.
# ----------------------------------------------------------------------------------------
# Runs grt/lead_filter.py alongside hook 11's DEPLOYED `_RangeRateFilter` on the same input and
# records where they differ, so the filter's real-world value can be judged from a drive instead
# of from replay alone. Hook 11's own filter and arming are UNTOUCHED: this observes, it never
# returns a value into the planner.
#
# WHY SHADOW RATHER THAN SWITCHING THE ARMING PATH OVER. Measured across 5.63 h / 12 real arm
# events, the new filter in the arming path scores 12 real / 1 FALSE against the deployed
# 12 real / 0 false, for +0.20 s of timing and no extra real arms. One extra false brake per
# 5.6 h is a degradation of the base system for a control gain inside the measurement noise, and
# the fork's first rule is that a feature must never degrade the base system. The filter's
# unambiguous win is the DISPLAY (raw dRel has impossible jumps on 27.8% of far-lead frames;
# filtered is ~0), which is where it is actually deployed. Flip _SHADOW_ONLY to False only with a
# deliberate decision and fresh numbers.
_SHADOW_ONLY = True

_LEAD_LOG = os.path.join(GRT_CONFIG_DIR, "lead_filter.log")
_LEAD_LOG_MAX_BYTES = 4 * 1024 * 1024      # 4 MB live, 8 MB worst case with one rolled file
_LEAD_DISAGREE_M = 2.0                     # log only when the two filters differ by more than this
_LEAD_HEARTBEAT_S = 30.0                   # so a quiet drive still proves the shadow was running

_lead_shadow = None
_lead_shadow_broken = False


def _lead_write(record: dict) -> None:
  """Append one JSON line, rolling over at _LEAD_LOG_MAX_BYTES and RECORDING that it rolled.

  Copied deliberately from set_speed.py rather than invented: the sibling `cruise_log.py`
  recorder had a hard 50 MB cap and, on reaching it, latched off SILENTLY -- every later row was
  stale, and that stale data made a replay claim a 110 km/h set speed on a road posted 60. A cap
  that stops writing without saying so is worse than no cap.
  """
  try:
    rolled = False
    try:
      if os.path.getsize(_LEAD_LOG) >= _LEAD_LOG_MAX_BYTES:
        os.replace(_LEAD_LOG, _LEAD_LOG + ".1")
        rolled = True
    except FileNotFoundError:
      pass
    os.makedirs(GRT_CONFIG_DIR, exist_ok=True)
    with open(_LEAD_LOG, "a") as f:
      if rolled:
        f.write(json.dumps({"ev": "rotated", "why": f"reached {_LEAD_LOG_MAX_BYTES} bytes"}) + "\n")
      f.write(json.dumps(record) + "\n")
  except OSError:
    pass


class _LeadShadow:
  """Old vs new filter on identical input, plus what hook 11's ARMING would have done with each.

  The arming copy matters: filtered-position differences are a proxy, but the only thing that
  answers "did it improve the car" is whether the arm decision changes. Constants are READ from
  far_lead so this cannot drift from the deployed gate.
  """

  def __init__(self):
    from openpilot.grt import far_lead as fl
    from openpilot.grt.lead_filter import LeadFilter
    self.fl = fl
    self.old = fl._RangeRateFilter(fl.ALPHA, fl.BETA)
    self.new = LeadFilter()
    self.old_gate = self._fresh()
    self.new_gate = self._fresh()
    self.n = 0
    self.last_hb = 0.0
    self.arms_old = 0
    self.arms_new = 0

  @staticmethod
  def _fresh():
    return {"present_s": 0.0, "hot": 0.0, "anchor": None, "armed": False}

  def _gate(self, g, present, dRel, v_filt):
    """Mirror of far_lead.step()'s arming branch. Returns True on the frame it would arm."""
    fl = self.fl
    if not present or v_filt is None:
      g.update(self._fresh())
      return False
    if g["armed"]:
      return False
    g["present_s"] += fl.DT_MDL
    if g["present_s"] < fl.PRESENCE_PERSIST_S:
      return False
    a_req = (v_filt ** 2) / (2.0 * max(dRel - fl.STOP_MARGIN, 1.0))
    if a_req > fl.HOT_A_REQ and v_filt <= -fl.HOT_CLOSING_RATE:
      if g["hot"] == 0.0:
        g["anchor"] = dRel
      g["hot"] += fl.DT_MDL
    else:
      g["hot"] = 0.0
      g["anchor"] = None
      return False
    if g["hot"] >= fl.HOT_PERSIST_S and g["anchor"] is not None and g["anchor"] > fl.ARM_MIN_DIST:
      g["armed"] = True
      return True
    return False

  def step(self, present: bool, dRel: float, v_ego: float) -> None:
    self.n += 1
    if present:
      if self.old.x is None:
        self.old.reset(dRel)
      v_old = self.old.update(dRel)
      x_old = self.old.x
      x_new, v_new = self.new.update(True, dRel)
    else:
      self.old.x = None
      self.old.v = 0.0
      self.new.reset()
      x_old = v_old = x_new = None
      v_new = 0.0

    a_old = self._gate(self.old_gate, present, dRel, v_old)
    a_new = self._gate(self.new_gate, present, dRel, v_new if x_new is not None else None)
    self.arms_old += int(a_old)
    self.arms_new += int(a_new)

    # Log an ARM DELTA always; a position disagreement only when it is material; otherwise a
    # slow heartbeat. Never one line per frame -- this is a 20 Hz loop.
    now = time.monotonic()
    if a_old or a_new:
      _lead_write({"ev": "arm", "t": round(now, 2), "old": int(a_old), "new": int(a_new),
                   "dRel": round(float(dRel), 2), "v_ego": round(float(v_ego), 2),
                   "x_old": None if x_old is None else round(x_old, 2),
                   "x_new": None if x_new is None else round(x_new, 2),
                   "v_old": None if v_old is None else round(v_old, 2),
                   "v_new": round(v_new, 2)})
    elif present and x_old is not None and x_new is not None and abs(x_old - x_new) > _LEAD_DISAGREE_M:
      _lead_write({"ev": "diff", "t": round(now, 2), "dRel": round(float(dRel), 2),
                   "x_old": round(x_old, 2), "x_new": round(x_new, 2),
                   "d": round(x_new - x_old, 2), "v_ego": round(float(v_ego), 2)})
    elif now - self.last_hb >= _LEAD_HEARTBEAT_S:
      self.last_hb = now
      _lead_write({"ev": "hb", "t": round(now, 2), "frames": self.n,
                   "arms_old": self.arms_old, "arms_new": self.arms_new,
                   "present": bool(present), "dRel": round(float(dRel), 2)})


def _lead_shadow_singleton():
  global _lead_shadow, _lead_shadow_broken
  if _lead_shadow_broken:
    return None
  if _lead_shadow is None:
    try:
      _lead_shadow = _LeadShadow()
    except Exception:
      _lead_shadow_broken = True
      _log_exception("lead_filter shadow construction; A/B logging disabled")
      return None
  return _lead_shadow


def observe_lead_filter(lead, v_ego: float) -> None:
  """Hook 11b. OBSERVE ONLY -- returns nothing and can change no command.

  Called from far_lead_candidates, which already holds `lead`. Any failure latches the shadow off
  rather than repeating; hook 11 itself is unaffected either way.
  """
  try:
    sh = _lead_shadow_singleton()
    if sh is None:
      return
    sh.step(bool(lead.present), float(lead.dRel), float(v_ego))
  except Exception:
    _log_exception("observe_lead_filter")


# ----------------------------------------------------------------------------------------
# FRONT-RUN RECORDER (measurement, 2026-09-16). NOT a control path.
# ----------------------------------------------------------------------------------------
# Answers the two questions replay cannot: how often does hook 11 actually BIND (its candidate is
# harder than everything else the planner built that frame), and how much earlier does braking
# start because of it? Replay could never answer them because the harness feeds stock_min = 0.0,
# so replayed release times are upper bounds only (captains_log 2026-09-14 (a)). Here stock_min is
# the real one, handed to far_lead_candidates by the planner.
#
# Per EPISODE -- an armed span of hook 11 -- one JSON line at its end, never per frame:
#   bind_s   seconds the hook's candidate was strictly harder than stock's best
#   gain_s   seconds from the arm until stock itself asked for at least as much braking
#   gain_m   metres of range covered in that time, i.e. how much sooner braking began
#   caught   did stock ever catch up, or did the episode end another way
# Written to the existing rotating lead_filter.log, so nothing new can fill /data.
class _FrontRun:
  """One armed span of hook 11 against the planner's own best candidate."""

  def __init__(self):
    self.ep = None
    self.episodes = 0

  def step(self, cand, stock_min: float, dRel: float, v_ego: float, now: float, floor: float) -> None:
    """`floor` is far_lead.HANDOFF_ACCEL -- hook 11's hand-off bar until 2026-10-11, recorded as `handoff` /
    `floor_*` so old and new hand-off points can be compared. Since 2026-10-11 hook 11 hands off when stock
    is HARDER than its command, which is `caught` / `catch_*` here (<= vs <: equality is measure-zero)."""
    if cand is None:
      if self.ep is not None:
        self._close(dRel, now)
      return
    if self.ep is None:
      self.ep = {"t0": now, "d0": float(dRel), "v0": float(v_ego), "bind": 0,
                 "cmd": cand, "stock": stock_min, "catch_t": None, "catch_d": None,
                 "floor_t": None, "floor_d": None,
                 "last_t": now, "last_d": float(dRel)}
    e = self.ep
    e["last_t"] = now
    e["last_d"] = float(dRel)
    if cand < stock_min - 1e-6:
      e["bind"] += 1
    e["cmd"] = min(e["cmd"], cand)
    e["stock"] = min(e["stock"], stock_min)
    if e["catch_t"] is None and stock_min <= cand + 1e-6:
      e["catch_t"] = now
      e["catch_d"] = float(dRel)
    # THE OLD HAND-OFF BAR (until 2026-10-11 far_lead released on `stock_min <= HANDOFF_ACCEL`). Since
    # 2026-10-11 the release is stock harder than this hook's command -- `catch_*` above -- and this
    # crossing is kept only for comparison with the logs before that date.
    if e["floor_t"] is None and stock_min <= floor + 1e-6:
      e["floor_t"] = now
      e["floor_d"] = float(dRel)

  def _close(self, dRel: float, now: float) -> None:
    e = self.ep
    self.ep = None
    self.episodes += 1
    # measured over the frames the hook was actually commanding, so the frame after release
    # (dRel already moved on, hook no longer acting) is not counted
    end_t, end_d = (e["catch_t"], e["catch_d"]) if e["catch_t"] is not None else (e["last_t"], e["last_d"])
    f_t, f_d = (e["floor_t"], e["floor_d"]) if e["floor_t"] is not None else (e["last_t"], e["last_d"])
    _lead_write({"ev": "fr", "n": self.episodes, "t": round(e["t0"], 2),
                 "dur_s": round(e["last_t"] - e["t0"], 2), "bind_s": round(e["bind"] * 0.05, 2),
                 "floor_s": round(f_t - e["t0"], 2), "floor_m": round(e["d0"] - f_d, 1),
                 "handoff": e["floor_t"] is not None,
                 "gain_s": round(end_t - e["t0"], 2), "gain_m": round(e["d0"] - end_d, 1),
                 "caught": e["catch_t"] is not None, "dRel_arm": round(e["d0"], 1),
                 "dRel_end": round(end_d, 1), "v_ego": round(e["v0"], 2),
                 "cmd": round(e["cmd"], 3), "stock": round(e["stock"], 3),
                 "sev": e.get("sev"), "frac": e.get("frac")})   # hook 11d; None if the arm ended before it


_front_run = None
_front_run_broken = False


def _front_run_singleton():
  global _front_run, _front_run_broken
  if _front_run_broken:
    return None
  if _front_run is None:
    try:
      _front_run = _FrontRun()
    except Exception:
      _front_run_broken = True
      _log_exception("front_run construction; front-run logging disabled")
      return None
  return _front_run


def observe_front_run(out: list, stock_min: float, lead, v_ego: float) -> None:
  """Hook 11c. MEASUREMENT ONLY -- returns nothing and can change no command.

  `out` is exactly what hook 11 just returned: [] when it is not armed, else one candidate.
  """
  try:
    fr = _front_run_singleton()
    if fr is None:
      return
    from openpilot.grt.far_lead import HANDOFF_ACCEL   # the OLD hand-off bar; recorded for comparison
    cand = float(out[0][0]) if out else None
    fr.step(cand, float(stock_min), float(lead.dRel), float(v_ego), time.monotonic(), HANDOFF_ACCEL)
  except Exception:
    _log_exception("observe_front_run")


def ramp_relaxed_accel(a_target: float, sm, long_active: bool) -> float:
  """Hook 7. Gentle the RISE of the accel command in relaxed personality.

  See openpilot/grt/accel_ramp.py for why this is a jerk cap (m/s^3) and not a
  time-to-target in seconds — the short version is that the plan's commands are brief
  transients, so a time constant cuts their amplitude instead of their slope.

  Safety, and why this one CAN claim it cannot make braking weaker (unlike hook 6):
    * on a rise the output is min(plan, ...), on a fall it is exactly plan. So the
      commanded accel is never GREATER than the planner asked for, in any state — a sudden
      demand for hard braking passes through in the same frame, unfiltered.
    * a rise that is merely the release of braking is not delayed: the ramp restarts from
      max(prev, 0), so only the throttle portion is gentled.
    * relaxed personality only, and the state is dropped whenever it is not active.

  Applied AFTER the planner's min(), deliberately: this shapes the delivery of whichever
  candidate won, rather than biasing the selection between them.

  Never raises: any failure returns the planner's own value unchanged.
  """
  try:
    ramp = _accel_ramp_singleton()
    if ramp is None:
      return a_target
    active = long_active and str(sm['selfdriveState'].personality) == 'relaxed'
    return ramp.update(float(a_target), active)
  except Exception:
    _log_exception("ramp_relaxed_accel")
    return a_target


# ----------------------------------------------------------------------------------------
# SEVERITY-TEST RECORDER (hook 11d, 2026-09-28). NOT a control path.
# ----------------------------------------------------------------------------------------
# far_lead evaluates its severity test once per arm, SEV_AT_S after arming, and picks that arm's
# stopping fraction from it. This writes each evaluation to lead_filter.log as one "sev" line the
# moment it happens, and tags the open front-run episode so its "fr" line carries sev/frac too.
_sev_seen = 0


def observe_severity(fl) -> None:
  """Hook 11d. MEASUREMENT ONLY -- returns nothing and can change no command."""
  global _sev_seen
  try:
    n = int(getattr(fl, "sev_count", 0))
    s = getattr(fl, "sev_last", None)
    if n == _sev_seen or s is None:
      return
    _sev_seen = n
    _lead_write({"ev": "sev", "t": round(time.monotonic(), 2), **s})
    fr = _front_run
    if fr is not None and fr.ep is not None:
      fr.ep["sev"] = s.get("a_live")
      fr.ep["frac"] = s.get("frac")
  except Exception:
    _log_exception("observe_severity")


# ----------------------------------------------------------------------------------------
# HOOK 11 DRIVER-PEDAL OUTCOMES (operator D4/D5, 2026-09-30; DANGER_HOOK_HANDOFF.md section 3a). NOT a control path.
# ----------------------------------------------------------------------------------------
# far_lead already releases on either pedal (driver_input -> _reset()); only the record is new. Throttle while armed
# -> outcome "false" (the driver overrode the braking); brake -> "fail" (the driver had to brake); both -> "fail".
# carState and carControl can straddle a frame, so a release for any other reason is claimed by a pedal that
# registers within the next _PEDAL_WINDOW frames: ONE record, on the pedal frame, armed_s measured to the release.
# These are review labels for the road video, not a failure rate (baseline before hook 12: 4 % brake, 3 % throttle).
_PEDAL_WINDOW = 5
_h11 = {"t_arm": None, "last_cmd": None, "pending": None}


def _hook11_pedal_log(fl, was_armed: bool, gas: bool, brake: bool, lead, v_ego: float, out: list, now: float) -> None:
  st = _h11
  pedal = "brake" if brake else ("gas" if gas else None)

  def record(base, pedal_):
    r = dict(base)
    r.update({"ev": "driver", "hook": 11, "outcome": "fail" if pedal_ == "brake" else "false", "pedal": pedal_,
              "t": round(now, 2)})
    _lead_write(r)

  if st["pending"] is not None:
    if pedal is not None:
      record(st["pending"][0], pedal)
      st["pending"] = None
    else:
      st["pending"][1] -= 1
      if st["pending"][1] <= 0:
        st["pending"] = None             # no pedal followed: the fr line already covers this release
  armed = bool(fl.armed)
  if armed and not was_armed:
    st["t_arm"] = now
  if was_armed and not armed:
    base = {"armed_s": round(now - st["t_arm"], 2) if st["t_arm"] is not None else None,
            "dRel": round(float(lead.dRel), 1), "v_ego": round(v_ego, 2),
            "cmd": round(st["last_cmd"], 3) if st["last_cmd"] is not None else None}
    if pedal is not None:
      record(base, pedal)
    else:
      st["pending"] = [base, _PEDAL_WINDOW]
    st["t_arm"] = None
  if out:
    st["last_cmd"] = float(out[0][0])
  elif not armed:
    st["last_cmd"] = None


# ----------------------------------------------------------------------------------------
# HOOK 12 -- danger_hook (2026-09-30). See grt/danger_hook.py and DANGER_HOOK_HANDOFF.md.
# ----------------------------------------------------------------------------------------
_danger = None
_danger_broken = False
_DANGER_LOG = os.path.join(GRT_CONFIG_DIR, "danger_hook.log")


def _danger_singleton():
  """Return hook 12's state, or None if it cannot be built (latched off for the drive, as hook 11)."""
  global _danger, _danger_broken
  if _danger_broken:
    return None
  if _danger is None:
    try:
      from openpilot.grt.danger_hook import DangerHook
      _danger = DangerHook(log_path=_DANGER_LOG, log_exception=_log_exception)
    except Exception:
      _danger_broken = True
      _log_exception("danger_hook construction; hook 12 disabled")
      return None
  return _danger


def danger_candidates(sm, v_ego: float) -> list:
  """Hook 12. Early braking for a stopped/slow lead first seen far away, RELAXED personality only.
  One more min() candidate; [] when inert. Never raises: any failure returns []."""
  try:
    dh = _danger_singleton()
    if dh is None:
      return []
    return dh.step_sm(sm, float(v_ego), time.monotonic())
  except Exception:
    _log_exception("danger_candidates")
    return []
