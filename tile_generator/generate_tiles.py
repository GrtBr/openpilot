#!/usr/bin/env python3
"""
generate_tiles.py — Generate mapd offline tile files from an OSM PBF.

Run on any machine with 8 GB+ RAM.  Output tiles are byte-compatible with
the Go `mapd generate` command and can be rsync'd straight to comma4.

Usage:
    python generate_tiles.py [path_to.osm.pbf]

    If no path is supplied a file-picker dialog opens (requires tkinter).

Requirements:
    pip install osmium pycapnp numpy
"""

import collections
import math
import os
import sys
import tempfile
import time

def _check_deps():
    missing = []
    for pkg, pip_name in [('numpy', 'numpy'), ('osmium', 'osmium'), ('capnp', 'pycapnp')]:
        try:
            __import__(pkg)
        except ImportError:
            missing.append(pip_name)
    if missing:
        print("Missing required packages.  Install with:")
        print(f"    pip install {' '.join(missing)}")
        sys.exit(1)

_check_deps()

import numpy as np
import osmium
import capnp  # pycapnp

# ── Constants (must match mapd settings/const.go) ────────────────────────────

AREA_BOX  = 0.25   # tile size in degrees  (AREA_BOX_DEGREES)
GROUP_BOX = 2.0    # directory bucket size  (GROUP_AREA_BOX_DEGREES)
OVERLAP   = 0.01   # matches mapd CLI --overlap default

# Synthetic hazard string written into Coordinates.hazard for nodes that the
# T-junction detector classifies as the stem-side terminus of a T.  Mirrors the
# OSM-tag-style label `highway=T-Junction` requested by the operator; the
# runtime reads it verbatim via NodeHazardAtJunction.
_T_JUNCTION_HAZARD = 'T-Junction'

# ── Cap'n Proto schema ───────────────────────────────────────────────────────
# Identical to mapd_source/cereal/offline/offline.capnp but with the Go-
# specific annotations stripped (pycapnp doesn't understand them).

