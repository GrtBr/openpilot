#!/usr/bin/env python3
"""
generate_tiles_ver4.py — Generate mapd offline tile files from an OSM PBF.

ver4 — traffic islands and carriageway splits. Built on generate_tiles_ver3b.py.
OSM maps an island as a two-way way that splits into two opposite one-way ways
which later rejoin. ver3b handled that badly in three ways; ver4 fixes each:

  • U-turn reject in the chain builder (`_is_u_turn`). At the rejoin node the
    return branch passed every continuation gate (it starts there, so the
    one-way gate allows it) and Menger κ cannot tell a reversal from straight
    on, so the chain stopped as "ambiguous". A candidate that is the twin
    branch, or that turns back by more than `_U_TURN_MAX_DEG`, is now dropped.
  • Directed reuse. `visited` is keyed on (way, direction). A chain that holds a
    one-way way may run a two-way way that another chain already used, in the
    OTHER direction, for up to `_REUSE_BUDGET_M` of context. The return branch
    of an island is then computed with its approach roads instead of as a
    stub. Reused nodes never overwrite κ already stored.
  • Island-split nodes (`_island_split_nodes`): a two-way way meeting one
    inbound and one outbound one-way way that leave on the same side. They are
    the road continuing, not a junction, so they are no longer blocked from κ
    and are never T-junction candidates.

  • Way order at carriageway merges (`_merge_order`, 2026-12-16). Where a dual
    carriageway becomes one road, mapd could predict a U-turn back down the
    opposite carriageway and brake for that hairpin. It breaks ties by tile order,
    so the road ahead is now written before the opposite carriageway. Where their
    lane counts differ, the opposite carriageway's first segment is written as its
    own sub-way with lanes unknown. No coordinate, κ or hazard changes.

parity_check_ver4.py is the matching gate: "≥3-way ⇒ κ == 0" except at
island-split nodes.

ver3b — tag-repeat also rejects a road identifier on >2 ways; adds a geometry
post-pass that re-picks or drops T stems whose crossbar is not straight
(`_verify_t_junctions_geometry`).

ver3 — adds a tag-repeat REJECT test to T-junction detection (see
`_reject_t_junctions_by_tag_repeat`). Everything else is identical to
generate_tiles_ver2.py.

ver2 — curve-aware κ. Curvature is computed over *chains* of topologically-
connected OSM ways, not one way at a time. A real road curve that straddles
an OSM way boundary is therefore computed as one continuous curve instead of
two half-curves whose apex is lost to the per-way endpoint drop.

Chains are an offline intermediate only: each way's nodes still land in the
same per-way tile record, with the chain-computed κ. Continuation at a way
endpoint mirrors the runtime NextWay priority (name → exact ref → partial ref
→ bearing continuity); `*_link` ramps are transparent (a slip-road peeling off
a through-road does not fork the chain); a chain terminates at a true junction,
a one-way conflict, a σ-class change, or a road-importance change. Tile format
identical to generate_tiles.py.

κ is suppressed (written as 0.0 → runtime live-fallback) at two classes of
node whose curvature is a topological artefact rather than road geometry:

  • junction nodes — referenced by ≥3 drivable ways (matches the
    `WAY_COUNT_THRESHOLD = 3` hard gate in parity_check_ver2.py), and
  • dead-end nodes — the terminus of a single way with nothing continuing.

Blocked nodes stay in the chain geometry (removing them would distort their
neighbours' κ); only the κ emitted *at* them is dropped.

Chains are seeded least-important road type first (`_HIGHWAY_IMPORTANCE`), so
where two chains would ever write the same node the more important road type
writes last and wins.

Run on any machine with 8 GB+ RAM.  Output tiles are byte-compatible with
the Go `mapd generate` command and can be rsync'd straight to comma4.

Usage:
    python generate_tiles_ver4.py [path_to.osm.pbf]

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

# Way-tagged `junction` values that describe a LOOP or circular carriageway. A T-junction
# cannot legitimately exist on one: the driver is circulating, not sitting on a stem.
# https://wiki.openstreetmap.org/wiki/Key:junction
#
# Counted on south-africa-latest.osm.pbf, drivable ways only:
#     roundabout       6,440 ways   108,931 nodes
#     circular            85 ways     1,141 nodes
#     mini_roundabout      3 ways        51 nodes   (properly a NODE tag; these 3 are
#                                                    way-tagged and are small circles)
#     jughandle            0 ways           -       (documented one-way loop; included for
#                                                    correctness, absent from this extract)
#
# `roundabout` alone accounts for ~16% of T-junction candidates on the Garden Route clip
# (247 of 3,054), so nationally this guard removes on the order of 17,000 false hazards.
_LOOP_JUNCTION_VALUES = frozenset({'roundabout', 'circular', 'mini_roundabout', 'jughandle'})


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


# Road-importance rank, ascending = least important first.  Used for two
# things in the κ pass (Pass 1.6):
#
#   • seed order — chains are grown starting from the least important road
#     types, so when two chains would write κ to the same node the more
#     important road type runs later and its value wins the dict.
#   • chain gate — a chain never crosses an importance change, so a tertiary
#     chain can never absorb a secondary way and stamp minor-road κ onto it.
#     Ranks are unique per tag, so in effect a chain holds to a single highway
#     tag.  Trade-off: a curve straddling a genuine mid-curve reclassification
#     is split into two chains, and residential↔unclassified no longer merge
#     the way the σ gate alone allowed.  Measured cost on a Garden Route clip:
#     0.3% of κ nodes, 19 extra chains out of ~3,400.
#
# `*_link` ramps rank just below their parent class.  Unknown tags rank -1
# (least important); they never reach here in practice since Pass 1.5 only
# records ways whose highway tag is in _DRIVABLE.
_HIGHWAY_IMPORTANCE = {
    'road':           0,
    'living_street':  1,
    'residential':    2,
    'unclassified':   3,
    'tertiary_link':  4,
    'tertiary':       5,
    'secondary_link': 6,
    'secondary':      7,
    'primary_link':   8,
    'primary':        9,
    'trunk_link':    10,
    'trunk':         11,
    'motorway_link': 12,
    'motorway':      13,
}


def _importance_for_highway(tag):
    """Return the road-importance rank of OSM highway tag `tag` (higher = more
    important).  Unknown tags sort as least important."""
    return _HIGHWAY_IMPORTANCE.get(tag, -1)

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
#   • at most 2 OSM-way memberships per road identifier (reject if >2 ways
#     share the same name/ref at the node)
#   • one identifier corresponds to a single way that *terminates* at the node
#     (the stem); the other identifier covers the remaining way(s) (the
#     through road / crossbar).
#   • geometry verify (post-pass): the through-road / crossbar must be almost
#     straight; if not, re-pick the stem as the terminating leg at an almost
#     right angle to the best straight through pair (else reject).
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
    which are geometrically T-like but never carry a yield obligation.

    ver2 also collects a way-graph for the chain-based κ pass (Pass 1.6):
      • way_records  — way_id → (refs_tuple, highway, name, ref, oneway)
      • endpoint_adj — node_id → [way_id, …], keyed on first/last node only
        (way endpoints), so chains extend only where ways genuinely connect
        end-to-end."""

    def __init__(self):
        super().__init__()
        self._key_id      = {}                              # road_key str → small int
        self.junction_info = collections.defaultdict(list)  # node_id → [packed int, ...]
        self.link_nodes   = set()                           # nodes touched by any *_link way
        self.roundabout_nodes = set()                       # nodes on any junction=roundabout way
        self.way_records  = {}                              # way_id → (refs, hw, name, ref, oneway)
        self.endpoint_adj = collections.defaultdict(list)   # endpoint node_id → [way_id, ...]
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

        is_link    = hw.endswith('_link')
        is_roundabout = (w.tags.get('junction') or '') in _LOOP_JUNCTION_VALUES
        refs_tuple = tuple(nd.ref for nd in w.nodes)
        first_ref  = refs_tuple[0]
        last_ref   = refs_tuple[-1]
        info       = self.junction_info
        links      = self.link_nodes
        for ref in refs_tuple:
            is_term = (ref == first_ref) or (ref == last_ref)
            info[ref].append((kid << 1) | int(is_term))
            if is_link:
                links.add(ref)
            if is_roundabout:
                self.roundabout_nodes.add(ref)

        # ver2: way-graph for the chain-based κ pass (Pass 1.6).
        self.way_records[w.id] = (
            refs_tuple, hw,
            w.tags.get('name') or '',
            w.tags.get('ref')  or '',
            (w.tags.get('oneway') or '') == 'yes',
            w.tags.get('official_ref') or '',   # ver3: needed by the tag-repeat reject
        )
        self.endpoint_adj[first_ref].append(w.id)
        self.endpoint_adj[last_ref].append(w.id)

        self.n_ways += 1
        if self.n_ways % 500_000 == 0:
            print(f"    drivable ways scanned: {self.n_ways:,}", flush=True)


