#!/usr/bin/env python3
"""
parity_check.py — Phase 1.5 gating dry-run for plan
`/home/pi5-ubuntu/.claude/plans/precompute-node-curvature.md`.

Reads the offline tiles produced by Phase 1's generate_tiles.py for a small
test PBF, then for every way independently recomputes per-node curvature κ
with mapd_sim.get_curvatures(positions, sigma=10.0) + get_average_curvatures
and asserts the stored κ matches the recomputed κ within 1e-12 at all
interior nodes (original index 2 ≤ i ≤ N-3), and is exactly 0.0 at boundary
nodes (i < 2 or i > N-3).

Special case: if the recomputed κ is below CURVATURE_NOISE_FLOOR (1e-6) — the
noise floor Phase 1 applies before writing — the stored κ must be exactly
0.0 (not the recomputed value).

Exit 0 only on full pass; non-zero on any failure.
"""

import os
import sys
import tempfile
import time

# Make sure we can import mapd_sim from this repo regardless of cwd.
_REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import capnp  # pycapnp
from mapd_sim import Position, get_curvatures, get_average_curvatures

# Must match Phase 1's generate_tiles.py constants verbatim.
CURVATURE_NOISE_FLOOR = 1e-6
DROP_PER_END          = 2
TOLERANCE             = 1e-12

# Per-highway σ table — mirrors generate_tiles.py:_sigma_for_highway().
# Both scripts read this table the same way to keep parity strict at 1e-12.
_SIGMA_LOW       = 15.0
_SIGMA_HIGH      = 30.0
_SIGMA_FALLBACK  = _SIGMA_LOW

_HIGHWAY_SIGMA_LOW = {'residential', 'unclassified'}
_DRIVABLE = {
    'motorway', 'motorway_link',
    'trunk', 'trunk_link',
    'primary', 'primary_link',
    'secondary', 'secondary_link',
    'tertiary', 'tertiary_link',
    'unclassified', 'residential',
    'living_street', 'road',
}


def _sigma_for_highway(tag):
    if tag in _HIGHWAY_SIGMA_LOW:
        return _SIGMA_LOW
    if tag in _DRIVABLE:
        return _SIGMA_HIGH
    return _SIGMA_FALLBACK

# Phase 1's generate_tiles.py loads a Go-annotation-stripped inline schema
# (the on-disk mapd_source/cereal/offline/offline.capnp pulls `/go.capnp` which
# pycapnp can't import). We mirror that inline schema here verbatim so this
# script doesn't depend on anything in generate_tiles.py's process state.
# Source of truth: generate_tiles.py:58–93 (file ID @0xda3a0d9284ca402f).
_SCHEMA_TEXT = """
@0xda3a0d9284ca402f;

struct Way {
  name             @0  :Text;
  ref              @1  :Text;
  maxSpeed         @2  :Float64;
  minLat           @3  :Float64;
  minLon           @4  :Float64;
  maxLat           @5  :Float64;
  maxLon           @6  :Float64;
  nodes            @7  :List(Coordinates);
  lanes            @8  :UInt8;
  advisorySpeed    @9  :Float64;
  hazard           @10 :Text;
  oneWay           @11 :Bool;
  maxSpeedForward  @12 :Float64;
  maxSpeedBackward @13 :Float64;
  highway          @14 :Text;
}

struct Coordinates {
  latitude  @0 :Float64;
  longitude @1 :Float64;
  hazard    @2 :Text;
  curvature @3 :Float64;
}

struct Offline {
  minLat  @0 :Float64;
  minLon  @1 :Float64;
  maxLat  @2 :Float64;
  maxLon  @3 :Float64;
  ways    @4 :List(Way);
  overlap @5 :Float64;
}
"""


def _load_offline_schema():
    with tempfile.NamedTemporaryFile(
        mode='w', suffix='.capnp', delete=False, encoding='utf-8'
    ) as tf:
        tf.write(_SCHEMA_TEXT)
        path = tf.name
    try:
        return capnp.load(path)
    finally:
        os.unlink(path)