_SCHEMA = """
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


def _load_schema():
    """Write schema to a temp file and load it via pycapnp."""
    with tempfile.NamedTemporaryFile(mode='w', suffix='.capnp',
                                     delete=False, encoding='utf-8') as tf:
        tf.write(_SCHEMA)
        path = tf.name
    try:
        return capnp.load(path)
    finally:
        os.unlink(path)


# ── File picker ───────────────────────────────────────────────────────────────

def _get_pbf_path():
    if len(sys.argv) > 1 and os.path.isfile(sys.argv[1]):
        return sys.argv[1]
    try:
        import tkinter
        import tkinter.filedialog
        root = tkinter.Tk()
        root.withdraw()
        path = tkinter.filedialog.askopenfilename(
            title="Select OSM PBF file",
            filetypes=[("OSM PBF", "*.pbf *.osm.pbf"), ("All files", "*.*")],
        )
        root.destroy()
        if not path:
            sys.exit("No file selected.")
        return path
    except Exception:
        path = input("Path to .osm.pbf file: ").strip()
        if not os.path.isfile(path):
            sys.exit(f"File not found: {path}")
        return path


# ── OSM tag helpers ───────────────────────────────────────────────────────────

def _parse_maxspeed(s):
    """Convert OSM maxspeed string → m/s.  Matches Go ParseMaxSpeed exactly."""
    if not s:
        return 0.0
    parts = s.split(' ', 1)
    try:
        n = int(parts[0])
    except (ValueError, IndexError):
        return 0.0
    if len(parts) == 1:
        return 0.277778 * n          # bare number → km/h
    unit = parts[1]
    if unit in ('kph', 'km/h', 'kmh'):
        return 0.277778 * n
    if unit == 'mph':
        return 0.44704 * n
    if unit == 'knots':
        return 0.514444 * n
    return 0.0


def _extract_node_hazard(tags):
    """Return hazard string for an OSM node.  Matches Go extractNodeHazard."""
    hw = tags.get('highway') or ''
    if hw in ('stop', 'give_way', 'turning_circle', 'mini_roundabout'):
        return hw
    if (tags.get('junction') or '') == 'roundabout':
        return 'roundabout'
    if (tags.get('barrier') or '') == 'toll_booth':
        return 'toll_booth'
    rw = tags.get('railway') or ''
    if rw in ('level_crossing', 'railway_crossing'):
        return rw
    tc = tags.get('traffic_calming') or ''
    if tc and tc not in ('painted_island', 'surface', 'marking'):
        return 'traffic_calming'
    return ''


def _t_junction_road_key(tags):
    """Road identifier used to group connected ways during T-junction detection.

    Priority matches GrtTest.py: official_ref → ref → name → '_unnamed'.
    Two ways with the same key count as the same road (the through-road
    crossbar of a T); a way whose key is unique among the candidate node's
    connections is the stem.  '_unnamed' acts as a single shared bucket for
    all nameless ways, mirroring GrtTest.py's 'Unnamed Road' fallback.
    """
    return (tags.get('official_ref') or tags.get('ref')
            or tags.get('name') or '_unnamed')


# ── Pass 1: node collector ────────────────────────────────────────────────────

class _NodeCollector(osmium.SimpleHandler):
    """Collect every node's id/lat/lon plus hazard-tagged node ids."""

    def __init__(self):
        super().__init__()
        self._ids  = []
        self._lats = []
        self._lons = []
        self.tagged_nodes = {}   # node_id (int) → hazard string
        self.count = 0

    def node(self, n):
        self._ids.append(n.id)
        self._lats.append(n.location.lat)
        self._lons.append(n.location.lon)
        h = _extract_node_hazard(n.tags)
        if h:
            self.tagged_nodes[n.id] = h
        self.count += 1
        if self.count % 5_000_000 == 0:
            print(f"    nodes read: {self.count:,}", flush=True)

    def build_array(self):
        """Return a structured numpy array sorted by node id."""
        dtype = np.dtype([('id', np.int64), ('lat', np.float32), ('lon', np.float32)])
        arr = np.empty(len(self._ids), dtype=dtype)
        arr['id']  = self._ids
        arr['lat'] = self._lats
        arr['lon'] = self._lons
        order = np.argsort(arr['id'], kind='stable')
        # Free lists before returning the sorted array
        self._ids = self._lats = self._lons = None
        return arr[order]


# ── Drivable highway filter ──────────────────────────────────────────────────

# Only include drivable highway types — skipping footways, cycleways, tracks,
# steps, etc. cuts dense urban tiles from 100+ MB down to a few MB.
_DRIVABLE = {
    'motorway', 'motorway_link',
    'trunk', 'trunk_link',
    'primary', 'primary_link',
    'secondary', 'secondary_link',
    'tertiary', 'tertiary_link',
    'unclassified', 'residential',
    'living_street', 'road',
}

# Per-class Gaussian σ (metres) for the κ precompute pipeline.
# Residential/unclassified roads have sparser OSM nodes — σ=15 m suffices.
# Major high-speed roads (motorway/trunk/primary/secondary/tertiary family +
# living_street, road) are typically densely traced (~10 m node spacing) and
# carry OSM mapping noise that needs heavier smoothing — σ=30 m. The
# distinction must match parity_check.py's lookup; both scripts read this
# table the same way to keep Phase 1.5 parity strict (1e-12 tolerance).
_SIGMA_LOW       = 15.0
_SIGMA_HIGH      = 30.0
_SIGMA_FALLBACK  = _SIGMA_LOW   # for highways not in _DRIVABLE (shouldn't happen)

_HIGHWAY_SIGMA_LOW = {'residential', 'unclassified'}


def _sigma_for_highway(tag):
    """Return the Gaussian σ (m) to use for a way of OSM highway tag `tag`."""
    if tag in _HIGHWAY_SIGMA_LOW:
        return _SIGMA_LOW
    if tag in _DRIVABLE:
        return _SIGMA_HIGH
    return _SIGMA_FALLBACK