def _detect_t_junctions(junction_info, key_id_map, link_nodes, roundabout_nodes=frozenset(),
                        island_nodes=frozenset()):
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
        # ver3: a node on a roundabout/circular carriageway is never a T-junction. OSM tags
        # these values on the WAY, so _extract_node_hazard — which only ever sees
        # NODE tags — cannot detect it: on the Garden Route clip 1,539 nodes lie on a
        # roundabout way and NONE carries a node-level roundabout tag. Without this guard
        # 247 of 3,054 T-junction candidates (8.1%) were roundabout nodes, and a driver
        # circulating a roundabout was told to slow to 20 km/h for a T-junction.
        if nid in roundabout_nodes:
            continue
        # ver4: an island / carriageway split is the road continuing. With unnamed
        # branches the named two-way way is the lone terminating key, so without this
        # guard the THROUGH road was made the stem (see _island_split_nodes).
        if nid in island_nodes:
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
        if any(total > 2 for total in groups_total.values()):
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


# ── ver3: tag-repeat reject for T-junction candidates ────────────────────────
#
# Tag fields compared, in the order they are reported. `name` is included at the
# operator's instruction (2026-08-26). Dropping it is a one-line edit here: it is
# the field that can reject a GENUINE T-junction where a street keeps its name
# round the corner (all three legs "Church St").
_TAG_REPEAT_FIELDS = ('ref', 'name', 'official_ref')
_TAG_REPEAT_MAX    = 2   # a value on MORE than this many ways rejects the node


def _reject_t_junctions_by_tag_repeat(t_junction_stems, way_records):
    """Drop T-junction candidates whose ways share a road identifier too widely.

    Rule: at the junction node, if any of `ref` / `name` / `official_ref` carries the
    SAME value on more than two of the ways meeting there, it is not a genuine
    T-junction.

    Measured basis — node 5999476430 (-34.0309952, 20.4399907): the bidirectional N2
    meeting its two one-way NR2/4 carriageways, which diverge by 8.6 deg. All three
    ways are `ref=N2`, so this rejects it. The topological detector had called it a T
    with the N2 trunk as the STEM, i.e. 20 km/h commanded on a national route.

    Known limits, both measured, so this is a complement and not a replacement:
      * It does NOT fix an INVERTED stem. At node 36316730 the ways are R60/R62/R60 —
        nothing repeats on more than two — so that node survives with the stem still
        on the through road (R62). Only geometry catches that one.
      * A fork whose branches carry different refs (N2 -> N2 + R44) also survives.

    Runs over `way_records` already in memory — no extra PBF pass — and accumulates
    counters only for nodes that are already candidates, so cost is bounded by the
    candidate count rather than by every node in the extract.

    Returns (kept_stems, rejects); `rejects` maps node_id -> (field, value, n_ways).
    """
    candidates = set(t_junction_stems)
    if not candidates:
        return t_junction_stems, {}

    # A candidate always has 2 or 3 way memberships (that is the detector's own gate), so
    # a plain list of at most three tag-triples per node is enough — and is a good deal
    # lighter than a Counter per field per node, which matters on a country-sized build.
    node_ways = collections.defaultdict(list)
    for rec in way_records.values():
        # A closed way may list the same node twice; the set intersection makes such a way
        # count ONCE, so "more than two ways" really means more than two DISTINCT ways.
        hit = candidates.intersection(rec[_WR_REFS])
        if not hit:
            continue
        triple = (rec[_WR_REF], rec[_WR_NAME], rec[_WR_OREF])
        for nid in hit:
            node_ways[nid].append(triple)

    rejects = {}
    for nid, triples in node_ways.items():
        if len(triples) <= _TAG_REPEAT_MAX:
            continue                      # cannot exceed the threshold
        for i, field in enumerate(_TAG_REPEAT_FIELDS):
            counts = collections.Counter(t[i] for t in triples if t[i])
            if not counts:
                continue
            val, n = counts.most_common(1)[0]
            if n > _TAG_REPEAT_MAX:
                rejects[nid] = (field, val, n)
                break

    kept = {nid: k for nid, k in t_junction_stems.items() if nid not in rejects}
    return kept, rejects


# ── ver3: geometry verify for T-junction candidates ──────────────────────────
#
# After the topological + tag-repeat filters, confirm that the crossbar is a
# nearly straight through-road.  If the named through legs bend too much, try
# every way-pair at the node: the pair closest to 180° is the through-road, and
# a remaining *terminating* leg at ~90° to that through is the stem.  Measured
# need: inverted-stem cases (e.g. node 36316730) where tags alone leave the
# stem on the through carriageway.
_T_THROUGH_MAX_BEND_DEG    = 25.0   # |180° − through-arm angle| must be ≤ this
_T_STEM_MAX_RIGHT_DEV_DEG  = 35.0   # |90°  − stem/through angle| must be ≤ this


def _road_key_from_rec(rec):
    """Same priority as _t_junction_road_key, from a way_records tuple."""
    return rec[_WR_OREF] or rec[_WR_REF] or rec[_WR_NAME] or '_unnamed'


def _vec_angle_deg(u, v):
    """Angle between two 2-D unit vectors, degrees in [0, 180]."""
    dot = u[0] * v[0] + u[1] * v[1]
    if dot > 1.0:
        dot = 1.0
    elif dot < -1.0:
        dot = -1.0
    return math.degrees(math.acos(dot))


def _legs_at_node(rec, nid, coord):
    """Unit vectors (east, north) leaving `nid` along `rec`, one per adjacent node."""
    refs = rec[_WR_REFS]
    c0 = coord(nid)
    if c0 is None:
        return []
    cos0 = math.cos(math.radians(c0[0])) or 1e-9
    out = []
    for i, r in enumerate(refs):
        if r != nid:
            continue
        for j in (i - 1, i + 1):
            if j < 0 or j >= len(refs):
                continue
            c1 = coord(refs[j])
            if c1 is None:
                continue
            dx = (c1[1] - c0[1]) * _M_PER_DEG * cos0
            dy = (c1[0] - c0[0]) * _M_PER_DEG
            nrm = math.hypot(dx, dy)
            if nrm < 1e-3:
                continue
            out.append((dx / nrm, dy / nrm))
    return out


