#!/usr/bin/env python3
"""Tests for the planner hooks (openpilot/grt/hooks.py).

Runs with STUBBED openpilot deps so it works on a dev box that cannot import openpilot.

    python3 openpilot/grt/tests/test_hooks.py

The safety-relevant properties asserted here:
  * hook 2 is INERT by default (SmartCruiseControlMapHazardAccel defaults off),
  * its candidate can never make braking WEAKER than stock (min() semantics),
  * an unregistered param degrades to off instead of raising,
  * a controller exception cannot propagate into plannerd.
"""
import pathlib
import sys
import types
from types import SimpleNamespace as NS

GRT = pathlib.Path(__file__).resolve().parents[1]


def _stub(name, **attrs):
  m = types.ModuleType(name)
  for k, v in attrs.items():
    setattr(m, k, v)
  sys.modules[name] = m


for p in ("openpilot", "openpilot.cereal", "openpilot.common", "openpilot.selfdrive",
          "openpilot.selfdrive.car", "openpilot.selfdrive.controls",
          "openpilot.selfdrive.controls.lib",
          "openpilot.selfdrive.controls.lib.longitudinal_mpc_lib", "openpilot.grt"):
  sys.modules.setdefault(p, types.ModuleType(p))


class FakeParams:
  vals = {"SmartCruiseControlMap": True, "SmartCruiseControlMapHazardAccel": False}

  def __init__(self, *a, **k):
    pass

  def get_bool(self, k):
    if k not in FakeParams.vals:
      raise Exception("UnknownKeyName")   # mirrors openpilot's behaviour
    return FakeParams.vals[k]


_stub("openpilot.cereal.messaging", SubMaster=object)
_stub("openpilot.common.constants", CV=NS(KPH_TO_MS=1 / 3.6, KPH_TO_MPH=1 / 1.609344))


class FakeAlert:
  def __init__(self, t1, t2, status, size, priority, visual, audible, duration, creation_delay=0.):
    self.alert_text_1, self.alert_text_2 = t1, t2
    self.audible_alert = audible
    self.priority = priority
    self.alert_type = ""
    self.event_type = None


for _p in ("openpilot.selfdrive.selfdrived",):
  sys.modules.setdefault(_p, types.ModuleType(_p))
_stub("openpilot.selfdrive.selfdrived.events", Alert=FakeAlert,
      AlertStatus=NS(normal=0), AlertSize=NS(mid=2), Priority=NS(LOW=2),
      AudibleAlert=NS(prompt="prompt"), VisualAlert=NS(none=0))
_stub("openpilot.common.params", Params=FakeParams)
_stub("openpilot.common.realtime", DT_MDL=0.05, DT_CTRL=0.01)


class ButtonType:
  accelCruise = 1
  decelCruise = 2


_stub("openpilot.selfdrive.car.cruise", V_CRUISE_UNSET=255.0, V_CRUISE_MIN=8, V_CRUISE_MAX=145,
      ButtonType=ButtonType)
_stub("openpilot.common.swaglog", cloudlog=NS(exception=lambda *a, **k: None))
_stub("openpilot.selfdrive.controls.lib.longitudinal_mpc_lib.long_mpc",
      LongitudinalPlanSource=NS(cruise="cruise"))
_stub("openpilot.selfdrive.controls.lib.drive_helpers",
      should_stop=lambda v, a: bool(v < 0.5 and a < -0.2))

import importlib.util as _ilu  # noqa: E402


def _load(name, path):
  spec = _ilu.spec_from_file_location(name, path)
  mod = _ilu.module_from_spec(spec)
  sys.modules[name] = mod
  spec.loader.exec_module(mod)
  return mod


_reg0 = _load("openpilot.grt.registry", str(GRT / "registry.py"))
# See test_set_speed.py: isolate from the device's real /data/media/0/grt flag files.
import tempfile as _tf  # noqa: E402
_reg0.GRT_CONFIG_DIR = _tf.mkdtemp(prefix="grt-test-")
scc = _load("openpilot.grt.scc_map", str(GRT / "scc_map.py"))
scc._DEBUG_LOG = None
ss = _load("openpilot.grt.set_speed", str(GRT / "set_speed.py"))
ss._DEBUG_LOG = None
hooks = _load("openpilot.grt.hooks", str(GRT / "hooks.py"))

A_CRUISE_MIN = -1.2  # must track longitudinal_planner.A_CRUISE_MIN


def SM(curve=0., hz="", hzd=0., l1=None):
  # field names MUST match the real cereal schema (radarState.LeadData.present)
  lead = lambda d: NS(present=(d is not None), dRel=(d or 0.))
  return {'mapdOut': NS(mapCurveSpeed=curve, speedLimitSuggestedSpeed=0., nextHazard=hz,
                        nextHazardDistance=hzd, nextSpeedLimit=0.,
                        nextSpeedLimitDistance=0., suggestedSpeed=0.),
          'radarState': NS(leadOne=lead(l1), leadTwo=lead(None))}