# ── Pass 1.5: T-junction scanner ────────────────────────────────────────────
#
# OSM has no `highway=T-Junction` tag; T-junctions are a geometric property of
# how drivable ways connect.  This pass scans every drivable way and records,
# for every node referenced by any drivable way, the (road_key, is_terminating)
# pairs that describe each membership.  After the scan the post-processor
# applies the GrtTest.py rule:
#
#   • 2 or 3 connected highway ways (i.e. 2 or 3 entries for the node)
#   • exactly 2 distinct road identifiers across those entries
#   • one identifier corresponds to a single way that *terminates* at the node
#     (the stem); the other identifier covers the remaining way(s) (the
#     through road / crossbar).
#
# Each entry is packed into a single Python int to keep memory reasonable on
# country-sized PBFs:
#   packed = (road_key_id << 1) | int(is_terminating)
# We never need more than ~20 way memberships per node in practice, so the
# 1-bit / 31-bit split is safe.

class _JunctionScanner(osmium.SimpleHandler):
    """Build node_id → list of packed (road_key_id, is_term) entries for every
    drivable-way membership.  Also collect the set of nodes touched by any
    `*_link` way (motorway_link, trunk_link, primary_link, secondary_link,
    tertiary_link) so the post-processor can reject ramp / slip-road shapes,
    which are geometrically T-like but never carry a yield obligation."""

    def __init__(self):
        super().__init__()
        self._key_id      = {}                              # road_key str → small int
        self.junction_info = collections.defaultdict(list)  # node_id → [packed int, ...]
        self.link_nodes   = set()                           # nodes touched by any *_link way
        self.n_ways       = 0

    def way(self, w):
        hw = w.tags.get('highway') or ''
        if hw not in _DRIVABLE:
            return
        if len(w.nodes) < 2:
            return
        rk  = _t_junction_road_key(w.tags)
        kid = self._key_id.get(rk)
        if kid is None:
            kid = len(self._key_id)
            self._key_id[rk] = kid

        is_link   = hw.endswith('_link')
        first_ref = w.nodes[0].ref
        last_ref  = w.nodes[-1].ref
        info      = self.junction_info
        links     = self.link_nodes
        for nd in w.nodes:
            ref     = nd.ref
            is_term = (ref == first_ref) or (ref == last_ref)
            info[ref].append((kid << 1) | int(is_term))
            if is_link:
                links.add(ref)

        self.n_ways += 1
        if self.n_ways % 500_000 == 0:
            print(f"    drivable ways scanned: {self.n_ways:,}", flush=True)


def _detect_t_junctions(junction_info, key_id_map, link_nodes):
    """Return dict: node_id → stem road_key string.

    Only nodes that satisfy the T-junction rule appear in the result.  Nodes
    touched by any `*_link` way are excluded up-front — slip-roads/ramps look
    geometrically like a T (link terminates against a through main road) but
    do not carry a yield obligation and should never trigger pre-braking.
    The stored road_key identifies the *stem* way (the unique terminating
    road).  Pass 2 uses this to tag T-Junction only on the stem-side way — the
    through-road segments that share the junction node stay un-tagged so a
    driver passing straight through the junction is not slowed.
    """
    id_to_key = {v: k for k, v in key_id_map.items()}
    out = {}
    for nid, entries in junction_info.items():
        if nid in link_nodes:
            continue
        n = len(entries)
        if n != 2 and n != 3:
            continue

        # Group packed entries by road_key_id; track total + terminating count
        # per group.  Two small dicts (cheap) avoid building a list-of-lists.
        groups_total = {}
        groups_term  = {}
        for v in entries:
            kid     = v >> 1
            is_term = v & 1
            groups_total[kid] = groups_total.get(kid, 0) + 1
            groups_term[kid]  = groups_term.get(kid, 0)  + is_term

        if len(groups_total) != 2:
            continue

        # Two-variable form, matching GrtTest.py's overwrite-then-check semantics.
        # A second group that *also* qualifies as stem (total=1, term=1) must
        # overwrite the first stem_kid rather than be promoted to "through".
        # This rejects bridge-boundary and end-to-end-continuation nodes where
        # the same physical road is split into two ways with different
        # `official_ref` values — both groups look like stems, neither is a
        # genuine through-road, so the node is not a T-junction.
        stem_kid    = None
        through_kid = None
        for kid, total in groups_total.items():
            term_count = groups_term[kid]
            if total == 1 and term_count == 1:
                stem_kid = kid
            else:
                through_kid = kid

        if stem_kid is not None and through_kid is not None:
            out[nid] = id_to_key[stem_kid]
    return out