def _through_bend_and_axes(through_legs):
    """Best |180° − angle| among through-leg pairs, plus the two unit axes.

    With only one through leg (2-way T) bend is 0 and the single axis is returned
    twice — straightness is vacuous; the stem right-angle check still applies.
    """
    if not through_legs:
        return None, None, None
    if len(through_legs) == 1:
        v = through_legs[0]['vec']
        return 0.0, v, v
    best_i = best_j = None
    best_bend = None
    for i in range(len(through_legs)):
        for j in range(i + 1, len(through_legs)):
            bend = abs(180.0 - _vec_angle_deg(through_legs[i]['vec'],
                                              through_legs[j]['vec']))
            if best_bend is None or bend < best_bend:
                best_bend = bend
                best_i, best_j = i, j
    return (best_bend,
            through_legs[best_i]['vec'],
            through_legs[best_j]['vec'])


def _stem_right_dev(stem_legs, axis_a, axis_b):
    """Smallest |90° − angle| of any stem leg to either through axis, or None."""
    best = None
    for L in stem_legs:
        for axis in (axis_a, axis_b):
            dev = abs(90.0 - _vec_angle_deg(L['vec'], axis))
            if best is None or dev < best:
                best = dev
    return best


def _verify_t_junctions_geometry(t_junction_stems, way_records, node_arr):
    """Confirm / reassign T-junction stems using through-road geometry.

    1. Prefer the topological stem if its crossbar legs are almost collinear
       (|180° − angle| ≤ `_T_THROUGH_MAX_BEND_DEG`) and the stem meets them at
       an almost right angle (|90° − angle| ≤ `_T_STEM_MAX_RIGHT_DEV_DEG`).
       A single-leg through-road skips the collinearity test.
    2. Otherwise search every leg pair at the node for a straight through, and
       pick a remaining *terminating* leg at ~90° as the stem (may reassign
       the stem road_key).
    3. If neither succeeds, drop the candidate.

    Returns (kept_stems, stats) where stats has ok / reassigned / rejected counts.
    """
    stats = {'ok': 0, 'reassigned': 0, 'rejected': 0}
    if not t_junction_stems:
        return t_junction_stems, stats

    ids  = node_arr['id']
    lats = node_arr['lat']
    lons = node_arr['lon']

    def coord(nid):
        i = int(np.searchsorted(ids, nid))
        if 0 <= i < len(ids) and ids[i] == nid:
            return (float(lats[i]), float(lons[i]))
        return None

    candidates = set(t_junction_stems)
    node_ways = collections.defaultdict(list)   # nid → [(way_id, rec), ...]
    for wid, rec in way_records.items():
        hit = candidates.intersection(rec[_WR_REFS])
        if not hit:
            continue
        for nid in hit:
            node_ways[nid].append((wid, rec))

    kept = {}
    for nid, stem_key in t_junction_stems.items():
        legs = []
        for wid, rec in node_ways.get(nid, ()):
            refs = rec[_WR_REFS]
            terminates = (refs[0] == nid) or (refs[-1] == nid)
            rk = _road_key_from_rec(rec)
            for vec in _legs_at_node(rec, nid, coord):
                legs.append({
                    'vec': vec, 'wid': wid, 'key': rk, 'term': terminates,
                })

        if len(legs) < 2:
            stats['rejected'] += 1
            continue

        def _passes(stem_k):
            thr = [L for L in legs if L['key'] != stem_k]
            stm = [L for L in legs if L['key'] == stem_k and L['term']]
            if not thr or not stm:
                # stem key with no terminating leg: allow any stem-key leg
                stm = [L for L in legs if L['key'] == stem_k]
            if not thr or not stm:
                return False
            bend, axis_a, axis_b = _through_bend_and_axes(thr)
            if bend is None or bend > _T_THROUGH_MAX_BEND_DEG:
                return False
            rdev = _stem_right_dev(stm, axis_a, axis_b)
            return rdev is not None and rdev <= _T_STEM_MAX_RIGHT_DEV_DEG

        if _passes(stem_key):
            kept[nid] = stem_key
            stats['ok'] += 1
            continue

        # Fallback: every leg pair as through; remaining terminating leg as stem.
        best = None   # (bend, right_dev, stem_road_key)
        for i in range(len(legs)):
            for j in range(i + 1, len(legs)):
                bend = abs(180.0 - _vec_angle_deg(legs[i]['vec'], legs[j]['vec']))
                if bend > _T_THROUGH_MAX_BEND_DEG:
                    continue
                through_wids = {legs[i]['wid'], legs[j]['wid']}
                axis_a, axis_b = legs[i]['vec'], legs[j]['vec']
                for L in legs:
                    if L['wid'] in through_wids:
                        continue
                    if not L['term']:
                        continue
                    rdev = min(
                        abs(90.0 - _vec_angle_deg(L['vec'], axis_a)),
                        abs(90.0 - _vec_angle_deg(L['vec'], axis_b)),
                    )
                    if rdev > _T_STEM_MAX_RIGHT_DEV_DEG:
                        continue
                    cand = (bend, rdev, L['key'])
                    if best is None or cand[:2] < best[:2]:
                        best = cand

        if best is None:
            stats['rejected'] += 1
            continue
        kept[nid] = best[2]
        if best[2] != stem_key:
            stats['reassigned'] += 1
        else:
            stats['ok'] += 1

    return kept, stats


def _blocked_kappa_nodes(junction_info, island_nodes=frozenset()):
    """Return the set of node ids that must NOT receive a computed κ.

    Two classes, both of which produce curvature that is an artefact of how
    OSM ways meet rather than a property of the road being driven:

      • junction nodes — ≥3 drivable-way memberships.  At a crossroads two
        chains pass through the same node and each stamps its own κ there;
        neither value describes the road the driver is actually on.  The
        threshold matches parity_check_ver2.py's `WAY_COUNT_THRESHOLD = 3`
        hard gate.
      • dead-end nodes — exactly one membership, at which the way terminates.
        Nothing continues, so the geometry has no through-curvature.

    A node whose single way visits it twice (a self-touching / closed way)
    counts as 2 memberships and is therefore not blocked here; the chains such
    a way belongs to repeat a node id and are already skipped wholesale by the
    ring check in _build_chains_and_kappa.
    Counting memberships rather than distinct way ids can only over-count, so
    this rule can only ever block more nodes than the parity gate requires —
    the gate asserts "≥3-way ⇒ κ == 0", never the converse.

    Blocked nodes keep their place in the chain geometry; only the κ emitted
    at them is dropped (see _build_chains_and_kappa).  Their hazard tags are
    unaffected — hazards flow through tagged_nodes / t_junction_stems, which
    are independent of chain_kappa.

    ver4: nodes in `island_nodes` (see _island_split_nodes) are exempt. They
    have exactly three memberships, but the road simply continues through them.
    """
    blocked = set()
    for nid, entries in junction_info.items():
        n = len(entries)
        if n >= 3:
            if nid not in island_nodes:
                blocked.add(nid)
        elif n == 1 and (entries[0] & 1):     # sole membership, way terminates here
            blocked.add(nid)
    return blocked


# ── ver4: island / carriageway-split nodes ───────────────────────────────────
#
# A turn sharper than this at a way boundary is a reversal, not a continuation.
# The island test is tied to it: two one-way branches whose legs at the node are
# at most (180 − _U_TURN_MAX_DEG) apart leave on the same side, so getting from
# the inbound branch to the outbound one is itself a U-turn — no driver choice.
_U_TURN_MAX_DEG         = 120.0
_ISLAND_BRANCH_MAX_DEG  = 180.0 - _U_TURN_MAX_DEG   # angle between the two one-way legs
_ISLAND_AXIS_MIN_DEG    = 135.0   # two-way leg vs the branches' bisector (≈ opposite)