def _list_tile_files(tile_dir):
    """Return every tile file under tile_dir (recursive). mapd lays tiles into
    a 2°-grouped subdir tree; we accept any file under tile_dir that's not a
    directory or hidden."""
    out = []
    for root, dirs, files in os.walk(tile_dir):
        for f in files:
            if f.startswith('.'):
                continue
            out.append(os.path.join(root, f))
    return sorted(out)


def _read_tile(path, schema):
    """Open a tile and return (file_handle, Offline message).

    NOTE: pycapnp lazily reads from the file descriptor on attribute access,
    so the caller MUST keep the file handle alive until iteration is done.
    Returning the handle keeps it in scope at the caller; closing happens
    after the message is fully consumed."""
    fh = open(path, 'rb')
    # Tiles are written with msg.write_packed() in generate_tiles.py
    # _write_tiles(); read with read_packed(). traversal_limit lifted from
    # the 64 MB default since tiles can be larger after dense way data.
    msg = schema.Offline.read_packed(
        fh, traversal_limit_in_words=2**32
    )
    return fh, msg


def check_way(way, way_idx_in_tile, tile_path):
    """Run parity for a single way. Returns (n_nodes, n_pop_stored,
    n_asserted, max_diff_observed, failures_list, sigma_used)."""
    nodes = list(way.nodes)
    n = len(nodes)

    # Pull stored (lat, lon, hazard, curvature) per node off the tile.
    stored = []
    for nd in nodes:
        stored.append(
            (float(nd.latitude), float(nd.longitude),
             str(nd.hazard), float(nd.curvature))
        )

    # σ for this way comes from its stored highway tag (Way.highway @14).
    # generate_tiles writes the tag verbatim from OSM; we mirror its lookup.
    highway = (way.highway or '').strip() if hasattr(way, 'highway') else ''
    sigma   = _sigma_for_highway(highway)

    way_id = None
    # Way struct has no id @ Phase 0 schema — generate_tiles uses no `id` field
    # on Way. Use (way_idx_in_tile, ref_or_name) as a synthetic identifier
    # for reporting.
    ref  = (way.ref  or '').strip() if hasattr(way, 'ref')  else ''
    name = (way.name or '').strip() if hasattr(way, 'name') else ''
    way_id = f"way#{way_idx_in_tile} ({ref or name or '<unnamed>'}, hw={highway!r}, σ={sigma:.0f})"

    failures = []
    max_diff = 0.0
    n_asserted = 0
    n_pop_stored = sum(1 for s in stored if s[3] != 0.0)

    if n < 2 * DROP_PER_END + 1:
        # Phase 1: ways with <5 nodes emit κ=0 for ALL nodes. Verify that.
        for i, (lat, lon, _h, k) in enumerate(stored):
            if k != 0.0:
                failures.append(
                    f"  {way_id} node {i}: short way (n={n}<5) should have κ=0,"
                    f" stored={k!r}"
                )
        return n, n_pop_stored, 0, 0.0, failures, sigma

    # Recompute κ from this way's (lat, lon) only — strict per-way scoping.
    positions = [Position(lat=s[0], lon=s[1]) for s in stored]
    curvs     = get_curvatures(positions, sigma=sigma)
    curvs     = get_average_curvatures(curvs)

    # Length check intentionally omitted: when get_curvatures returns < 3
    # entries (typically because chord-filter dropped some on short ways),
    # get_average_curvatures short-circuits (mapd_sim.py:218 "if len < 3:
    # return curvatures") and the un-averaged result passes through. That
    # means the final length can legitimately exceed n - 4. The per-node
    # `surviving` orig_idx mapping below is the real correctness check.

    # Build a recomputed map keyed by the *surviving* original-position
    # index that each output entry carries on entry["orig_idx"]. This is
    # the Bug B fix: chord-filter drops in get_curvatures used to silently
    # shift κ onto the wrong node when the script keyed by `i + DROP_PER_END`.
    recomputed = {}
    for c in curvs:
        orig_idx = int(c["orig_idx"])
        recomputed[orig_idx] = float(c["curvature"])

    # A node is "expected to carry κ" iff its orig_idx survived to the final
    # averaged output. All other nodes (the natural 2-per-end drop, plus any
    # chord-filtered interior nodes) must have stored κ == 0.
    surviving = set(recomputed.keys())

    for i in range(n):
        stored_k = stored[i][3]
        n_asserted += 1

        if i not in surviving:
            # Either boundary (i<2 or i>n-3) or chord-filtered interior:
            # stored κ must be exactly 0.0.
            if stored_k != 0.0:
                failures.append(
                    f"  {way_id} node {i}/{n-1}: not in surviving set"
                    f" (boundary or chord-filtered), expected stored=0.0,"
                    f" got {stored_k!r}"
                )
            continue

        rec_k = recomputed[i]

        if rec_k <= CURVATURE_NOISE_FLOOR:
            # Phase 1's noise-floor rule: drop below 1e-6 → emit 0.
            if stored_k != 0.0:
                failures.append(
                    f"  {way_id} node {i}/{n-1}: recomputed κ={rec_k:.3e} below"
                    f" noise floor 1e-6, expected stored=0.0, got {stored_k!r}"
                )
        else:
            diff = abs(stored_k - rec_k)
            if diff > max_diff:
                max_diff = diff
            if diff > TOLERANCE:
                failures.append(
                    f"  {way_id} node {i}/{n-1}: |stored-recomputed|={diff:.3e}"
                    f" > 1e-12 (stored={stored_k!r}, recomputed={rec_k!r})"
                )

    return n, n_pop_stored, n_asserted, max_diff, failures, sigma