# ── Pass 2: way distributor ──────────────────────────────────────────────────

def _split_way_at_interior_hazards(nodes, base_meta, highway):
    """Return one way_data dict per sub-way after splitting at every hazard
    that sits at an interior node index.

    The Go runtime's NodeHazardAtJunction() reads only the first/last node of
    each way.  By splitting we promote every hazard to a sub-way endpoint:
    the hazard node becomes nodes[-1] of one sub-way AND nodes[0] of the
    next, so it is visible regardless of approach direction.  Hazards already
    at index 0 or len-1 of the input do not trigger a split.

    Each sub-way inherits all metadata from base_meta and gets its own bbox
    computed from its node coordinates.

    Per-node κ is computed *here*, against each emitted sub-way's own ordered
    node list (Decision 2: strict per-way scoping at the on-disk sub-way unit).
    Computing κ on the parent way before splitting would leak the parent's
    geometry into each sub-way's stored κ — a violation of the per-way rule.

    `highway` is the parent way's OSM highway tag; it selects σ for the κ
    pipeline via `_sigma_for_highway`. parity_check.py mirrors this lookup.

    Input `nodes` is a list of (lat, lon, haz) 3-tuples. Emitted sub-way nodes
    are 4-tuples (lat, lon, haz, curv); the writer (_write_tiles) unpacks
    them accordingly.
    """
    n = len(nodes)
    interior = [i for i in range(1, n - 1) if nodes[i][2]]
    if not interior:
        out_segments = [nodes]
    else:
        out_segments = []
        prev = 0
        for k in interior:
            out_segments.append(nodes[prev:k + 1])  # include hazard node as endpoint
            prev = k
        out_segments.append(nodes[prev:])

    # Import inside the function to keep the module-level import light
    # (mapd_sim pulls folium/requests transitively which we don't want at
    # tile-gen module load time).
    from mapd_sim import Position, get_curvatures, get_average_curvatures

    CURVATURE_NOISE_FLOOR = 1e-6   # κ below this → radius > 1000 km → straight
    DROP_PER_END          = 2      # natural minimum drop from L⁴ + 3-pt MA
    SIGMA                 = _sigma_for_highway(highway)   # per-highway σ

    results = []
    for seg in out_segments:
        if len(seg) < 2:
            continue
        seg_lats = [p[0] for p in seg]
        seg_lons = [p[1] for p in seg]

        # ── Per-sub-way curvature κ (Decision 1 σ=10 m, Decision 2 strict
        # per-way scoping). Input: ONLY this sub-way's own ordered nodes.
        # `entry["orig_idx"]` carries the surviving original-position index
        # through the pipeline so filtered-out triplets (chord > 150 m) do
        # not silently shift κ onto the wrong node.
        curv_by_idx = {}
        if len(seg) >= 2 * DROP_PER_END + 1:                            # need >=5 nodes
            positions = [Position(lat=p[0], lon=p[1]) for p in seg]
            curvs = get_curvatures(positions, sigma=SIGMA)
            curvs = get_average_curvatures(curvs)
            for c in curvs:
                orig_idx = int(c["orig_idx"])                           # surviving input idx
                k = float(c["curvature"])
                if k > CURVATURE_NOISE_FLOOR:
                    curv_by_idx[orig_idx] = k

        # Re-pack: (lat, lon, haz, curv). Nodes outside curv_by_idx (the
        # natural boundary drop, plus any chord-filtered interior nodes)
        # emit κ = 0 → runtime live-compute fallback.
        seg_with_curv = [
            (lat, lon, haz, curv_by_idx.get(i, 0.0))
            for i, (lat, lon, haz) in enumerate(seg)
        ]

        sub = dict(base_meta)
        sub['nodes']  = seg_with_curv
        sub['minLat'] = min(seg_lats)
        sub['minLon'] = min(seg_lons)
        sub['maxLat'] = max(seg_lats)
        sub['maxLon'] = max(seg_lons)
        results.append(sub)
    return results