# Reverse reuse (Pass 1.6): how far a chain may run a used two-way way the other
# way round, measured from its own last way. κ is local — σ ≤ 30 m smoothing,
# triplets of ±3 nodes with chords ≤ 150 m — so 300 m is ample context.
_REUSE_BUDGET_M         = 300.0


def _island_split_nodes(junction_info, way_records, endpoint_adj, node_arr,
                        link_nodes=frozenset(), roundabout_nodes=frozenset()):
    """Return the set of node ids where a two-way road splits into, or rejoins
    from, a pair of opposite one-way ways — a traffic island or the start of a
    dual carriageway.

    All of these must hold at the node:
      • exactly 3 drivable-way memberships, from 3 distinct ways, all ending there
        (the way-split topology OSM uses for islands);
      • one two-way way, one one-way way that STARTS at the node (outbound) and one
        that ENDS there (inbound);
      • all three share one highway tag; no `*_link` way, no loop junction;
      • geometry: the two one-way legs are within `_ISLAND_BRANCH_MAX_DEG` of each
        other (same side) and the two-way leg points away from them (at least
        `_ISLAND_AXIS_MIN_DEG` from their bisector).

    Road identity (name / ref) is deliberately NOT compared: unnamed island
    branches off a named road are the case that produced false T stems.

    The geometry test is what separates an island from a two-way road ending on a
    one-way street that runs straight through (its one-way legs are ~180° apart)
    or turns a corner (~90° apart: inbound → outbound is a real turn, not a
    reversal).
    """
    ids  = node_arr['id']
    lats = node_arr['lat']
    lons = node_arr['lon']

    def coord(nid):
        i = int(np.searchsorted(ids, nid))
        if 0 <= i < len(ids) and ids[i] == nid:
            return (float(lats[i]), float(lons[i]))
        return None

    out = set()
    for nid, entries in junction_info.items():
        if len(entries) != 3 or not all(v & 1 for v in entries):
            continue
        if nid in link_nodes or nid in roundabout_nodes:
            continue
        wids = set(endpoint_adj.get(nid, ()))
        if len(wids) != 3:
            continue
        two_way = outbound = inbound = None
        hws = set()
        ok = True
        for wid in wids:
            rec = way_records.get(wid)
            if rec is None:
                ok = False
                break
            refs = rec[_WR_REFS]
            if refs[0] == refs[-1]:          # closed way through the node
                ok = False
                break
            hws.add(rec[_WR_HW])
            if not rec[_WR_ONEWAY]:
                if two_way is not None:
                    ok = False
                    break
                two_way = rec
            elif refs[0] == nid:
                if outbound is not None:
                    ok = False
                    break
                outbound = rec
            else:
                if inbound is not None:
                    ok = False
                    break
                inbound = rec
        if not ok or two_way is None or outbound is None or inbound is None:
            continue
        if len(hws) != 1:
            continue

        t_legs = _legs_at_node(two_way, nid, coord)
        o_legs = _legs_at_node(outbound, nid, coord)
        i_legs = _legs_at_node(inbound, nid, coord)
        if len(t_legs) != 1 or len(o_legs) != 1 or len(i_legs) != 1:
            continue
        o, i = o_legs[0], i_legs[0]
        if _vec_angle_deg(o, i) > _ISLAND_BRANCH_MAX_DEG:
            continue
        bx, by = o[0] + i[0], o[1] + i[1]
        bn = math.hypot(bx, by)
        if bn < 1e-6:
            continue
        if _vec_angle_deg(t_legs[0], (bx / bn, by / bn)) < _ISLAND_AXIS_MIN_DEG:
            continue
        out.add(nid)
    return out


# ── Way order at carriageway merges ──────────────────────────────────────────

def _merge_order(way_records, endpoint_adj, node_arr):
    """Return {return_way_id: [ahead_way_id, ...]}: ways that must be written to a
    tile before `return_way_id`.

    mapd's NextWay (maps/way.go) takes the candidates with the current way's name
    (else ref, else any), scores them by lanes and road class, and on a tie keeps the
    first one in the tile. Its only geometric test is a circumradius, which a near
    reversal passes when the OSM nodes are more than a few metres apart. So where a
    one-way carriageway ends at a merge, the opposite carriageway, which starts at the
    same node with the same tags, could win over the road ahead. mapd then braked for
    the hairpin: 2026-12-15, Knysna St, George, 53 and 31 km/h on a straight road at
    -33.97518,22.49300 and -33.96780,22.48643.

    A pair is made at a node when, for some one-way way ending there:
      • the return way is one-way, starts there, and lies within
        `_ISLAND_BRANCH_MAX_DEG` of it (a reversal), and
      • the ahead way may be driven from there, is not a `*_link`, and lies at least
        `_ISLAND_AXIS_MIN_DEG` from it (nearly straight on).

    Order settles ties; `_settle_merges` also handles differing lane counts. If the road
    ahead has another name than the two carriageways, mapd matches the name first and
    still picks the reversal."""
    ids, lats, lons = node_arr['id'], node_arr['lat'], node_arr['lon']

    def coord(nid):
        i = int(np.searchsorted(ids, nid))
        if 0 <= i < len(ids) and ids[i] == nid:
            return (float(lats[i]), float(lons[i]))
        return None

    starts, ends = set(), set()
    for rec in way_records.values():
        refs = rec[_WR_REFS]
        if rec[_WR_ONEWAY] and refs[0] != refs[-1]:
            starts.add(refs[0])
            ends.add(refs[-1])

    order = {}
    for nid in starts & ends:
        arriving, leaving = [], []             # (way_id, one_way, leg)
        for wid in sorted(set(endpoint_adj.get(nid, ()))):
            rec  = way_records[wid]
            legs = _legs_at_node(rec, nid, coord)
            if len(legs) != 1:                 # closed way, or no usable geometry
                continue
            oneway   = rec[_WR_ONEWAY]
            at_start = rec[_WR_REFS][0] == nid
            if oneway and not at_start:
                arriving.append(legs[0])
            else:
                leaving.append((wid, oneway, legs[0], rec[_WR_HW].endswith('_link')))
        for leg_in in arriving:
            back  = [w for w, ow, leg, _l in leaving
                     if ow and _vec_angle_deg(leg_in, leg) <= _ISLAND_BRANCH_MAX_DEG]
            ahead = [w for w, _ow, leg, link in leaving
                     if not link and _vec_angle_deg(leg_in, leg) >= _ISLAND_AXIS_MIN_DEG]
            for b in back:
                if ahead:
                    order.setdefault(b, set()).update(ahead)
    return {b: sorted(a) for b, a in order.items()}


def _lanes_unknown_stub(way):
    """Split off a way's first segment with lanes = 0 (unknown), mapd's lowest score."""
    parts = []
    for nodes, lanes in ((way['nodes'][:2], 0), (way['nodes'][1:], way['lanes'])):
        if len(nodes) < 2:
            continue
        lats, lons = [n[0] for n in nodes], [n[1] for n in nodes]
        parts.append(dict(way, nodes=nodes, lanes=lanes,
                          minLat=min(lats), minLon=min(lons),
                          maxLat=max(lats), maxLon=max(lons)))
    return parts


