#!/usr/bin/env python3
"""
parity_check_ver4.py — verification for generate_tiles_ver4.py.

Copy of parity_check_ver2.py with the ver4 island exception. ver4 keeps κ at
island / carriageway-split nodes (a two-way way meeting an inbound and an
outbound one-way way on the same side — see generate_tiles_ver4.
_island_split_nodes). Those nodes have exactly 3 memberships, so gate 1a
exempts them. The island set is recomputed from the PBF with the generator's
own function, so gate and generator cannot drift apart on the definition.

  1c — HARD GATE (new): no tile node matched to an island-split node may carry
       the `T-Junction` hazard.

--- original ver2 description ---
parity_check_ver2.py — Phase 2 verification for generate_tiles_ver2.py.

`generate_tiles_ver2.py` excludes OSM nodes referenced by >=3 distinct
drivable ways from the curvature (kappa) calculation: those nodes are written
to the tile with stored curvature == 0.0. The tile records no exclusion flag
(Decision 4 — frozen schema), so this script reads the SOURCE PBF to recover
which nodes are >=3-way junction nodes.

Two checks of different strength:

  1a — HARD GATE (exact, no tolerance): for every tile node, find its nearest
       PBF node (<=2 m). If that PBF node is referenced by >=3 distinct
       drivable ways, the tile node's stored curvature MUST be exactly 0.0.
       Any violation -> exit 1.

  1b — BEST-EFFORT (sampled, NOT a gate): sample ~5 tiles; per way, build the
       filtered position list (drop >=3-way nodes), recompute kappa with the
       per-highway sigma, compare to stored kappa at non-excluded nodes.
       Reports max diff + count over 1e-6. Never fails the build.

Tile node coords are stored np.float32 (~0.1-0.2 m truncation vs the PBF's
float64). Exact PBF<->tile coord matching therefore fails; the match is
nearest-PBF-node-within-2 m via a coarse bucket grid.

Args: [tile_dir] [pbf_path]
Exit 0 iff hard gates 1a and 1c have zero violations.
"""

import math
import os
import sys
import tempfile
import time

_REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import capnp  # pycapnp
import osmium
from mapd_sim import Position, get_curvatures, get_average_curvatures
import generate_tiles_ver4 as gt4

# Must match generate_tiles_ver2.py constants verbatim.
CURVATURE_NOISE_FLOOR = 1e-6
DROP_PER_END          = 2
LOOSE_TOL             = 1e-6   # 1b reporting threshold (NOT a gate)
MATCH_TOL_M           = 2.0    # PBF<->tile nearest-node tolerance
WAY_COUNT_THRESHOLD   = 3      # >=3 distinct drivable ways -> excluded from kappa
N_SAMPLE_TILES        = 5

# Per-highway sigma table — mirrors generate_tiles_ver2.py:_sigma_for_highway().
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


# Inline schema — verbatim mirror of generate_tiles.py:_SCHEMA / parity_check.py.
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
    out = []
    for root, _dirs, files in os.walk(tile_dir):
        for f in files:
            if f.startswith('.'):
                continue
            out.append(os.path.join(root, f))
    return sorted(out)


def _read_tile(path, schema):
    with open(path, 'rb') as f:
        data = f.read()
    msg = schema.Offline.from_bytes_packed(data, traversal_limit_in_words=2**32)
    return data, msg


# ── PBF pass: node coords + distinct drivable-way count per node ─────────────
class _PbfScanner(osmium.SimpleHandler):
    """Single pass over the PBF.

    node()  -> record (lat, lon) per node id.
    way()   -> count distinct drivable ways per node id, mirroring
               generate_tiles_ver2.py:_JunctionScanner.way() exactly:
               filter on _DRIVABLE BEFORE counting, and use a per-way()-call
               fresh `_seen_refs` set so a loop way's repeated start node
               counts as one way, not two.
    """

    def __init__(self):
        super().__init__()
        self.node_coord = {}        # node_id -> (lat, lon)  float64
        self.node_way_count = {}    # node_id -> # distinct drivable ways

    def node(self, n):
        if n.location.valid():
            self.node_coord[n.id] = (n.location.lat, n.location.lon)

    def way(self, w):
        hw = w.tags.get('highway') or ''
        if hw not in _DRIVABLE:
            return
        if len(w.nodes) < 2:
            return
        # ver2: fresh local set per way() call — never instance-level.
        _seen_refs = set()
        wc = self.node_way_count
        for nd in w.nodes:
            ref = nd.ref
            if ref not in _seen_refs:
                _seen_refs.add(ref)
                wc[ref] = wc.get(ref, 0) + 1