class _WayDistributor(osmium.SimpleHandler):
    """Resolve way-node coordinates and assign each way to its tile areas."""

    def __init__(self, node_arr, tagged_nodes, t_junction_stems):
        super().__init__()
        self._node_arr    = node_arr
        self._tagged      = tagged_nodes
        self._tj_stems    = t_junction_stems   # node_id → stem road_key string
        self.areas        = collections.defaultdict(list)
        self.n_ways       = 0
        self.n_placed     = 0
        self.n_subways    = 0

    def way(self, w):
        if len(w.nodes) < 2:
            return
        if (w.tags.get('highway') or '') not in _DRIVABLE:
            return

        # Collect referenced node IDs
        refs = np.array([nd.ref for nd in w.nodes], dtype=np.int64)

        # Vectorised binary search in sorted node_arr
        node_arr = self._node_arr
        idx      = np.searchsorted(node_arr['id'], refs)
        idx_clip = np.minimum(idx, len(node_arr) - 1)
        found    = node_arr['id'][idx_clip] == refs
        lats     = np.where(found, node_arr['lat'][idx_clip], 0.0).astype(np.float64)
        lons     = np.where(found, node_arr['lon'][idx_clip], 0.0).astype(np.float64)

        # Skip way entirely if no node resolved (outside PBF coverage)
        valid_lats = lats[found]
        valid_lons = lons[found]
        if valid_lats.size == 0:
            return

        w_min_lat = float(valid_lats.min())
        w_min_lon = float(valid_lons.min())
        w_max_lat = float(valid_lats.max())
        w_max_lon = float(valid_lons.max())

        # Build the per-node list (lat, lon, hazard_str).
        # Member-node hazards come from the exact node-ID match against
        # tagged_nodes (stop, give_way, level_crossing, etc).  A T-Junction
        # hazard is added only for the *stem* way at a junction node — the
        # stem road_key was decided during pass 1.5 — so the through-road
        # segments that share the same node are not slowed.  Standalone
        # hazard nodes not referenced by any way are intentionally ignored.
        # κ is computed downstream inside _split_way_at_interior_hazards()
        # against each *emitted sub-way's* own node list (Decision 2):
        # computing κ here against the parent geometry then slicing would
        # leak the parent's geometry into the sub-way's stored κ.
        tagged       = self._tagged
        tj_stems     = self._tj_stems
        way_road_key = _t_junction_road_key(w.tags)
        nodes        = []
        for i in range(len(refs)):
            ref = int(refs[i])
            haz = tagged.get(ref, '')
            if not haz and tj_stems.get(ref) == way_road_key:
                haz = _T_JUNCTION_HAZARD
            nodes.append((float(lats[i]), float(lons[i]), haz))

        tags = w.tags
        try:
            lanes = min(255, int(tags.get('lanes') or 0))
        except (ValueError, TypeError):
            lanes = 0

        base_meta = {
            'name':             tags.get('name')              or '',
            'ref':              tags.get('ref')               or '',
            'highway':          tags.get('highway')           or '',
            'hazard':           tags.get('hazard')            or '',
            'maxSpeed':         _parse_maxspeed(tags.get('maxspeed')         or ''),
            'maxSpeedForward':  _parse_maxspeed(tags.get('maxspeed:forward') or ''),
            'maxSpeedBackward': _parse_maxspeed(tags.get('maxspeed:backward')or ''),
            'advisorySpeed':    _parse_maxspeed(tags.get('maxspeed:advisory')or ''),
            'lanes':            lanes,
            'oneWay':           (tags.get('oneway') or '') == 'yes',
        }

        # Split the way at any interior hazard node.  The runtime's
        # NodeHazardAtJunction() reads only nodes[0] / nodes[-1], so a hazard
        # at an interior index would otherwise be invisible.  After splitting,
        # each sub-way still has full metadata (name / ref / maxSpeed / etc.)
        # and the hazard becomes nodes[-1] of one sub-way AND nodes[0] of the
        # next.  Sub-ways are distributed independently so each lands in the
        # tile(s) its own bbox overlaps.
        highway = w.tags.get('highway') or ''
        sub_ways = _split_way_at_interior_hazards(nodes, base_meta, highway)

        self.n_ways += 1
        any_placed = False
        for sub in sub_ways:
            self.n_subways += 1
            placed = self._distribute(
                sub, sub['minLat'], sub['minLon'], sub['maxLat'], sub['maxLon'])
            if placed:
                any_placed = True
        if any_placed:
            self.n_placed += 1
        if self.n_ways % 500_000 == 0:
            print(f"    ways: {self.n_ways:,}  sub-ways: {self.n_subways:,}  "
                  f"placed: {self.n_placed:,}", flush=True)

    def _distribute(self, way_data, w_min_lat, w_min_lon, w_max_lat, w_max_lon):
        """Add way_data to every tile area whose extended bbox overlaps the way."""
        # Compute candidate tile-index ranges (slightly over-broad is fine)
        lat_lo = max(0,    int(math.floor((w_min_lat + 90)  / AREA_BOX)) - 1)
        lat_hi = min(719,  int(math.floor((w_max_lat + 90)  / AREA_BOX)) + 1)
        lon_lo = max(0,    int(math.floor((w_min_lon + 180) / AREA_BOX)) - 1)
        lon_hi = min(1439, int(math.floor((w_max_lon + 180) / AREA_BOX)) + 1)

        placed = False
        areas  = self.areas
        for lat_idx in range(lat_lo, lat_hi + 1):
            t_min_lat = -90.0  + lat_idx * AREA_BOX
            t_max_lat = t_min_lat + AREA_BOX
            if w_min_lat > t_max_lat + OVERLAP or w_max_lat < t_min_lat - OVERLAP:
                continue
            for lon_idx in range(lon_lo, lon_hi + 1):
                t_min_lon = -180.0 + lon_idx * AREA_BOX
                t_max_lon = t_min_lon + AREA_BOX
                if w_min_lon > t_max_lon + OVERLAP or w_max_lon < t_min_lon - OVERLAP:
                    continue
                areas[(lat_idx, lon_idx)].append(way_data)
                placed = True
        return placed