results = []


def check(name, cond):
  results.append(cond)
  print(f"  {'PASS' if cond else '**FAIL**':9s} {name}")


def settle(sm, frames=5, v_cruise=30., v_ego=15.):
  out = v_cruise
  for _ in range(frames):
    out = hooks.limit_v_cruise(sm, v_cruise, v_ego, True, False, 0.)
  return out


class FakeHelper:
  """Stand-in for VCruiseHelper — only what hook 3 touches."""

  def __init__(self, v_cruise=80.0, pcm=False):
    self.CP = NS(pcmCruise=pcm)
    self.v_cruise_kph = v_cruise
    self.v_cruise_cluster_kph = v_cruise


class SM3:
  """Minimal SubMaster carrying mapdOut (+ grtSetSpeedState for the alert hook)."""

  def __init__(self, limit_kph=60.0, way="current", alive=True, state=None):
    self.msg = NS(speedLimit=limit_kph / 3.6, tileLoaded=True, waySelectionType=way)
    self.state = state
    self.alive = {'mapdOut': alive, 'grtSetSpeedState': state is not None}
    self.valid = {'mapdOut': True, 'grtSetSpeedState': True}

  def __getitem__(self, k):
    return self.state if k == 'grtSetSpeedState' else self.msg


def _reset_hook3():
  hooks._set_speed = None
  hooks._set_speed_broken = False
  hooks._exc_counts.clear()