# ── Coarse bucket grid for nearest-PBF-node lookup ───────────────────────────
_BUCKET_DEG = 1e-4   # ~11 m at the equator; 3x3 search ~= 33 m window


def _bucket_key(lat, lon):
    return (int(math.floor(lat / _BUCKET_DEG)),
            int(math.floor(lon / _BUCKET_DEG)))


def _build_grid(node_coord):
    grid = {}
    for nid, (lat, lon) in node_coord.items():
        grid.setdefault(_bucket_key(lat, lon), []).append((nid, lat, lon))
    return grid


def _flat_dist_m(lat1, lon1, lat2, lon2):
    cos_lat = math.cos(math.radians(lat1))
    dy = (lat2 - lat1) * 111320.0
    dx = (lon2 - lon1) * 111320.0 * cos_lat
    return math.sqrt(dx * dx + dy * dy)


def _nearest_pbf_node(lat, lon, grid):
    """Return (node_id, dist_m) of the nearest PBF node, or (None, inf)."""
    bk = _bucket_key(lat, lon)
    best_id = None
    best_d = float('inf')
    for di in (-1, 0, 1):
        for dj in (-1, 0, 1):
            for (nid, plat, plon) in grid.get((bk[0] + di, bk[1] + dj), ()):
                d = _flat_dist_m(lat, lon, plat, plon)
                if d < best_d:
                    best_d = d
                    best_id = nid
    return best_id, best_d