# ── Tile writer ───────────────────────────────────────────────────────────────

def _write_tiles(areas, output_dir, schema):
    os.makedirs(output_dir, exist_ok=True)
    n_written   = 0
    total_bytes = 0
    t_last      = time.time()

    for (lat_idx, lon_idx), ways in areas.items():
        min_lat = -90.0  + lat_idx * AREA_BOX
        min_lon = -180.0 + lon_idx * AREA_BOX
        max_lat = min_lat + AREA_BOX
        max_lon = min_lon + AREA_BOX

        # Directory grouping (matches Go GroupPos)
        g_lat = int(math.floor(min_lat / GROUP_BOX) * GROUP_BOX)
        g_lon = int(math.floor(min_lon / GROUP_BOX) * GROUP_BOX)
        dir_path = os.path.join(output_dir, str(g_lat), str(g_lon))
        os.makedirs(dir_path, exist_ok=True)

        # Filename: 6 decimal places, matching Go's fmt.Sprintf("%f", v)
        fname = f"{min_lat:f}_{min_lon:f}_{max_lat:f}_{max_lon:f}"
        fpath = os.path.join(dir_path, fname)

        # Build Cap'n Proto message
        msg = schema.Offline.new_message()
        msg.minLat  = min_lat
        msg.minLon  = min_lon
        msg.maxLat  = max_lat
        msg.maxLon  = max_lon
        msg.overlap = OVERLAP

        way_list = msg.init('ways', len(ways))
        for i, wd in enumerate(ways):
            w = way_list[i]
            w.name             = wd['name']
            w.ref              = wd['ref']
            w.highway          = wd['highway']
            w.hazard           = wd['hazard']
            w.maxSpeed         = wd['maxSpeed']
            w.maxSpeedForward  = wd['maxSpeedForward']
            w.maxSpeedBackward = wd['maxSpeedBackward']
            w.advisorySpeed    = wd['advisorySpeed']
            w.lanes            = wd['lanes']
            w.oneWay           = wd['oneWay']
            w.minLat           = wd['minLat']
            w.minLon           = wd['minLon']
            w.maxLat           = wd['maxLat']
            w.maxLon           = wd['maxLon']

            node_list = w.init('nodes', len(wd['nodes']))
            for j, (lat, lon, hazard, curvature) in enumerate(wd['nodes']):
                nd           = node_list[j]
                nd.latitude  = lat
                nd.longitude = lon
                if hazard:
                    nd.hazard = hazard
                if curvature > 0:               # zero stays implicit → runtime live-fallback
                    nd.curvature = curvature

        # write_packed needs a real fd (BytesIO has none) — write directly
        with open(fpath, 'wb') as f:
            msg.write_packed(f)

        n_written   += 1
        total_bytes += os.path.getsize(fpath)

        now = time.time()
        if now - t_last >= 10.0:
            print(f"    tiles written: {n_written:,}  ({total_bytes / 1e6:.0f} MB)", flush=True)
            t_last = now

    return n_written, total_bytes