def _settle_merges(ways, order):
    """Return one tile's way dicts arranged so mapd prefers the road ahead at a merge.

    Each way follows the ways `order` puts before it; everything else keeps its PBF
    order, and a cycle is left as it was. Where a return way's lane count differs from
    the road ahead's they do not tie (mapd even ranks a 4-lane "Street" below a 2-lane
    one), so the return way's first segment is written with lanes unknown."""
    groups = {}                                # way_id → its sub-ways, in PBF order
    for wd in ways:
        groups.setdefault(wd['way_id'], []).append(wd)
    returns = [wid for wid in groups if wid in order]
    if not returns:
        return ways
    for wid in returns:
        first = groups[wid][0]
        ahead = [groups[a][0]['lanes'] for a in order[wid] if a in groups]
        if first['lanes'] > 0 and any(n != first['lanes'] for n in ahead):
            groups[wid][:1] = _lanes_unknown_stub(first)
    out, seen = [], set()
    for first in groups:
        if first in seen:
            continue
        seen.add(first)
        stack = [(first, iter(order.get(first, ())))]
        while stack:
            wid, before = stack[-1]
            nxt = next((b for b in before if b in groups and b not in seen), None)
            if nxt is None:
                out.extend(groups[wid])
                stack.pop()
            else:
                seen.add(nxt)
                stack.append((nxt, iter(order.get(nxt, ()))))
    return out


# ── Pass 1.6: way-chain builder + chain-wide curvature ───────────────────────
#
# Curvature κ is computed over *chains* of topologically-connected ways rather
# than one OSM way at a time. A real curve straddling a way boundary is then a
# single continuous curve, not two half-curves whose apex is lost to the
# per-way endpoint drop.  Output is a global {node_id → κ} dict consumed by
# Pass 2.  No tile-format change — each node's chain-computed κ is written into
# its existing per-way record.

# WayRec tuple layout (see _JunctionScanner.way_records).
_WR_REFS, _WR_HW, _WR_NAME, _WR_REF, _WR_ONEWAY, _WR_OREF = 0, 1, 2, 3, 4, 5

# Bearing-continuity gate (Menger curvature, 1/m) for the fall-through tier —
# a loose plausibility check that rejects only absurdly sharp "continuations".
_BEARING_KAPPA_MAX     = 0.15
_BEARING_KAPPA_MAX_HW  = 0.10                       # tighter for the freeway family
_FREEWAY_HW            = {'motorway', 'motorway_link', 'trunk', 'trunk_link'}
_M_PER_DEG             = 111320.0


def _three_point_kappa(a, b, c):
    """Menger curvature (1/m) of three (lat, lon) points via a local flat
    projection at `b`'s latitude. 0.0 when degenerate."""
    if a is None or b is None or c is None:
        return 0.0
    cos0 = math.cos(math.radians(b[0])) or 1e-9
    ax, ay = a[1] * _M_PER_DEG * cos0, a[0] * _M_PER_DEG
    bx, by = b[1] * _M_PER_DEG * cos0, b[0] * _M_PER_DEG
    cx, cy = c[1] * _M_PER_DEG * cos0, c[0] * _M_PER_DEG
    d_ab = math.hypot(ax - bx, ay - by)
    d_bc = math.hypot(bx - cx, by - cy)
    d_ac = math.hypot(ax - cx, ay - cy)
    if d_ab < 1e-6 or d_bc < 1e-6 or d_ac < 1e-6:
        return 0.0
    area2 = abs((bx - ax) * (cy - ay) - (cx - ax) * (by - ay))
    return 2.0 * area2 / (d_ab * d_bc * d_ac)         # 4·Area / (a·b·c)