def main():
    tile_dir = sys.argv[1] if len(sys.argv) >= 2 else '/tmp/offline_ver2'
    pbf_path = sys.argv[2] if len(sys.argv) >= 3 else '/tmp/garden-route.osm.pbf'

    if not os.path.isdir(tile_dir):
        print(f"ERROR: tile dir not found: {tile_dir}", file=sys.stderr)
        sys.exit(2)
    if not os.path.isfile(pbf_path):
        print(f"ERROR: PBF not found: {pbf_path}", file=sys.stderr)
        sys.exit(2)

    schema = _load_offline_schema()
    tile_files = _list_tile_files(tile_dir)
    if not tile_files:
        print(f"ERROR: no tile files under {tile_dir}", file=sys.stderr)
        sys.exit(2)

    print(f"parity_check_ver4.py")
    print(f"  tile dir : {tile_dir}  ({len(tile_files)} tile files)")
    print(f"  pbf      : {pbf_path}")
    print(f"  match tol: nearest PBF node within {MATCH_TOL_M:g} m "
          f"(bucket grid {_BUCKET_DEG:g} deg)")
    print()

    t0 = time.time()

    # ── PBF pass ────────────────────────────────────────────────────────────
    print("Reading PBF (node coords + distinct drivable-way counts) ...")
    scanner = _PbfScanner()
    scanner.apply_file(pbf_path, locations=False)
    n_pbf_nodes = len(scanner.node_coord)
    excluded_ids = {nid for nid, c in scanner.node_way_count.items()
                    if c >= WAY_COUNT_THRESHOLD}
    print(f"  PBF nodes with coords      : {n_pbf_nodes:,}")
    print(f"  PBF nodes in a drivable way: {len(scanner.node_way_count):,}")
    print(f"  >=3-distinct-way nodes     : {len(excluded_ids):,}")

    # ver4: island-split nodes, from the generator's own definition.
    print("Recomputing ver4 island-split nodes (generator passes 1 + 1.5) ...")
    _col = gt4._NodeCollector()
    _col.apply_file(pbf_path)
    _node_arr = _col.build_array()
    del _col
    _sc = gt4._JunctionScanner()
    _sc.apply_file(pbf_path)
    island_ids = gt4._island_split_nodes(_sc.junction_info, _sc.way_records,
                                         _sc.endpoint_adj, _node_arr,
                                         _sc.link_nodes, _sc.roundabout_nodes)
    del _sc, _node_arr
    n_island_not3 = sum(1 for nid in island_ids
                        if scanner.node_way_count.get(nid, 0) != WAY_COUNT_THRESHOLD)
    print(f"  island-split nodes         : {len(island_ids):,} "
          f"({n_island_not3} not exactly 3-way — must be 0)")
    grid = _build_grid(scanner.node_coord)
    print(f"  bucket grid cells          : {len(grid):,}")
    print()

    # ── Check 1a — HARD GATE ────────────────────────────────────────────────
    print("─" * 72)
    print("1a — HARD GATE: every >=3-way node must have stored kappa == 0.0")
    print("─" * 72)
    n_tile_nodes      = 0
    n_matched_2m      = 0
    n_matched_over_2m = 0
    n_unmatched       = 0
    n_checked_3way    = 0   # tile nodes matched to a >=3-way PBF node
    violations        = []
    n_island_seen     = 0   # ver4: tile nodes matched to an island-split node
    n_island_kappa    = 0   # ...of which carry κ > 0 (expected, not a gate)
    island_tj         = []  # ver4 gate 1c violations

    for path in tile_files:
        _data, msg = _read_tile(path, schema)
        tile_label = os.path.relpath(path, tile_dir)
        for wi, way in enumerate(msg.ways):
            for ni, nd in enumerate(way.nodes):
                lat = float(nd.latitude)
                lon = float(nd.longitude)
                kappa = float(nd.curvature)
                n_tile_nodes += 1
                nid, dist = _nearest_pbf_node(lat, lon, grid)
                if nid is None:
                    n_unmatched += 1
                    continue
                if dist > MATCH_TOL_M:
                    n_matched_over_2m += 1
                    continue
                n_matched_2m += 1
                if nid in island_ids:
                    n_island_seen += 1
                    if kappa > 0.0:
                        n_island_kappa += 1
                    if nd.hazard == 'T-Junction':
                        island_tj.append(
                            f"  {tile_label} way#{wi} node{ni}: PBF n{nid} is an "
                            f"island-split node but carries T-Junction "
                            f"[match dist={dist:.3f} m]")
                    continue
                if nid in excluded_ids:
                    n_checked_3way += 1
                    if kappa != 0.0:
                        violations.append(
                            f"  {tile_label} way#{wi} node{ni}: PBF n{nid} "
                            f"(way_count={scanner.node_way_count[nid]}) "
                            f"is >=3-way but stored kappa={kappa!r} != 0.0 "
                            f"[match dist={dist:.3f} m]"
                        )

    print(f"  tile nodes scanned         : {n_tile_nodes:,}")
    print(f"  matched <= {MATCH_TOL_M:g} m            : {n_matched_2m:,}")
    print(f"  matched but > {MATCH_TOL_M:g} m         : {n_matched_over_2m:,}")
    print(f"  unmatched (no PBF node)    : {n_unmatched:,}")
    print(f"  >=3-way nodes checked      : {n_checked_3way:,}")
    print(f"  violations                 : {len(violations)}")
    if violations:
        print()
        print("  FIRST VIOLATIONS (up to 30):")
        for v in violations[:30]:
            print(v)
    gate_pass = (len(violations) == 0) and n_island_not3 == 0
    print(f"  island-split tile nodes    : {n_island_seen:,} exempt from 1a "
          f"({n_island_kappa:,} carry kappa > 0)")
    print()
    print(f"  1a RESULT: {'PASS' if gate_pass else 'FAIL'}")
    print()

    # ── Check 1c — HARD GATE (ver4): no T-Junction at an island-split node ──
    print("─" * 72)
    print("1c — HARD GATE: no island-split node carries the T-Junction hazard")
    print("─" * 72)
    gate_1c = (len(island_tj) == 0)
    print(f"  violations                 : {len(island_tj)}")
    for v in island_tj[:30]:
        print(v)
    print(f"  1c RESULT: {'PASS' if gate_1c else 'FAIL'}")
    print()

    # ── Check 1b — BEST-EFFORT sampled kappa-parity (NOT a gate) ────────────
    print("─" * 72)
    print("1b — BEST-EFFORT: sampled kappa-parity on non-excluded nodes")
    print("     (recompute path inherits PBF<->tile match noise; NOT a gate)")
    print("─" * 72)

    if len(tile_files) <= N_SAMPLE_TILES:
        sample = tile_files
    else:
        step = len(tile_files) / float(N_SAMPLE_TILES)
        sample = [tile_files[int(i * step)] for i in range(N_SAMPLE_TILES)]
    print(f"  sampling {len(sample)} tile(s):")
    for p in sample:
        print(f"    {os.path.relpath(p, tile_dir)}")

    b_max_diff      = 0.0
    b_over_loose    = 0
    b_ways          = 0
    b_compared      = 0
    b_short_ways    = 0

    for path in sample:
        _data, msg = _read_tile(path, schema)
        for way in msg.ways:
            nodes = list(way.nodes)
            n = len(nodes)
            highway = (way.highway or '').strip() if hasattr(way, 'highway') else ''
            sigma = _sigma_for_highway(highway)
            b_ways += 1

            # Per tile node: stored (lat, lon, kappa) + nearest-PBF way_count.
            stored = []
            for nd in nodes:
                lat = float(nd.latitude)
                lon = float(nd.longitude)
                kp = float(nd.curvature)
                nid, dist = _nearest_pbf_node(lat, lon, grid)
                if nid is not None and dist <= MATCH_TOL_M:
                    wc = scanner.node_way_count.get(nid, 0)
                else:
                    wc = 0   # unmatched -> treat as non-excluded
                stored.append((lat, lon, kp, wc))

            # Filtered position list = non-(>=3-way) nodes only.
            filtered = [(i, s) for i, s in enumerate(stored)
                        if s[3] < WAY_COUNT_THRESHOLD]
            if len(filtered) < 2 * DROP_PER_END + 1:
                b_short_ways += 1
                continue
            filtered_to_orig = [i for (i, _s) in filtered]
            positions = [Position(lat=s[0], lon=s[1]) for (_i, s) in filtered]
            curvs = get_curvatures(positions, sigma=sigma)
            curvs = get_average_curvatures(curvs)

            recomputed = {}
            for c in curvs:
                fidx = int(c["orig_idx"])
                real_idx = filtered_to_orig[fidx]
                recomputed[real_idx] = float(c["curvature"])

            for i, (lat, lon, stored_k, wc) in enumerate(stored):
                if wc >= WAY_COUNT_THRESHOLD:
                    continue   # excluded — 1a covers these
                rec_k = recomputed.get(i)
                if rec_k is None:
                    # not in surviving set -> stored should be 0; skip detailed
                    continue
                exp_k = rec_k if rec_k > CURVATURE_NOISE_FLOOR else 0.0
                diff = abs(stored_k - exp_k)
                b_compared += 1
                if diff > b_max_diff:
                    b_max_diff = diff
                if diff > LOOSE_TOL:
                    b_over_loose += 1

    print(f"  ways processed             : {b_ways}")
    print(f"  ways too short for kappa   : {b_short_ways}")
    print(f"  non-excluded nodes compared: {b_compared:,}")
    print(f"  max |stored - recomputed|  : {b_max_diff:.3e}")
    print(f"  count over loose {LOOSE_TOL:g}    : {b_over_loose:,}")
    print(f"  (1b is informational only — does NOT affect exit code)")
    print()

    dt = time.time() - t0
    print("─" * 72)
    print(f"elapsed: {dt:.2f}s")
    print(f"OVERALL: hard gate 1a = {'PASS' if gate_pass else 'FAIL'}, "
          f"1c = {'PASS' if gate_1c else 'FAIL'}")
    ok = gate_pass and gate_1c
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == '__main__':
    main()
