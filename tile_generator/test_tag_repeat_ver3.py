#!/usr/bin/env python3
"""Fixtures for generate_tiles_ver3.py's tag-repeat T-junction reject.

Both real nodes are from the SA extract and were verified against the PBF:
  n36316730   -33.8306696, 20.0808104  real T, detector INVERTS the stem onto R62
  n5999476430 -34.0309952, 20.4399907  N2 dual-carriageway split (legs 8.6 deg apart)
"""
import importlib.util

spec = importlib.util.spec_from_file_location("g", "generate_tiles_ver3.py")
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)

# way_records layout: (refs, highway, name, ref, oneway, official_ref)
def W(refs, hw, name="", ref="", oneway=False, oref=""):
    return (tuple(refs), hw, name, ref, oneway, oref)

CASES = {
  "n36316730 real T (stem inverted onto R62)": (
    {36316730: "R62"},
    {643899908:  W([36316730, 1], "secondary", ref="R60"),
     643899909:  W([36316730, 2], "primary",   ref="R62"),
     1068208771: W([3, 36316730], "primary",   ref="R60")},
    "keep"),
  "n5999476430 N2 carriageway split": (
    {5999476430: "N2"},
    {195445356: W([1, 5999476430], "trunk", ref="N2"),
     636180741: W([5999476430, 2], "trunk", ref="N2", oneway=True, oref="NR2/4"),
     649706189: W([3, 5999476430], "trunk", ref="N2", oneway=True, oref="NR2/4")},
    "reject"),
  "fork N2 -> N2 + R44 (different branch ref)": (
    {10: "R44"},
    {1: W([1, 10], "trunk", ref="N2"),
     2: W([10, 2], "trunk", ref="N2"),
     3: W([10, 3], "primary", ref="R44")},
    "keep"),
  "genuine T, name continues round the corner": (
    {20: "Church St"},
    {1: W([1, 20], "residential", name="Church St"),
     2: W([20, 2], "residential", name="Church St"),
     3: W([20, 3], "residential", name="Church St")},
    "reject"),
  "closed way visiting the node twice counts ONCE": (
    {30: "Loop Rd"},
    {1: W([30, 5, 6, 30], "residential", ref="R9"),   # same way, node twice
     2: W([30, 7], "residential", ref="R9")},
    "keep"),
}

# ---------------------------------------------------------------------------------------
# Loop-junction exclusion. The Garden Route clip contains ONLY junction=roundabout, so the
# circular / mini_roundabout / jughandle paths would otherwise ship untested. South Africa
# has 85 circular ways (1,141 nodes) and 3 way-tagged mini_roundabouts.
from types import SimpleNamespace as _NS

_loop_fails = []
for val, should_exclude in (("roundabout", True), ("circular", True),
                            ("mini_roundabout", True), ("jughandle", True),
                            (None, False), ("filter", False), ("yes", False)):
    tags = {"highway": "primary"}
    if val is not None:
        tags["junction"] = val
    w = _NS(id=1, tags=tags, nodes=[_NS(ref=11), _NS(ref=12), _NS(ref=13)])
    sc = g._JunctionScanner()
    sc.way(w)
    got = {11, 12, 13} <= sc.roundabout_nodes
    tag = "excluded" if got else "kept"
    ok = got == should_exclude
    if not ok:
        _loop_fails.append(val)
    print(f"  {'PASS' if ok else '**FAIL**':9s} junction={str(val):<16} -> {tag}")

# a node on a loop carriageway must never survive T-junction detection
T = 1
key = {"A": 0, "B": 1}
entries = [(0 << 1) | T, (1 << 1) | T, (0 << 1) | T]
without = g._detect_t_junctions({99: entries}, key, set())
withrb = g._detect_t_junctions({99: entries}, key, set(), {99})
print(f"  {'PASS' if 99 in without and 99 not in withrb else '**FAIL**':9s} "
      f"loop-junction node excluded from _detect_t_junctions "
      f"(without={99 in without}, with={99 in withrb})")
if not (99 in without and 99 not in withrb):
    _loop_fails.append("detector")

assert not _loop_fails, f"loop-junction failures: {_loop_fails}"
print()

fails = []
print(f"{'case':52s} {'want':7s} {'got':7s} why")
print("-" * 118)
for label, (stems, wr, want) in CASES.items():
    kept, rej = g._reject_t_junctions_by_tag_repeat(dict(stems), wr)
    got = "reject" if rej else "keep"
    why = ""
    if rej:
        nid, (f, v, n) = next(iter(rej.items()))
        why = f"node {nid}: {f}={v!r} on {n} ways"
    ok = got == want
    if not ok:
        fails.append(label)
    print(f"{label:52s} {want:7s} {got:7s} {'' if ok else '**MISMATCH** '}{why}")

# empty input must be a no-op, not a crash
k, r = g._reject_t_junctions_by_tag_repeat({}, {})
assert k == {} and r == {}, "empty input should no-op"
print("\nempty-input no-op: OK")

print("\n" + ("ALL PASS" if not fails else f"FAILURES: {fails}"))
raise SystemExit(1 if fails else 0)