def _build_chains_and_kappa(way_records, endpoint_adj, node_arr, blocked_nodes):
    """Build chains of topologically-connected ways and compute curvature κ
    over each chain's whole concatenated geometry.  Returns {node_id → κ}.

    A chain is greedily grown forward + backward from each unvisited seed way.
    Continuation at a way endpoint mirrors the runtime NextWay priority:
    identical `name` → exact `ref` → partial `ref` → bearing continuity.  The
    first tier with exactly one one-way-consistent candidate continues the
    chain; ≥2 candidates in a tier is a true junction and terminates it.
    `*_link` ramps are transparent — never a candidate, so a slip-road peeling
    off a through-road does not fork the chain.  A chain also terminates at a
    σ-class change (so each chain has a single Gaussian σ) and at a road-
    importance change (so a minor road never absorbs a major one).

    Nodes in `blocked_nodes` (≥3-way junctions and dead ends — see
    _blocked_kappa_nodes) stay in the geometry that feeds the smoothing but
    receive no κ of their own.

    Seeds are iterated least-important road type first, way id breaking ties,
    so a node that two chains would both write ends up holding the more
    important road's κ.  Candidate sets are sorted — fully deterministic.

    ver4:
      • A candidate that reverses the chain (`_is_u_turn`) is dropped before the
        tiers, so the return branch at an island's rejoin node no longer makes
        the onward road look ambiguous.
      • `visited` holds (way, direction). Seeds are still only ways no chain has
        used. A chain that contains a one-way way may extend into a two-way way
        already used by another chain, in the opposite direction only, while its
        run of such reused ways at that end is shorter than `_REUSE_BUDGET_M`.
        The concatenated geometry is cropped to that budget around the chain's
        own ways, and reused nodes only fill κ that is still missing
        (`setdefault`), so they never overwrite the first chain's values.
    """
    from mapd_sim import Position, get_curvatures, get_average_curvatures

    CURVATURE_NOISE_FLOOR = 1e-6
    DROP_PER_END          = 2          # L⁴ + 3-pt-MA natural endpoint drop

    ids  = node_arr['id']
    lats = node_arr['lat']
    lons = node_arr['lon']

    def _coord(nid):
        i = int(np.searchsorted(ids, nid))
        if 0 <= i < len(ids) and ids[i] == nid:
            return (float(lats[i]), float(lons[i]))
        return None

    def _emitted(way_id, flip):
        refs = way_records[way_id][_WR_REFS]
        return tuple(reversed(refs)) if flip else refs

    def _way_length_m(way_id):
        refs = way_records[way_id][_WR_REFS]
        total = 0.0
        prev = _coord(refs[0])
        for r in refs[1:]:
            c = _coord(r)
            if prev is not None and c is not None:
                cos0 = math.cos(math.radians(c[0]))
                total += math.hypot((c[1] - prev[1]) * _M_PER_DEG * cos0,
                                    (c[0] - prev[0]) * _M_PER_DEG)
            prev = c
        return total

    def _is_u_turn(cur_id, cur_flip, cid, flip_c, forward):
        """True if continuing from the current way into candidate `cid` reverses.

        Two tests: the candidate's far end is the current way's far end (the twin
        branch round an island), or the turn at the junction exceeds
        `_U_TURN_MAX_DEG`. Degenerate geometry (coincident nodes) is not a U-turn."""
        cur_emit = _emitted(cur_id, cur_flip)
        cemit    = _emitted(cid, flip_c)
        cur_far  = cur_emit[0]  if forward else cur_emit[-1]
        cand_far = cemit[-1]    if forward else cemit[0]
        if cur_far == cand_far:
            return True
        junc  = cur_emit[-1] if forward else cur_emit[0]
        prev2 = cur_emit[-2] if forward else cur_emit[1]
        nxt2  = cemit[1]     if forward else cemit[-2]
        a, b, c = _coord(prev2), _coord(junc), _coord(nxt2)
        if a is None or b is None or c is None:
            return False
        cos0 = math.cos(math.radians(b[0])) or 1e-9
        # direction of travel in chain order: in = a→b, out = b→c (forward);
        # extending the head walks the chain backwards, which mirrors both
        # vectors and leaves the angle between them unchanged.
        ix, iy = (b[1] - a[1]) * cos0, (b[0] - a[0])
        ox, oy = (c[1] - b[1]) * cos0, (c[0] - b[0])
        ni, no = math.hypot(ix, iy), math.hypot(ox, oy)
        if ni < 1e-12 or no < 1e-12:
            return False
        return _vec_angle_deg((ix / ni, iy / ni), (ox / no, oy / no)) > _U_TURN_MAX_DEG

    def _tier_strength(rec_a, rec_b):
        """How strongly way `rec_b` continues way `rec_a` by tags alone:
        3 same name, 2 same ref, 1 a shared ref token, 0 none (bearing only)."""
        if rec_a[_WR_NAME] and rec_b[_WR_NAME] == rec_a[_WR_NAME]:
            return 3
        if rec_a[_WR_REF] and rec_b[_WR_REF] == rec_a[_WR_REF]:
            return 2
        ta = {t.strip() for t in rec_a[_WR_REF].split(';') if t.strip()}
        if ta & {t.strip() for t in rec_b[_WR_REF].split(';') if t.strip()}:
            return 1
        return 0

    def _has_stronger_partner(cur_id, pick_id, junction, strength, chain_sigma, chain_rank):
        """True if way `pick_id` continues some OTHER way at `junction` by a
        stronger tag tier than `strength` (the tier it matched `cur_id` on).

        Greedy chaining otherwise lets whichever chain is seeded first take a way
        through the weak bearing tier, stranding that way's real same-name
        partner. A partner reached by a U-turn from `pick_id` (an island's twin
        branch) does not count."""
        if strength >= 3:
            return False
        prec = way_records[pick_id]
        p_legs = _legs_at_node(prec, junction, _coord)
        for yid in sorted(set(endpoint_adj.get(junction, ()))):
            if yid in (cur_id, pick_id):
                continue
            yrec = way_records.get(yid)
            if yrec is None or yrec[_WR_HW].endswith('_link'):
                continue
            if (_sigma_for_highway(yrec[_WR_HW]) != chain_sigma
                    or _importance_for_highway(yrec[_WR_HW]) != chain_rank):
                continue
            if _tier_strength(prec, yrec) <= strength:
                continue
            y_legs = _legs_at_node(yrec, junction, _coord)
            if (len(p_legs) == 1 and len(y_legs) == 1
                    and _vec_angle_deg(p_legs[0], y_legs[0]) < 180.0 - _U_TURN_MAX_DEG):
                continue                       # same side: pick → y is a U-turn
            return True
        return False

    def _pick(cur_id, cur_flip, junction, visited, chain_sigma, chain_rank, forward,
              used, chain_wids, allow_reuse, chain_nodes):
        """Return (next_way_id, next_flip) to extend into, or None to stop.
        `forward` True extends the chain tail, False extends the head.

        ver4: `visited` holds (way_id, flip); `used` holds way ids any chain has
        taken. A used way is a candidate only when `allow_reuse` and only in a
        direction not yet visited. A candidate that would repeat a node already in
        the chain (`chain_nodes`) is dropped, so the chain stops short of closing a
        ring instead of losing all its κ to the ring check. A pick made on a weak
        tier is refused when the picked way has a stronger partner at the junction
        (`_has_stronger_partner`)."""
        cur = way_records[cur_id]
        cands = []
        for cid in sorted(set(endpoint_adj.get(junction, ()))):
            if cid == cur_id or cid in chain_wids:
                continue
            if cid in used and not allow_reuse:
                continue
            crec = way_records.get(cid)
            if crec is None:
                continue
            crefs    = crec[_WR_REFS]
            at_first = (crefs[0]  == junction)
            at_last  = (crefs[-1] == junction)
            if at_first == at_last:            # touches at neither, or both (loop)
                continue
            if any(r in chain_nodes for r in crefs if r != junction):
                continue                       # would close a ring
            if crec[_WR_HW].endswith('_link'):  # ramps are transparent
                continue
            if _sigma_for_highway(crec[_WR_HW]) != chain_sigma:
                continue
            # road importance: ranks are unique per tag, so this holds a chain
            # to a single highway tag — a minor road can never absorb a more
            # important way and stamp its κ onto it.  Stricter than the σ gate
            # above: residential↔unclassified share σ but not a rank, so they
            # no longer merge into one chain.
            if _importance_for_highway(crec[_WR_HW]) != chain_rank:
                continue
            # orient so the junction lands at the chain-facing end of `crec`
            flip_c = (not at_first) if forward else (not at_last)
            # one-way: a oneway way may only be traversed in native node order
            if crec[_WR_ONEWAY] and flip_c:
                continue
            if (cid, flip_c) in visited:
                continue
            if _is_u_turn(cur_id, cur_flip, cid, flip_c, forward):
                continue
            cands.append((cid, flip_c, crec))
        if not cands:
            return None

        cur_emit = _emitted(cur_id, cur_flip)
        prev2    = cur_emit[-2] if forward else cur_emit[1]
        c_prev2  = _coord(prev2)
        c_junc   = _coord(junction)
        kappa_max = (_BEARING_KAPPA_MAX_HW if cur[_WR_HW] in _FREEWAY_HW
                     else _BEARING_KAPPA_MAX)

        def _bearing_ok(cid, flip_c):
            cemit = _emitted(cid, flip_c)
            nxt2  = cemit[1] if forward else cemit[-2]
            return _three_point_kappa(c_prev2, c_junc, _coord(nxt2)) <= kappa_max

        cur_name, cur_ref = cur[_WR_NAME], cur[_WR_REF]
        cur_tokens = {t.strip() for t in cur_ref.split(';') if t.strip()}

        def _tier_name(crec):
            return bool(cur_name) and crec[_WR_NAME] == cur_name

        def _tier_ref(crec):
            return bool(cur_ref) and crec[_WR_REF] == cur_ref

        def _tier_partial(crec):
            return bool(cur_tokens & {t.strip()
                                      for t in crec[_WR_REF].split(';') if t.strip()})

        def _choose(cset):
            """('pick', (cid, flip), strength) | ('stop', None, -1) for ambiguity
            | ('none', None, -1). strength: 3 name, 2 ref, 1 partial ref, 0 bearing."""
            for strength, tier in ((3, _tier_name), (2, _tier_ref), (1, _tier_partial)):
                matched = [(cid, fc) for (cid, fc, crec) in cset if tier(crec)]
                if len(matched) == 1:
                    return 'pick', matched[0], strength
                if len(matched) >= 2:
                    return 'stop', None, -1    # ambiguous → true junction
            matched = [(cid, fc) for (cid, fc, _crec) in cset if _bearing_ok(cid, fc)]
            if len(matched) == 1:
                return 'pick', matched[0], 0
            return ('stop' if matched else 'none'), None, -1

        # ver4: unused ways decide first, exactly as in ver3b. A reversed (used) way
        # is considered only when no unused way matched any tier, so reuse can never
        # end a chain that ver3b would have continued.
        fresh = [c for c in cands if c[0] not in used]
        status, pick, strength = _choose(fresh)
        if status == 'none':
            status, pick, strength = _choose([c for c in cands if c[0] in used])
        if status != 'pick':
            return None
        if _has_stronger_partner(cur_id, pick[0], junction, strength,
                                 chain_sigma, chain_rank):
            return None
        return pick

    chain_kappa = {}
    visited     = set()      # ver4: (way_id, flip) pairs
    used        = set()      # ver4: way ids taken by any chain, either direction
    n_chains    = 0
    n_multi     = 0
    n_short     = 0      # chains too short for the L⁴ pipeline (< 5 nodes)
    n_ring      = 0      # chains skipped — a node id repeats (ring / self-touch)
    n_blocked   = 0      # κ values discarded at junction / dead-end nodes
    n_reuse_chains = 0   # ver4: chains that ran a used way in reverse
    n_reused_ways  = 0   # ver4: reversed way traversals, summed over chains
    n_filled       = 0   # ver4: κ values a reused node supplied that were missing

    # Least important road type first, way id breaking ties.  Ascending
    # importance means a more important road's chain is built later, so its κ
    # is the value left in chain_kappa wherever two chains touch a node.
    seed_order = sorted(
        way_records.keys(),
        key=lambda wid: (_importance_for_highway(way_records[wid][_WR_HW]), wid))

    for seed in seed_order:
        if seed in used:
            continue
        chain       = collections.deque([(seed, False)])
        chain_wids  = {seed}
        chain_nodes = set(way_records[seed][_WR_REFS])
        reused      = set()            # way ids this chain runs in reverse
        visited.add((seed, False))
        used.add(seed)
        chain_sigma = _sigma_for_highway(way_records[seed][_WR_HW])
        chain_rank  = _importance_for_highway(way_records[seed][_WR_HW])
        has_oneway  = way_records[seed][_WR_ONEWAY]

        def _extend(forward):
            """Grow one end until no candidate continues it or the reuse budget
            at that end is spent. Returns True if the chain gained a one-way way."""
            nonlocal has_oneway
            gained_oneway = False
            reuse_run = 0.0
            while True:
                cur_id, cur_flip = chain[-1] if forward else chain[0]
                emit = _emitted(cur_id, cur_flip)
                junction = emit[-1] if forward else emit[0]
                allow_reuse = has_oneway and reuse_run < _REUSE_BUDGET_M
                nxt = _pick(cur_id, cur_flip, junction, visited, chain_sigma,
                            chain_rank, forward, used, chain_wids, allow_reuse,
                            chain_nodes)
                if nxt is None:
                    break
                wid = nxt[0]
                if forward:
                    chain.append(nxt)
                else:
                    chain.appendleft(nxt)
                chain_wids.add(wid)
                chain_nodes.update(way_records[wid][_WR_REFS])
                visited.add(nxt)
                if wid in used:
                    reused.add(wid)
                    reuse_run += _way_length_m(wid)
                else:
                    used.add(wid)
                    reuse_run = 0.0
                    if way_records[wid][_WR_ONEWAY] and not has_oneway:
                        has_oneway = gained_oneway = True
            return gained_oneway

        _extend(True)                  # tail
        if _extend(False):             # head; a one-way way picked up here
            _extend(True)              # unlocks reuse at the tail too

        n_chains += 1
        if len(chain) > 1:
            n_multi += 1
        if reused:
            n_reuse_chains += 1
            n_reused_ways  += len(reused)
        if n_chains % 50000 == 0:
            print(f"    chains: {n_chains:,}  kappa-nodes: {len(chain_kappa):,}",
                  flush=True)

        # concatenate node ids — drop each way's first node (shared junction)
        concat = []
        for idx, (wid, flip) in enumerate(chain):
            emit = _emitted(wid, flip)
            concat.extend(emit if idx == 0 else emit[1:])

        # ver4: nodes on a reversed (reused) way, including its end nodes, belong to
        # the chain that used it first.
        reused_nodes = set()
        for wid in reused:
            reused_nodes.update(way_records[wid][_WR_REFS])

        if len(concat) < 2 * DROP_PER_END + 1:        # too short for the L⁴ pipeline
            n_short += 1
            continue
        if len(concat) != len(set(concat)):           # ring / self-touching — skip κ
            n_ring += 1
            continue

        positions = []
        for nid in concat:
            c = _coord(nid)
            if c is None:
                positions = None
                break
            positions.append(Position(lat=c[0], lon=c[1]))
        if positions is None:
            continue

        if reused:
            # Crop reused tails to _REUSE_BUDGET_M of path beyond the chain's own
            # nodes: enough context for σ ≤ 30 m smoothing and ≤ 150 m triplet
            # chords, without paying O(n²) smoothing for a whole reused road.
            own = [i for i, nid in enumerate(concat) if nid not in reused_nodes]
            if not own:
                continue
            first, last = own[0], own[-1]
            lo, run = first, 0.0
            while lo > 0 and run < _REUSE_BUDGET_M:
                run += positions[lo].distance_to(positions[lo - 1])
                lo -= 1
            hi, run = last, 0.0
            while hi < len(concat) - 1 and run < _REUSE_BUDGET_M:
                run += positions[hi].distance_to(positions[hi + 1])
                hi += 1
            concat    = concat[lo:hi + 1]
            positions = positions[lo:hi + 1]
            if len(concat) < 2 * DROP_PER_END + 1:
                n_short += 1
                continue

        curvs = get_curvatures(positions, sigma=chain_sigma)
        curvs = get_average_curvatures(curvs)
        for c in curvs:
            nid = concat[int(c["orig_idx"])]
            if nid in blocked_nodes:      # ≥3-way junction or dead end → no κ
                n_blocked += 1
                continue
            k = float(c["curvature"])
            if k > CURVATURE_NOISE_FLOOR:
                if nid in reused_nodes:
                    if nid not in chain_kappa:
                        chain_kappa[nid] = k
                        n_filled += 1
                else:
                    chain_kappa[nid] = k

    print(f"  chains: {n_chains:,} ({n_multi:,} multi-way)  "
          f"|  kappa-nodes: {len(chain_kappa):,}  "
          f"|  skipped: {n_short:,} short + {n_ring:,} ring  "
          f"|  kappa blocked at {n_blocked:,} junction/dead-end nodes", flush=True)
    print(f"  reverse reuse: {n_reuse_chains:,} chains ran {n_reused_ways:,} used ways "
          f"in reverse  |  {n_filled:,} missing kappa values filled", flush=True)
    return chain_kappa