def test_hook3():
  """Hook 3 runs in `card`, which publishes carState — if it dies, everything downstream dies.
  Same guarantees as hooks 1/2, asserted on the shim rather than on the tracker."""
  saved = dict(FakeParams.vals)
  FakeParams.vals["SmartCruiseControlSetSpeed"] = True
  CS = NS(buttonEvents=[])

  # the engage seed writes BOTH fields — the one property the tracker's own tests cannot see
  _reset_hook3()
  h = FakeHelper(105.0)
  sm = SM3(60.0)
  hooks.track_set_speed(sm, CS, h, True, True)          # engage edge
  check("hook3 seeds and writes v_cruise_kph AND v_cruise_cluster_kph",
        h.v_cruise_kph == 60.0 and h.v_cruise_cluster_kph == 60.0)

  # no decision -> neither field touched
  _reset_hook3()
  h = FakeHelper(80.0)
  hooks.track_set_speed(SM3(60.0), CS, h, True)
  check("hook3 leaves both fields alone when there is no decision",
        h.v_cruise_kph == 80.0 and h.v_cruise_cluster_kph == 80.0)

  # a raising tracker must not propagate into card
  _reset_hook3()
  hooks._set_speed = NS(update=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
  h = FakeHelper(80.0)
  hooks.track_set_speed(SM3(60.0), CS, h, True)
  check("hook3 swallows a tracker exception (card must never die)",
        h.v_cruise_kph == 80.0 and h.v_cruise_cluster_kph == 80.0)
  check("hook3 counts the exception instead of logging every frame",
        hooks._exc_counts.get("set_speed update") == 1)
  for _ in range(50):
    hooks.track_set_speed(SM3(60.0), CS, h, True)
  check("hook3 exception logging is rate-limited (38,300-in-one-drive lesson)",
        hooks._exc_counts["set_speed update"] == 51)

  # hard construction failure must latch, exactly like hooks 1/2
  _reset_hook3()
  orig = ss.SetSpeedLimitTracker
  ss.SetSpeedLimitTracker = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
  h = FakeHelper(80.0)
  hooks.track_set_speed(SM3(60.0), CS, h, True)
  check("hook3 hard construction failure -> no-op, no raise", h.v_cruise_kph == 80.0)
  check("hook3 construction failure is latched (not retried every frame)",
        hooks._set_speed_broken is True)
  ss.SetSpeedLimitTracker = orig

  # PCM cars read the set speed off CAN; adopting there would flap
  _reset_hook3()
  h = FakeHelper(80.0, pcm=True)
  for _ in range(int(ss.LIMIT_STABLE_S / 0.01) + 2):
    hooks.track_set_speed(SM3(60.0), CS, h, True, True)
  check("hook3 is inert on a pcmCruise car", h.v_cruise_kph == 80.0)

  test_hook4()
  test_hook5()

  _reset_hook3()
  FakeParams.vals.clear()
  FakeParams.vals.update(saved)


def test_hook5():
  """Coast-down softening. The safety property is that it can only ever RAISE a_cruise, and only
  when the cruise branch is the sole reason for braking."""
  hooks._v_cruise_lowered = False
  A = A_CRUISE_MIN                                   # -1.2, the stock floor
  check("hook5 softens plain overspeed decel to -COAST_DECEL",
        hooks.soften_cruise_decel(A, 27.8, 30.6) == -hooks.COAST_DECEL)
  check("hook5 leaves an already-gentle a_cruise alone",
        hooks.soften_cruise_decel(-0.2, 27.8, 30.6) == -0.2)
  check("hook5 never makes braking HARDER", hooks.soften_cruise_decel(A, 27.8, 30.6) > A)
  check("hook5 does not touch acceleration", hooks.soften_cruise_decel(0.8, 27.8, 20.0) == 0.8)
  # forceDecel demands a stop with v_cruise = 0 -- full authority must remain
  check("hook5 skipped when v_cruise ~ 0 (forceDecel)",
        hooks.soften_cruise_decel(A, 0.0, 20.0) == A)
  # while the map controller is shaping the slow-down, the approach profile keeps full authority
  # so its late-hazard self-escalation still works
  hooks._v_cruise_lowered = True
  check("hook5 skipped while hook 1 lowered v_cruise (map/curve/hazard)",
        hooks.soften_cruise_decel(A, 15.0, 25.0) == A)
  hooks._v_cruise_lowered = False
  # and hook 1 sets that flag correctly
  _reset_hook3()
  FakeParams.vals["SmartCruiseControlMap"] = True
  settle(SM(hz="stop", hzd=30.0))
  check("hook1 records that it lowered v_cruise", hooks._v_cruise_lowered is True)
  settle(SM())                                       # clear road -> no lowering
  check("hook1 clears the flag on a clear road", hooks._v_cruise_lowered is False)
  check("hook5 cannot raise into plannerd", hooks.soften_cruise_decel(None, 27.8, 30.6) is None)


def test_hook4():
  """The confirmation alert. Built as a plain Alert with a fork-owned alert_type string, so no
  EventName enumerant and no schema change — which is what makes it work on a prebuilt branch."""
  no_state = SM3(60.0)
  check("hook4 returns [] when card is not publishing the state",
        hooks.set_speed_alerts(no_state, True) == [])

  idle = SM3(60.0, state=NS(pending=False, pendingLimit=0.0, secondsLeft=0.0,
                            setSpeed=100.0, tracking=True, authorisedLimit=100.0,
                            active=True, pendingIsIncrease=False,
                            authorisedNextLimit=0.0))
  check("hook4 returns [] when nothing is pending", hooks.set_speed_alerts(idle, True) == [])

  pend = SM3(60.0, state=NS(pending=True, pendingLimit=80.0, secondsLeft=7.5,
                            setSpeed=120.0, tracking=True, authorisedLimit=120.0,
                            active=True, pendingIsIncrease=False,
                            authorisedNextLimit=0.0))
  alerts = hooks.set_speed_alerts(pend, True)
  check("hook4 emits exactly one alert while pending", len(alerts) == 1)
  a = alerts[0]
  check("hook4 alert names the limit in km/h when metric",
        "80" in a.alert_text_1 and "km/h" in a.alert_text_1)
  check("hook4 alert names the DIRECTION-MATCHED button (80 < 120 => SET/-)",
        "SET/-" in a.alert_text_2)
  check("hook4 alert makes a sound", a.audible_alert == "prompt")
  check("hook4 alert_type is fork-owned (AlertManager keys on it, not on an EventName)",
        a.alert_type == "grtSetSpeedPending")
  check("hook4 alert is ET.WARNING (survives clear_event_types while engaged)",
        a.event_type == "warning")

  imperial = hooks.set_speed_alerts(pend, False)
  check("hook4 converts to mph when the driver is imperial",
        "50" in imperial[0].alert_text_1 and "mph" in imperial[0].alert_text_1)

  broken = NS(alive={'grtSetSpeedState': True})
  check("hook4 cannot raise into selfdrived", hooks.set_speed_alerts(broken, True) == [])



def test_front_run():
  """Hook 11c, the front-run recorder: measurement only, one line per armed span."""
  print("\nhook 11c: front-run recorder")
  rec = []
  saved = hooks._lead_write
  hooks._lead_write = rec.append
  try:
    LEAD = lambda d: NS(present=True, dRel=d)

    FLOOR = -0.40            # far_lead.HANDOFF_ACCEL; hook 11 hands off when stock reaches it

    def run(frames, floor=FLOOR):
      """frames: [(cand, stock_min, dRel)] -> the records written."""
      rec.clear()
      hooks._front_run = hooks._FrontRun()
      t = 0.0
      for cand, stock, d in frames:
        hooks._front_run.step(None if cand is None else float(cand), float(stock), float(d), 25.0, t, floor)
        t += 0.05
      return list(rec)

    # hook binds for 1.0 s (20 frames) from 100 m, then stock asks for at least as much at 80 m
    r = run([(-0.40, 0.0, 100.0 - 1.0 * i) for i in range(20)]
            + [(-0.60, -0.60, 80.0)] + [(None, -0.60, 79.0)])
    check("one record per armed span, written at its end", len(r) == 1 and r[0]["ev"] == "fr")
    check("bind_s counts only frames where the hook was strictly harder than stock",
          r and abs(r[0]["bind_s"] - 1.0) < 1e-6)
    check("caught = stock eventually asked for as much braking", r and r[0]["caught"] is True)
    check("gain_s is arm -> stock catching up", r and abs(r[0]["gain_s"] - 1.0) < 1e-6)
    check("gain_m is the range covered in that time (100 -> 80 m)",
          r and abs(r[0]["gain_m"] - 20.0) < 0.05)

    # stock already at least as hard on the very first armed frame: no front-run, no distance gained
    r = run([(-0.40, -1.00, 90.0), (-0.40, -1.00, 89.0), (None, -1.00, 88.0)])
    check("stock already harder at the arm -> bind_s 0, gain 0",
          r and r[0]["bind_s"] == 0.0 and r[0]["gain_s"] == 0.0 and abs(r[0]["gain_m"]) < 0.05)

    # released without stock ever catching up (e.g. the lead was lost)
    r = run([(-0.40, 0.0, 70.0 - i) for i in range(10)] + [(None, 0.0, 60.0)])
    check("episode that ends without stock catching up is recorded as caught=False",
          r and r[0]["caught"] is False and abs(r[0]["gain_m"] - 9.0) < 0.05)

    # two spans in one drive are two records, numbered
    r = run([(-0.40, 0.0, 100.0), (None, 0.0, 99.0), (-0.50, 0.0, 80.0), (None, 0.0, 79.0)])
    check("each armed span is its own numbered record", len(r) == 2 and [x["n"] for x in r] == [1, 2])

    # never one line per frame: 200 armed frames, still nothing until the span ends
    rec.clear()
    hooks._front_run = hooks._FrontRun()
    for i in range(200):
      hooks._front_run.step(-0.40, 0.0, 100.0 - 0.05 * i, 25.0, i * 0.05, FLOOR)
    check("nothing is written while the span is open (20 Hz loop)", rec == [])

    # measurement must never raise into the planner
    hooks._front_run = hooks._FrontRun()
    before = len(rec)
    hooks.observe_front_run([(-0.4, "lead0", False)], float("nan"), NS(dRel=float("nan")), 25.0)
    hooks.observe_front_run([], None, NS(dRel=None), 25.0)
    check("observe_front_run swallows bad input instead of raising", len(rec) >= before)
    check("hook 11c is wired into far_lead_candidates",
          "observe_front_run(out" in (GRT / "hooks.py").read_text())

    # THE HAND-OFF BAR (2026-09-16). far_lead releases on `stock_min <= FLOOR`, not on stock
    # matching this hook's own command, so `floor_*` is the crossing that actually ends the span.
    # On the first 8 real spans the strict bar was reached once; the FLOOR bar is the useful one.
    r = run([(-0.80, 0.0, 100.0 - 1.0 * i) for i in range(20)]
            + [(-0.80, -0.45, 80.0)] + [(None, -0.45, 79.0)])
    check("hand-off recorded when stock reaches FLOOR, even though it never matched the hook's "
          "own harder command", r and r[0]["handoff"] is True and r[0]["caught"] is False)
    check("floor_s / floor_m measure arm -> stock reaching FLOOR",
          r and abs(r[0]["floor_s"] - 1.0) < 1e-6 and abs(r[0]["floor_m"] - 20.0) < 0.05)
    check("the FLOOR bar is reached no later than the hook's own command bar",
          r and r[0]["floor_s"] <= r[0]["gain_s"])

    r = run([(-0.40, 0.0, 70.0 - i) for i in range(10)] + [(None, 0.0, 60.0)])
    check("stock never reaching FLOOR -> handoff False, measured to the last commanding frame",
          r and r[0]["handoff"] is False and abs(r[0]["floor_m"] - 9.0) < 0.05)

    check("the hand-off bar comes from far_lead, not a copy that could drift",
          "from openpilot.grt.far_lead import HANDOFF_ACCEL" in (GRT / "hooks.py").read_text())
    check("hook 11c records HANDOFF_ACCEL (the old hand-off bar, for comparison), not FLOOR",
          "time.monotonic(), HANDOFF_ACCEL)" in (GRT / "hooks.py").read_text())
  finally:
    hooks._lead_write = saved
    hooks._front_run = None


def test_severity_recorder():
  """Hook 11d: one "sev" line per far_lead severity evaluation, and the fr line carries sev/frac."""
  print("\nhook 11d: severity recorder")
  rec = []
  saved = hooks._lead_write
  hooks._lead_write = rec.append
  try:
    hooks._sev_seen = 0
    hooks._front_run = hooks._FrontRun()
    hooks._front_run.step(-0.4, 0.0, 100.0, 25.0, 0.0, -0.40)          # an open armed episode
    sev = {"a_live": 0.81, "closing": 11.11, "d": 99.7, "d_safe": 24.5, "v_ego": 21.7, "severe": True, "frac": 0.5}
    fl = NS(sev_count=1, sev_last=sev)
    hooks.observe_severity(fl)
    check("a new evaluation writes one sev line with the formula's inputs and the fraction chosen",
          len(rec) == 1 and rec[0]["ev"] == "sev" and rec[0]["a_live"] == 0.81 and rec[0]["frac"] == 0.5
          and all(k in rec[0] for k in ("t", "closing", "d", "d_safe", "v_ego", "severe")))
    hooks.observe_severity(fl)
    check("the same evaluation is not written twice (20 Hz loop)", len(rec) == 1)
    hooks._front_run.step(None, 0.0, 90.0, 25.0, 1.0, -0.40)           # the episode ends
    check("the episode's fr line carries sev and frac", len(rec) == 2 and rec[1]["ev"] == "fr"
          and rec[1]["sev"] == 0.81 and rec[1]["frac"] == 0.5)
    hooks._front_run.step(-0.4, 0.0, 80.0, 25.0, 2.0, -0.40)
    hooks._front_run.step(None, 0.0, 79.0, 25.0, 2.5, -0.40)
    check("an arm that ended before the test has sev/frac None", rec[-1]["ev"] == "fr"
          and rec[-1]["sev"] is None and rec[-1]["frac"] is None)
    n = len(rec)
    hooks.observe_severity(NS(sev_count=2, sev_last="not a dict"))
    hooks.observe_severity(None)
    check("observe_severity swallows bad input instead of raising", len(rec) == n)
    check("hook 11d is wired into far_lead_candidates, after hook 11c",
          "observe_severity(fl)" in (GRT / "hooks.py").read_text())
  finally:
    hooks._lead_write = saved
    hooks._front_run = None
    hooks._sev_seen = 0


def test_danger_integration():
  """Hook 12 (DANGER_HOOK_HANDOFF.md section 7, tests 9 and 10): it only competes in the planner's min(), and nothing
  after the min() can soften it."""
  print("\nhook 12: planner min() and post-min() layers")
  src = (GRT.parent / "selfdrive" / "controls" / "lib" / "longitudinal_planner.py").read_text()
  i11 = src.find("grt_hooks.far_lead_candidates(")
  i12 = src.find("candidates += grt_hooks.danger_candidates(sm, v_ego)")
  imin = src.find("min(candidates, key=")
  check("planner: hook 12's candidate is added after hook 11's and before the min()", 0 < i11 < i12 < imin)
  blk = src[src.rfind("# GRT-MOD-START", 0, i12):src.find("# GRT-MOD-END", i12)]
  check("...inside its own GRT-MOD-START/END sentinel", "hook 12" in blk and "GRT-MOD-START" in blk)
  h12 = [(-2.0, "lead0", False)]
  pick = lambda cands: min(cands, key=lambda c: c[0])[0]
  check("stock at -3.0: hook 12 at -2.0 does not change the output", pick([(-3.0, "mpc", False)] + h12) == -3.0)
  check("stock at 0.0: the output is hook 12's", pick([(0.0, "mpc", False)] + h12) == -2.0)
  check("hook 12 never makes the output less negative than without it",
        all(pick([(a, "s", False)] + h12) <= a for a in (-3.5, -2.5, -2.0, -1.0, 0.0, 1.0)))
  check("the planner's final clip floor ACCEL_MIN (-3.5) is below hook 12's CAP (-2.5)",
        "ACCEL_MIN = -3.5" in (GRT.parents[1] / "opendbc_repo" / "opendbc" / "car" / "interfaces.py").read_text())
  class SMr:
    def __getitem__(self, k):
      return NS(personality='relaxed') if k == 'selfdriveState' else NS()
  outs = []
  for a in (0.8, 0.8, 0.5, -2.0, -2.0):                     # throttle, then a -2.0 demand
    r = hooks.ramp_relaxed_accel(a, SMr(), True)
    outs.append(hooks.hold_throttle(r, SMr(), 25.0, 30.0, True))
  check("hooks 7 and 10 (A+C) pass a -2.0 command through unsoftened, even straight after throttle",
        outs[-2] <= -2.0 + 1e-9 and outs[-1] <= -2.0 + 1e-9)


def test_hook11_pedal_outcomes():
  """D4/D5 for hook 11 (section 3a, test 11b): throttle while armed -> 'false', brake -> 'fail', on the release frame
  or within 5 frames; logging can never change hook 11's candidates."""
  print("\nhook 11: driver-pedal outcome records (D4/D5)")

  class FakeFL:
    """A scripted hook 11: arms when told, releases on any driver input or longActive off, like far_lead."""
    def __init__(self):
      self.armed = False
      self.arm = False

    def step(self, present, dRel, vRel, v_ego, relaxed, long_active, driver_input, stock_min, dm, pm):
      if driver_input or not long_active:
        self.armed = False
        return []
      if self.arm:
        self.armed = True
      return [(-0.6, "lead0", False)] if self.armed else []

  class SMp:
    def __init__(self, gas=False, brake=False, la=True):
      self.gas, self.brake, self.la = gas, brake, la

    def __getitem__(self, k):
      if k == 'selfdriveState':
        return NS(personality='relaxed')
      if k == 'carControl':
        return NS(longActive=self.la)
      if k == 'carState':
        return NS(gasPressed=self.gas, brakePressed=self.brake)
      if k == 'radarState':
        return NS(leadOne=NS(present=True, dRel=90.0, vRel=-8.0))
      if k == 'modelV2':
        return NS(leadsV3=[NS(x=[91.5], prob=0.9)])
      raise KeyError(k)

  rec = []
  saved_w, saved_fr = hooks._lead_write, hooks._front_run
  hooks._lead_write = rec.append

  def fresh():
    rec.clear()
    hooks._h11.update({"t_arm": None, "last_cmd": None, "pending": None})
    hooks._far_lead = FakeFL(); hooks._far_lead_broken = False
    hooks._front_run = hooks._FrontRun()
    hooks._far_lead.arm = True
    for _ in range(10):
      hooks.far_lead_candidates(SMp(), 25.0, 0.0)
    return hooks._far_lead

  drv = lambda: [r for r in rec if r.get("ev") == "driver"]
  try:
    for pedal, kw, outcome in (("gas", dict(gas=True), "false"), ("brake", dict(brake=True), "fail"),
                               ("both", dict(gas=True, brake=True), "fail")):
      f = fresh()
      f.arm = False
      hooks.far_lead_candidates(SMp(**kw), 25.0, 0.0)
      d = drv()
      check(f"{pedal} while hook 11 armed -> one driver record, outcome {outcome}",
            len(d) == 1 and d[0]["hook"] == 11 and d[0]["outcome"] == outcome
            and all(k in d[0] for k in ("t", "armed_s", "dRel", "v_ego", "cmd", "pedal")) and d[0]["cmd"] == -0.6)
    rec.clear(); hooks._h11.update({"t_arm": None, "last_cmd": None, "pending": None})
    hooks._far_lead = FakeFL()
    for kw in (dict(gas=True), dict(brake=True)):
      hooks.far_lead_candidates(SMp(**kw), 25.0, 0.0)
    check("pedal while hook 11 is not armed -> no record", drv() == [])
    f = fresh(); f.arm = False
    hooks.far_lead_candidates(SMp(la=False), 25.0, 0.0)          # released for longActive, no pedal yet
    for _ in range(2):
      hooks.far_lead_candidates(SMp(la=False), 25.0, 0.0)
    hooks.far_lead_candidates(SMp(la=False, brake=True), 25.0, 0.0)
    for _ in range(5):
      hooks.far_lead_candidates(SMp(la=False, brake=True), 25.0, 0.0)
    check("longActive off, brake 3 frames later -> exactly one record, fail", len(drv()) == 1 and drv()[0]["outcome"] == "fail")
    f = fresh(); f.arm = False
    for _ in range(6):
      hooks.far_lead_candidates(SMp(la=False), 25.0, 0.0)
    hooks.far_lead_candidates(SMp(la=False, brake=True), 25.0, 0.0)
    check("brake 6 frames after the release -> no driver record", drv() == [])
    f = fresh()
    saved_log = hooks._hook11_pedal_log

    def boom(*a, **k):
      raise RuntimeError("logging failure")
    hooks._hook11_pedal_log = boom
    saved_paused = hooks._HOOK11_PAUSED
    hooks._HOOK11_PAUSED = False                 # the unpaused contract, so it still holds when hook 11 resumes
    try:
      out = hooks.far_lead_candidates(SMp(), 25.0, 0.0)
    finally:
      hooks._hook11_pedal_log = saved_log
      hooks._HOOK11_PAUSED = saved_paused
    check("a logging failure does not change hook 11's returned candidates", out == [(-0.6, "lead0", False)])
    check("the pedal logger is called inside its own try in far_lead_candidates",
          "_hook11_pedal_log(fl, was_armed" in (GRT / "hooks.py").read_text())
    # PAUSE (2026-11-11): the state machine still runs and arms, but nothing reaches the planner.
    f = fresh(); rec.clear()
    hooks._HOOK11_PAUSED = True; hooks._hook11_paused_logged = False
    try:
      outs = [hooks.far_lead_candidates(SMp(), 25.0, 0.0) for _ in range(5)]
    finally:
      hooks._HOOK11_PAUSED = saved_paused
    check("paused: an ARMED hook 11 returns [] every frame", f.armed and all(o == [] for o in outs))
    check("paused: exactly one 'paused' record per process run",
          len([r for r in rec if r.get("ev") == "paused" and r.get("hook") == 11]) == 1)
    check("hook 11 is paused in the deployed source", "\n_HOOK11_PAUSED = True\n" in (GRT / "hooks.py").read_text())
  finally:
    hooks._lead_write = saved_w
    hooks._front_run = saved_fr
    hooks._far_lead = None
    hooks._h11.update({"t_arm": None, "last_cmd": None, "pending": None})


def test_hook11_wiring():
  """far_lead_candidates() swallows every exception and returns [] -- so a wiring mistake does not
  crash the planner, it silently disables hook 11. Nothing else in this file actually CALLS it,
  which is exactly how a bad modelV2 read would ship unnoticed. This drives the real function.
  """
  fl = _load("openpilot.grt.far_lead", str(GRT / "far_lead.py"))

  class SM11:
    def __init__(self, x=None, present=True, dRel=90.0, prob=0.9):
      self.x = x
      self.present = present
      self.dRel = dRel
      self.prob = prob        # LeadDataV3.prob @0 -- ALWAYS present in the real schema

    def __getitem__(self, k):
      if k == 'selfdriveState':
        return NS(personality='relaxed')
      if k == 'carControl':
        return NS(longActive=True)
      if k == 'carState':
        return NS(gasPressed=False, brakePressed=False)
      if k == 'radarState':
        return NS(leadOne=NS(present=self.present, dRel=self.dRel, vRel=-8.0))
      if k == 'modelV2':
        leads = [] if self.x is None else [NS(x=[self.x], prob=self.prob)]
        return NS(leadsV3=leads)
      raise KeyError(k)

  hooks._far_lead = fl.FarLeadPreBrake()
  hooks._far_lead_broken = False
  # Since 2026-09-24 the band samples EVERY frame and never re-seeds: one call, one sample.
  # A hook that never reaches the band leaves d empty.
  hooks.far_lead_candidates(SM11(x=100.0 + fl.MODEL_RANGE_OFFSET), 30.0, 0.0)
  d = hooks._far_lead.band.d
  check("far_lead_candidates actually reaches the band (hook 11 is not silently disabled)",
        len(d) == 1)
  check("...and the model range is converted by MODEL_RANGE_OFFSET, not passed raw",
        bool(d) and abs(d[-1] - 100.0) < 1e-6)

  # the band must keep running on frames where radar has no lead -- that is the whole reason the
  # model range is plumbed through at all
  hooks.far_lead_candidates(SM11(x=99.0 + fl.MODEL_RANGE_OFFSET, present=False, dRel=0.0), 30.0, 0.0)
  check("band still fed on a frame where radar reports no lead",
        abs(hooks._far_lead.band.d[-1] - 99.0) < 1e-6)

  # prob must travel with the range: without it the band is ungated and acquisition transients
  # differentiate into phantom closing (the 2026-09-22 bug).
  check("hook 11 passes leadsV3[0].prob, not just the range",
        "leads_v3[0].prob" in (GRT / "hooks.py").read_text())
  hooks._far_lead = fl.FarLeadPreBrake()
  for _ in range(20):
    hooks.far_lead_candidates(SM11(x=120.0 + fl.MODEL_RANGE_OFFSET, prob=0.01), 30.0, 0.0)
  check("a lead the model is not confident in STILL reaches the band (samples every frame, 09-24)",
        len(hooks._far_lead.band.d) == 20 and not hooks._far_lead.band.confident)

  # empty leadsV3 must not raise into the planner, and must not fabricate a sample
  n = len(hooks._far_lead.band.d)
  out = hooks.far_lead_candidates(SM11(x=None), 30.0, 0.0)
  check("empty leadsV3 -> no candidate, no exception, no invented sample",
        out == [] and len(hooks._far_lead.band.d) == n)

  check("hook 11 reads leadsV3 and converts it", "leads_v3[0].x[0]" in (GRT / "hooks.py").read_text())
  hooks._far_lead = None


def main():
  test_hook11_wiring()
  vc = settle(SM(hz="stop", hzd=30.))
  check("hook1 lowers v_cruise when a hazard is ahead", vc < 30.)
  check("hook2 inert while param OFF (default)", hooks.extra_accel_candidates(15.) == [])

  FakeParams.vals["SmartCruiseControlMapHazardAccel"] = True
  hooks._hazard_accel_enabled = None
  settle(SM(hz="stop", hzd=30.))
  cands = hooks.extra_accel_candidates(15.)
  check("hook2 emits a candidate when enabled and hazard active", len(cands) == 1)
  a = cands[0][0] if cands else None
  check("candidate accel within [-1.5, -0.3]", a is not None and -1.5 <= a <= -0.3)

  stock = [(-0.5, "mpc", False), (A_CRUISE_MIN, "cruise", False)]
  check("min() with candidate is never weaker than stock",
        min(x[0] for x in stock + cands) <= min(x[0] for x in stock))

  settle(SM())
  check("clear road -> no candidate even when param ON", hooks.extra_accel_candidates(15.) == [])

  settle(SM(hz="stop", hzd=30., l1=10.))
  check("lead present -> no candidate (lead keeps authority)",
        hooks.extra_accel_candidates(15.) == [])

  FakeParams.vals.pop("SmartCruiseControlMapHazardAccel")
  hooks._hazard_accel_enabled = None
  check("unregistered param degrades to OFF instead of raising",
        hooks.extra_accel_candidates(15.) == [])

  check("controller exception is contained; v_cruise passes through",
        hooks.limit_v_cruise(None, 42., 15., True, False, 0.) == 42.)

  # REGRESSION: a device running prebuilt binaries has NOT compiled grt_params_keys.inc, so
  # every fork param raises UnknownKeyName. The controller must then be unbuildable WITHOUT
  # taking plannerd down. This bug shipped once and was caught on the car - keep it covered.
  saved = dict(FakeParams.vals)
  FakeParams.vals.clear()                      # every key now raises
  hooks._scc = None
  hooks._scc_broken = False
  hooks._hazard_accel_enabled = None
  check("all params raise -> limit_v_cruise is a no-op, does NOT raise",
        hooks.limit_v_cruise(SM(hz="stop", hzd=30.), 30., 15., True, False, 0.) == 30.)
  check("all params raise -> extra_accel_candidates returns []",
        hooks.extra_accel_candidates(15.) == [])
  # With get_bool_safe in place the controller still CONSTRUCTS; it just reports disabled.
  # That is the desired outcome - degrade to "feature off", not "no controller".
  check("controller still constructs, reporting feature DISABLED",
        hooks._scc is not None and hooks._scc.enabled is False)
  FakeParams.vals.update(saved)

  # Separately: if construction genuinely fails, it must latch and never retry.
  import openpilot.grt.scc_map as _sm
  orig = _sm.SmartCruiseControlMap
  _sm.SmartCruiseControlMap = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
  hooks._scc = None
  hooks._scc_broken = False
  first = hooks.limit_v_cruise(SM(), 31., 15., True, False, 0.)
  check("hard construction failure -> no-op, no raise", first == 31.)
  check("hard construction failure is latched (not retried every frame)",
        hooks._scc_broken is True)
  _sm.SmartCruiseControlMap = orig
  hooks._scc = None
  hooks._scc_broken = False

  # File-based fallback: on a prebuilt branch the params are unknown, so a plain file under
  # GRT_CONFIG_DIR is the only way to enable the feature. Verify both polarities.
  import tempfile, os
  _reg = _load("openpilot.grt.registry", str(GRT / "registry.py"))
  get_bool_safe = scc.get_bool_safe
  FakeParams.vals.clear()                      # force the Params path to fail
  with tempfile.TemporaryDirectory() as d:
    _reg.GRT_CONFIG_DIR = d
    check("file fallback: absent file -> False", get_bool_safe(FakeParams(), "SmartCruiseControlMap") is False)
    with open(os.path.join(d, "SmartCruiseControlMap"), "w") as f:
      f.write("1\n")
    check("file fallback: '1' -> True", get_bool_safe(FakeParams(), "SmartCruiseControlMap") is True)
    with open(os.path.join(d, "SmartCruiseControlMap"), "w") as f:
      f.write("0\n")
    check("file fallback: '0' -> False", get_bool_safe(FakeParams(), "SmartCruiseControlMap") is False)
  FakeParams.vals.update(saved)

  test_front_run()
  test_severity_recorder()
  test_danger_integration()
  test_hook11_pedal_outcomes()

  test_hook3()

  print(f"\n{sum(results)}/{len(results)} passed")
  return 0 if all(results) else 1


if __name__ == "__main__":
  sys.exit(main())