def main():
    # Args: [tile_dir]
    tile_dir = sys.argv[1] if len(sys.argv) >= 2 else '/tmp/offline'

    if not os.path.isdir(tile_dir):
        print(f"ERROR: tile dir not found: {tile_dir}", file=sys.stderr)
        sys.exit(2)

    schema = _load_offline_schema()
    tile_files = _list_tile_files(tile_dir)
    if not tile_files:
        print(f"ERROR: no tile files under {tile_dir}", file=sys.stderr)
        sys.exit(2)

    print(f"parity_check.py — reading {len(tile_files)} tile(s) from {tile_dir}")
    print(f"  schema:   inline (mirrors generate_tiles.py)")
    print(f"  σ table:  residential/unclassified=15, others=30 (from way.highway)")
    print(f"  noise:    {CURVATURE_NOISE_FLOOR}")
    print(f"  tol:      {TOLERANCE}")
    print()

    t0 = time.time()

    total_ways      = 0
    total_nodes     = 0
    total_pop_stored= 0
    total_asserted  = 0
    total_failures  = 0
    overall_max_diff = 0.0
    failure_examples = []

    for path in tile_files:
        fh, msg = _read_tile(path, schema)
        try:
            tile_label = os.path.relpath(path, tile_dir)
            for wi, way in enumerate(msg.ways):
                n_nodes, n_pop, n_assert, max_diff, fails, sigma_used = check_way(
                    way, wi, tile_label
                )
                total_ways      += 1
                total_nodes     += n_nodes
                total_pop_stored += n_pop
                total_asserted  += n_assert
                total_failures  += len(fails)
                if max_diff > overall_max_diff:
                    overall_max_diff = max_diff
                status = 'PASS' if not fails else f'FAIL ({len(fails)})'
                print(
                    f"  [{tile_label}] way#{wi} n={n_nodes:>3} pop_stored={n_pop:>3}"
                    f" asserted={n_assert:>3} max_diff={max_diff:.3e}  {status}"
                )
                if fails:
                    failure_examples.extend(fails[:5])  # cap detail spam
        finally:
            fh.close()

    dt = time.time() - t0

    print()
    print("─" * 72)
    print("OVERALL SUMMARY")
    print(f"  tiles read:           {len(tile_files)}")
    print(f"  ways checked:         {total_ways}")
    print(f"  nodes seen:           {total_nodes}")
    print(f"  stored κ populated:   {total_pop_stored}")
    print(f"  assertions performed: {total_asserted}")
    print(f"  failures:             {total_failures}")
    print(f"  max |stored-recomp|:  {overall_max_diff:.3e}  (tolerance {TOLERANCE})")
    print(f"  elapsed:              {dt:.2f}s")

    if total_failures:
        print()
        print(f"FIRST FAILURES (capped, up to 5 per way):")
        for f in failure_examples[:50]:
            print(f)
        print()
        print("FAIL")
        sys.exit(1)

    print()
    print("PASS")
    sys.exit(0)


if __name__ == '__main__':
    main()