# ── Pass 2: way distributor ──────────────────────────────────────────────────

def _split_way_at_interior_hazards(nodes, base_meta, chain_kappa):
    """Return one way_data dict per sub-way after splitting at every hazard
    that sits at an interior node index.

    The Go runtime's NodeHazardAtJunction() reads only the first/last node of
    each way.  By splitting we promote every hazard to a sub-way endpoint:
    the hazard node becomes nodes[-1] of one sub-way AND nodes[0] of the
    next, so it is visible regardless of approach direction.  Hazards already
    at index 0 or len-1 of the input do not trigger a split.

    Each sub-way inherits all metadata from base_meta and gets its own bbox
    computed from its node coordinates.

    ver2 — κ is NOT computed here. It is looked up from `chain_kappa`, the
    global {node_id → κ} dict built in Pass 1.6 over whole way-chains. A curve
    spanning a way (or sub-way) boundary therefore keeps its real curvature;
    splitting only slices an already-computed chain-wide κ sequence.

    Input `nodes` is a list of (lat, lon, haz, node_id) 4-tuples. Emitted
    sub-way nodes are (lat, lon, haz, curv) 4-tuples; the writer (_write_tiles)
    unpacks them accordingly. A node absent from `chain_kappa` emits κ = 0.0
    (chain endpoint / boundary / short isolated way) → runtime live-fallback.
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

    results = []
    for seg in out_segments:
        if len(seg) < 2:
            continue
        seg_lats = [p[0] for p in seg]
        seg_lons = [p[1] for p in seg]

        # Re-pack: (lat, lon, haz, node_id) → (lat, lon, haz, curv). κ comes
        # from the chain-wide Pass 1.6 result; nodes not in chain_kappa emit
        # 0.0 (chain-endpoint drop, or a short isolated way) → runtime live
        # fallback. The tile writer expects the 4-tuple (lat, lon, haz, curv).
        seg_with_curv = [
            (lat, lon, haz, chain_kappa.get(node_id, 0.0))
            for (lat, lon, haz, node_id) in seg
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

    def __init__(self, node_arr, tagged_nodes, t_junction_stems, chain_kappa):
        super().__init__()
        self._node_arr    = node_arr
        self._tagged      = tagged_nodes
        self._tj_stems    = t_junction_stems   # node_id → stem road_key string
        self._chain_kappa = chain_kappa        # ver2: node_id → chain-computed κ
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

        # Build the per-node list (lat, lon, hazard_str, node_id).
        # Member-node hazards come from the exact node-ID match against
        # tagged_nodes (stop, give_way, level_crossing, etc).  A T-Junction
        # hazard is added only for the *stem* way at a junction node — the
        # stem road_key was decided during pass 1.5 — so the through-road
        # segments that share the same node are not slowed.  Standalone
        # hazard nodes not referenced by any way are intentionally ignored.
        # The OSM node id is carried so _split_way_at_interior_hazards can
        # look each node's κ up from the Pass-1.6 chain_kappa dict.
        tagged       = self._tagged
        tj_stems     = self._tj_stems
        way_road_key = _t_junction_road_key(w.tags)
        nodes        = []
        for i in range(len(refs)):
            ref = int(refs[i])
            haz = tagged.get(ref, '')
            if not haz and tj_stems.get(ref) == way_road_key:
                haz = _T_JUNCTION_HAZARD
            nodes.append((float(lats[i]), float(lons[i]), haz, ref))

        tags = w.tags
        try:
            lanes = min(255, int(tags.get('lanes') or 0))
        except (ValueError, TypeError):
            lanes = 0

        base_meta = {
            'way_id':           w.id,                  # tile order only, not written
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
        # tile(s) its own bbox overlaps.  κ is looked up per node from the
        # Pass-1.6 chain_kappa dict — splitting only slices it.
        sub_ways = _split_way_at_interior_hazards(nodes, base_meta, self._chain_kappa)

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

def _write_tiles(areas, output_dir, schema, merge_order=None):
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

        ways     = _settle_merges(ways, merge_order or {})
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
    # Windows consoles are often cp1252; avoid UnicodeEncodeError on status lines.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass

    pbf_path   = _get_pbf_path()
    output_dir = os.path.join(os.path.dirname(os.path.abspath(pbf_path)), "offline")

    print(f"PBF  : {pbf_path}")
    print(f"Tiles: {output_dir}")
    print()

    schema = _load_schema()

    # ── Pass 1: collect node coordinates ────────────────────────────────────
    t0 = time.time()
    print("Pass 1: collecting node coordinates ...")
    collector = _NodeCollector()
    collector.apply_file(pbf_path)
    node_arr = collector.build_array()
    t1 = time.time()
    print(f"  {len(node_arr):,} nodes  |  {len(collector.tagged_nodes):,} hazard nodes  "
          f"|  array {len(node_arr) * 16 / 1e9:.2f} GB  |  {t1 - t0:.0f}s\n")

    tagged_nodes = collector.tagged_nodes
    del collector   # free the collector wrapper now that we've handed off the dict

    # ── Pass 1.5: T-junction detection + way-graph over drivable ways ───────
    print("Pass 1.5: scanning ways for T-junctions ...")
    scanner = _JunctionScanner()
    scanner.apply_file(pbf_path)
    # ver4: island / carriageway-split nodes — never a T, never blocked from κ.
    island_nodes = _island_split_nodes(scanner.junction_info, scanner.way_records,
                                       scanner.endpoint_adj, node_arr,
                                       scanner.link_nodes, scanner.roundabout_nodes)
    t_junction_stems = _detect_t_junctions(scanner.junction_info, scanner._key_id,
                                           scanner.link_nodes, scanner.roundabout_nodes,
                                           island_nodes)
    # ver3: additional reject — a shared road identifier across >2 ways at the node
    # means this is a carriageway split / fork, not a T-junction.
    n_tj_raw = len(t_junction_stems)
    t_junction_stems, tj_rejects = _reject_t_junctions_by_tag_repeat(
        t_junction_stems, scanner.way_records)
    n_tj_after_tags = len(t_junction_stems)
    # ver3: geometry verify — through-road almost straight; else re-pick stem at
    # ~90° to the best straight pair (or reject).
    t_junction_stems, tj_geom = _verify_t_junctions_geometry(
        t_junction_stems, scanner.way_records, node_arr)
    # Nodes excluded from the κ pass: ≥3-way junctions and dead ends.  Derived
    # from junction_info, which is then released — Pass 1.6 does not need it.
    kappa_blocked        = _blocked_kappa_nodes(scanner.junction_info, island_nodes)
    scanner.junction_info = None
    n_road_keys      = len(scanner._key_id)
    n_drivable       = scanner.n_ways
    n_link_nodes     = len(scanner.link_nodes)
    t1b = time.time()
    print(f"  {n_drivable:,} drivable ways  |  {n_road_keys:,} unique road identifiers  "
          f"|  {n_link_nodes:,} *_link-touched nodes  "
          f"|  {len(scanner.roundabout_nodes):,} loop-junction nodes (excluded)  "
          f"|  {len(island_nodes):,} island-split nodes (excluded, kappa kept)  "
          f"|  {n_tj_raw:,} T-junction candidates - {len(tj_rejects):,} tag-repeat "
          f"rejects = {n_tj_after_tags:,}  "
          f"|  geometry: {tj_geom['ok']:,} ok, {tj_geom['reassigned']:,} reassigned, "
          f"{tj_geom['rejected']:,} rejected -> {len(t_junction_stems):,} stem-tagged  "
          f"|  {len(kappa_blocked):,} nodes blocked from kappa  "
          f"|  {t1b - t1:.0f}s")
    if tj_rejects:
        by_field = collections.Counter(f for f, _v, _n in tj_rejects.values())
        print("  tag-repeat rejects by field: "
              + ", ".join(f"{f}={by_field[f]:,}" for f in _TAG_REPEAT_FIELDS
                          if by_field[f]))
        for nid, (f, v, n) in list(sorted(tj_rejects.items()))[:5]:
            print(f"    e.g. node {nid}: {f}={v!r} on {n} ways")
    print()

    # ── Pass 1.6: build way-chains and compute κ across way boundaries ──────
    print("Pass 1.6: building way-chains and computing curvature ...")
    chain_kappa = _build_chains_and_kappa(scanner.way_records,
                                          scanner.endpoint_adj, node_arr,
                                          kappa_blocked)
    merge_order = _merge_order(scanner.way_records, scanner.endpoint_adj, node_arr)
    print(f"  carriageway merges: {len(merge_order):,} return ways ordered after the road ahead")
    del scanner       # free junction_info / way_records / endpoint_adj
    t1c = time.time()
    print(f"  {t1c - t1b:.0f}s\n")

    # ── Pass 2: distribute ways into tile areas ──────────────────────────────
    print("Pass 2: distributing ways to tiles ...")
    distributor = _WayDistributor(node_arr, tagged_nodes, t_junction_stems, chain_kappa)
    distributor.apply_file(pbf_path)
    t2 = time.time()
    print(f"  {distributor.n_ways:,} ways  ({distributor.n_subways:,} sub-ways after hazard splits)  "
          f"->  {len(distributor.areas):,} non-empty tiles  |  {t2 - t1c:.0f}s\n")

    del node_arr  # free before write phase to reduce peak RAM

    # ── Write tiles ──────────────────────────────────────────────────────────
    print("Writing tiles ...")
    n_written, total_bytes = _write_tiles(distributor.areas, output_dir, schema,
                                          merge_order)
    t3 = time.time()

    print(f"\nDone - {n_written:,} tiles, {total_bytes / 1e6:.1f} MB  "
          f"({t3 - t2:.0f}s write, {t3 - t0:.0f}s total)")
    print(f"Output: {output_dir}")
    print()
    print("To deploy to comma4:")
    print(f"  rsync -av {output_dir}/ comma4:/data/media/0/osm/offline/")


if __name__ == '__main__':
    main()