# ── Main ─────────────────────────────────────────────────────────────────────

def main():
    pbf_path   = _get_pbf_path()
    output_dir = os.path.join(os.path.dirname(os.path.abspath(pbf_path)), "offline")

    print(f"PBF  : {pbf_path}")
    print(f"Tiles: {output_dir}")
    print()

    schema = _load_schema()

    # ── Pass 1: collect node coordinates ────────────────────────────────────
    t0 = time.time()
    print("Pass 1: collecting node coordinates …")
    collector = _NodeCollector()
    collector.apply_file(pbf_path)
    node_arr = collector.build_array()
    t1 = time.time()
    print(f"  {len(node_arr):,} nodes  |  {len(collector.tagged_nodes):,} hazard nodes  "
          f"|  array {len(node_arr) * 16 / 1e9:.2f} GB  |  {t1 - t0:.0f}s\n")

    tagged_nodes = collector.tagged_nodes
    del collector   # free the collector wrapper now that we've handed off the dict

    # ── Pass 1.5: T-junction detection over drivable ways ───────────────────
    print("Pass 1.5: scanning ways for T-junctions …")
    scanner = _JunctionScanner()
    scanner.apply_file(pbf_path)
    t_junction_stems = _detect_t_junctions(scanner.junction_info, scanner._key_id,
                                           scanner.link_nodes)
    n_road_keys      = len(scanner._key_id)
    n_drivable       = scanner.n_ways
    n_link_nodes     = len(scanner.link_nodes)
    del scanner       # free junction_info before Pass 2 builds its tile dict
    t1b = time.time()
    print(f"  {n_drivable:,} drivable ways  |  {n_road_keys:,} unique road identifiers  "
          f"|  {n_link_nodes:,} *_link-touched nodes excluded  "
          f"|  {len(t_junction_stems):,} T-junction nodes (stem-tagged)  "
          f"|  {t1b - t1:.0f}s\n")

    # ── Pass 2: distribute ways into tile areas ──────────────────────────────
    print("Pass 2: distributing ways to tiles …")
    distributor = _WayDistributor(node_arr, tagged_nodes, t_junction_stems)
    distributor.apply_file(pbf_path)
    t2 = time.time()
    print(f"  {distributor.n_ways:,} ways  ({distributor.n_subways:,} sub-ways after hazard splits)  "
          f"→  {len(distributor.areas):,} non-empty tiles  |  {t2 - t1b:.0f}s\n")

    del node_arr  # free before write phase to reduce peak RAM

    # ── Write tiles ──────────────────────────────────────────────────────────
    print("Writing tiles …")
    n_written, total_bytes = _write_tiles(distributor.areas, output_dir, schema)
    t3 = time.time()

    print(f"\nDone — {n_written:,} tiles, {total_bytes / 1e6:.1f} MB  "
          f"({t3 - t2:.0f}s write, {t3 - t0:.0f}s total)")
    print(f"Output: {output_dir}")
    print()
    print("To deploy to comma4:")
    print(f"  rsync -av {output_dir}/ comma4:/data/media/0/osm/offline/")


if __name__ == '__main__':
    main()
