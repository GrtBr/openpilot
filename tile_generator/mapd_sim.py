#!/usr/bin/env python3
"""
mapd drive simulator

Walks through a GPS drive log chronologically and simulates what the mapd
curvature algorithm would have produced at each moment — as if mapd was
running in real-time on the device.

For each GPS sample (default every 2 seconds), the simulator:
  1. Matches current GPS position + heading to the nearest OSM way
  2. Extracts the sequence of OSM nodes ahead on the route (up to 800 m)
  3. Runs the L⁴+Gaussian curvature algorithm on those nodes
  4. Records computed velocity targets

Usage:
  mapd_sim.py --log /path/to/comma_logs/drive_96 --output /tmp/drive_96_sim.html
  mapd_sim.py --log /path/to/drive_dir --interval 1.0 --lookahead 1000

Output HTML layers (all toggleable):
  • GPS trace (actual path driven)
  • SCC-Map state trace (colored by state: gray/yellow/orange/purple)
  • Logged vTarget (device log, state=turning)
  • Simulated velocity targets — color-coded:
      ■ green  ≥ 120 km/h   (no intervention expected)
      ■ yellow ~ 80 km/h
      ■ orange ~ 50 km/h
      ■ red    ~ 30 km/h
      ■ dark-red ≤ 20 km/h  (sharp corner)
    Marker size: larger = slower = more safety-critical
"""

import argparse
import bisect
import glob
import hashlib
import json
import math
import os
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass

import folium
import requests


# ── Algorithm constants (must match mapd_source/math.go) ─────────────────────

MAP_CURVE_TARGET_LAT_A = 2.5   # m/s²  (was 2.0 then 3.0 — settled on 2.5 on 2026-05-15)
EARTH_RADIUS = 6373000          # m
MAX_CHORD_SPACING = 150.0       # m — chord cap for L⁴ triplets
MAX_TRIPLET_WIDTH = 3
GAUSS_SIGMA = 25.0              # m — arc-length σ for Gaussian pre-smoothing

# Simulation parameters
LOOKAHEAD_M = 800.0             # m — how far ahead to compute targets
MAX_WAY_SNAP_DIST = 40.0        # m — max GPS → OSM way snap distance
MAX_WAY_CHAINS = 5              # max ways to chain per look-ahead

OVERPASS_SERVERS = [
    "https://overpass-api.de/api/interpreter",
    "https://lz4.overpass-api.de/api/interpreter",
    "https://z.overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
]


# ── Data class ────────────────────────────────────────────────────────────────

@dataclass
class Position:
    lat: float
    lon: float

    def distance_to(self, other: "Position") -> float:
        lat1, lon1 = math.radians(self.lat), math.radians(self.lon)
        lat2, lon2 = math.radians(other.lat), math.radians(other.lon)
        dlat, dlon = lat2 - lat1, lon2 - lon1
        a = math.sin(dlat/2)**2 + math.cos(lat1)*math.cos(lat2)*math.sin(dlon/2)**2
        return EARTH_RADIUS * 2 * math.atan2(math.sqrt(a), math.sqrt(1-a))


# ── Geometry helpers ──────────────────────────────────────────────────────────

def bearing_to(lat1, lon1, lat2, lon2):
    """Compass bearing from point 1 to point 2, degrees [0, 360)."""
    lat1r, lat2r = math.radians(lat1), math.radians(lat2)
    dlon = math.radians(lon2 - lon1)
    x = math.sin(dlon) * math.cos(lat2r)
    y = math.cos(lat1r) * math.sin(lat2r) - math.sin(lat1r) * math.cos(lat2r) * math.cos(dlon)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


def angle_diff(a, b):
    """Absolute angular difference in [0, 180]."""
    d = abs(a - b) % 360
    return d if d <= 180 else 360 - d


def point_to_segment_dist(lat, lon, lat1, lon1, lat2, lon2):
    """
    Perpendicular distance in metres from (lat, lon) to segment (lat1,lon1)→(lat2,lon2).
    Uses local flat-Earth projection around the segment midpoint.
    """
    cos_lat = math.cos(math.radians((lat1 + lat2) / 2))
    m_per_deg_lon = cos_lat * 111320.0
    m_per_deg_lat = 111320.0

    px = (lon - lon1) * m_per_deg_lon
    py = (lat - lat1) * m_per_deg_lat
    dx = (lon2 - lon1) * m_per_deg_lon
    dy = (lat2 - lat1) * m_per_deg_lat

    seg2 = dx * dx + dy * dy
    if seg2 == 0:
        return math.sqrt(px * px + py * py)

    t = max(0.0, min(1.0, (px * dx + py * dy) / seg2))
    return math.sqrt((px - t * dx) ** 2 + (py - t * dy) ** 2)


# ── Curvature algorithm (mirrors mapd_source/math.go + mapd_test.py) ─────────

def smooth_positions(positions, sigma=GAUSS_SIGMA):
    """Gaussian-weighted centroid pre-smoother, σ=`sigma` m arc-length (default GAUSS_SIGMA)."""
    n = len(positions)
    arc = [0.0] * n
    for i in range(1, n):
        arc[i] = arc[i - 1] + positions[i - 1].distance_to(positions[i])
    inv2s2 = 1.0 / (2.0 * sigma ** 2)
    out = []
    for k in range(n):
        wl = wn = ws = 0.0
        for i in range(n):
            d = arc[k] - arc[i]
            w = math.exp(-d * d * inv2s2)
            wl += positions[i].lat * w
            wn += positions[i].lon * w
            ws += w
        out.append(Position(lat=wl / ws, lon=wn / ws))
    return out


def _calc_curv(a, b, c):
    la = a.distance_to(b)
    lb = a.distance_to(c)
    lc = b.distance_to(c)
    if la == 0 or lb == 0 or lc == 0:
        return {"curvature": 0.0, "arc_length": 0.0, "angle": 0.0, "pos": b}
    sp = (la + lb + lc) / 2
    area_sq = sp * (sp - la) * (sp - lb) * (sp - lc)
    if area_sq < 0:
        return {"curvature": 0.0, "arc_length": 0.0, "angle": 0.0, "pos": b}
    area = math.sqrt(area_sq)
    prod = la * lb * lc
    if prod == 0:
        return {"curvature": 0.0, "arc_length": 0.0, "angle": 0.0, "pos": b}
    curv = (4 * area) / prod
    if curv == 0:
        return {"curvature": 0.0, "arc_length": 0.0, "angle": 0.0, "pos": b}
    r = 1.0 / curv
    cos_ang = max(-1.0, min(1.0, (2 * r * r - lb * lb) / (2 * r * r)))
    angle = math.acos(cos_ang)
    return {"curvature": curv, "arc_length": r * angle, "angle": angle, "pos": b}


def get_curvatures(positions, sigma=GAUSS_SIGMA):
    """L⁴-weighted multi-scale curvature with Gaussian pre-smoothing.

    `sigma` (default GAUSS_SIGMA) is threaded through to `smooth_positions`.

    Each returned entry carries an "orig_idx" field — the index `k` of the
    centre position in the *input* `positions` list that this entry was
    computed from. Because entries are dropped when no triplet width has a
    chord ≤ MAX_CHORD_SPACING (`total_w == 0`), the output is NOT 1:1 with
    the interior input range; callers that need original-index mapping
    must read `entry["orig_idx"]` instead of assuming `entry i ↔ input i+1`.
    """
    if len(positions) < 3:
        return []
    positions = smooth_positions(positions, sigma=sigma)
    result = []
    for k in range(1, len(positions) - 1):
        total_w = total_c = 0.0
        base = None
        for w in range(1, MAX_TRIPLET_WIDTH + 1):
            i, j = k - w, k + w
            if i < 0 or j >= len(positions):
                break
            chord = positions[i].distance_to(positions[j])
            if chord > MAX_CHORD_SPACING:
                break
            c = _calc_curv(positions[i], positions[k], positions[j])
            if w == 1:
                base = c
            wt = chord ** 4
            total_w += wt
            total_c += c["curvature"] * wt
        if total_w > 0:
            entry = dict(base)
            entry["curvature"] = total_c / total_w
            entry["orig_idx"]  = k          # 1-based-from-input via loop var k
            result.append(entry)
    return result


def get_average_curvatures(curvatures):
    """3-point arc-length-weighted moving average (mirrors GetAverageCurvatures).

    The averaged entry uses the middle-triplet (`b`) values for `pos` and
    `orig_idx` (centred-averaging convention). If input entries carry an
    `orig_idx` (added by `get_curvatures`), the averaged entry's
    `orig_idx` is the middle entry's — so callers that need to map output
    back to the original positions list keep working under filtering.
    """
    if len(curvatures) < 3:
        return curvatures
    result = []
    for i in range(len(curvatures) - 2):
        a, b, c = curvatures[i], curvatures[i + 1], curvatures[i + 2]
        total = a["arc_length"] + b["arc_length"] + c["arc_length"]
        if total == 0:
            result.append(dict(c))
            continue
        avg = (a["curvature"] * a["arc_length"] +
               b["curvature"] * b["arc_length"] +
               c["curvature"] * c["arc_length"]) / total
        entry = {
            "curvature": avg,
            "arc_length": total / 3,
            "angle": (a["angle"] + b["angle"] + c["angle"]) / 3,
            "pos": b["pos"],
        }
        if "orig_idx" in b:
            entry["orig_idx"] = b["orig_idx"]
        result.append(entry)
    return result


def get_target_velocities(curvatures):
    """v = sqrt(lat_a / curvature) for each non-zero curvature entry."""
    out = []
    for c in curvatures:
        if c["curvature"] <= 0:
            continue
        v = math.sqrt(MAP_CURVE_TARGET_LAT_A / c["curvature"])
        out.append({"pos": c["pos"], "velocity": v})
    return out


# ── Map matching ───────────────────────────────────────────────────────────────

def find_nearest_way(lat, lon, car_bearing, ways):
    """
    Match (lat, lon) + car_bearing to the nearest OSM way segment.
    Prefers bearing-aligned segments (within ±80°).
    Returns (way_idx, ahead_node_idx, forward:bool) or None.
    """
    best_dist = MAX_WAY_SNAP_DIST
    best = None

    for wi, way in enumerate(ways):
        pts = way["positions"]
        for i in range(len(pts) - 1):
            d = point_to_segment_dist(lat, lon,
                                      pts[i].lat, pts[i].lon,
                                      pts[i + 1].lat, pts[i + 1].lon)
            if d >= best_dist:
                continue

            seg_bearing = bearing_to(pts[i].lat, pts[i].lon,
                                     pts[i + 1].lat, pts[i + 1].lon)
            diff_fwd = angle_diff(car_bearing, seg_bearing)
            diff_rev = angle_diff(car_bearing, (seg_bearing + 180) % 360)

            if diff_fwd <= diff_rev and diff_fwd < 80:
                best_dist = d
                best = (wi, i + 1, True)   # next node in fwd direction is i+1
            elif diff_rev < diff_fwd and diff_rev < 80:
                best_dist = d
                best = (wi, i, False)      # next node in rev direction is i

    return best


def build_route_ahead(ways, way_idx, start_node, forward, max_dist=LOOKAHEAD_M):
    """
    Collect OSM nodes from start_node forward along the route, crossing way
    boundaries where they share endpoints (within 2 m tolerance).
    Returns list of Position objects up to max_dist total arc length.
    """
    nodes = []
    dist_acc = 0.0
    visited = {way_idx}
    cur_way, cur_node, cur_fwd = way_idx, start_node, forward

    for _chain in range(MAX_WAY_CHAINS):
        pts = ways[cur_way]["positions"]

        if cur_fwd:
            idx_range = range(cur_node, len(pts))
        else:
            idx_range = range(cur_node, -1, -1)

        for i in idx_range:
            if nodes:
                seg = nodes[-1].distance_to(pts[i])
                if dist_acc + seg > max_dist:
                    return nodes
                dist_acc += seg
            nodes.append(pts[i])

        if dist_acc >= max_dist or not nodes:
            break

        # Find connecting way at the current endpoint
        endpoint = nodes[-1]

        # Compute current travel bearing at the endpoint
        if len(nodes) >= 2:
            ep_bear = bearing_to(nodes[-2].lat, nodes[-2].lon,
                                 nodes[-1].lat, nodes[-1].lon)
        else:
            break

        next_way = next_node_i = next_fwd_v = None
        best_diff = 80.0

        for wi, w2 in enumerate(ways):
            if wi in visited:
                continue
            p2 = w2["positions"]
            if len(p2) < 2:
                continue

            # Check if w2 starts at endpoint (forward chain)
            if endpoint.distance_to(p2[0]) < 2.0:
                cb = bearing_to(p2[0].lat, p2[0].lon, p2[1].lat, p2[1].lon)
                diff = angle_diff(ep_bear, cb)
                if diff < best_diff:
                    best_diff = diff
                    next_way, next_node_i, next_fwd_v = wi, 1, True

            # Check if w2 ends at endpoint (reverse chain)
            if endpoint.distance_to(p2[-1]) < 2.0:
                cb = bearing_to(p2[-1].lat, p2[-1].lon, p2[-2].lat, p2[-2].lon)
                diff = angle_diff(ep_bear, cb)
                if diff < best_diff:
                    best_diff = diff
                    next_way, next_node_i, next_fwd_v = wi, len(p2) - 2, False

        if next_way is None:
            break

        visited.add(next_way)
        cur_way, cur_node, cur_fwd = next_way, next_node_i, next_fwd_v

    return nodes


# ── Colour coding ─────────────────────────────────────────────────────────────

def speed_to_color(v_kmh):
    """
    Dark-red (0) → red → orange → yellow → green (≥120 km/h).
    Three-stop RGB gradient: t=0 slow → t=1 fast.
    """
    t = max(0.0, min(1.0, float(v_kmh) / 120.0))

    if t < 0.5:
        s = t * 2                                   # 0→1 for dark-red → orange
        r = int(0x8b + (0xff - 0x8b) * s)           # 139→255
        g = int(0x00 + 0x88 * s)                    # 0→136
        b = 0
    else:
        s = (t - 0.5) * 2                           # 0→1 for orange → green
        r = int(0xff * (1.0 - s))                   # 255→0
        g = int(0x88 + (0xcc - 0x88) * s)           # 136→204
        b = 0

    return f"#{r:02x}{g:02x}{b:02x}"


def speed_to_radius(v_kmh):
    """Larger circle for slower (more dangerous) targets."""
    return max(4, min(14, int(14 - v_kmh / 12.0)))


# ── Data loading ──────────────────────────────────────────────────────────────

def load_gps_trace(log_path):
    """
    Read liveLocationKalman messages from all .zst/.bz2 files under log_path.
    Returns [(Position, speed_kmh, mono_time_ns), ...] sorted by time.
    """
    sys.path.insert(0, "/home/pi5-ubuntu/Comma/sunnypilot")
    from openpilot.tools.lib.logreader import LogReader

    files = sorted(
        f for pat in ("**/*.zst", "**/*.bz2")
        for f in glob.glob(os.path.join(log_path, pat), recursive=True)
    )
    print(f"Reading {len(files)} log files from {log_path}...")

    trace = []
    for f in files:
        try:
            for msg in LogReader(f):
                if msg.which() == "liveLocationKalman":
                    loc = msg.liveLocationKalman
                    if loc.positionGeodetic.valid and loc.velocityCalibrated.valid:
                        vx = loc.velocityCalibrated.value[0]
                        vy = loc.velocityCalibrated.value[1]
                        trace.append((
                            Position(loc.positionGeodetic.value[0],
                                     loc.positionGeodetic.value[1]),
                            (vx**2 + vy**2) ** 0.5 * 3.6,
                            msg.logMonoTime,
                        ))
        except Exception:
            pass

    trace.sort(key=lambda x: x[2])
    print(f"  Found {len(trace)} GPS points")
    return trace


def load_scc_events(log_path):
    """
    Read all longitudinalPlanSP messages and correlate to GPS positions by timestamp.
    Returns (events_list, t0_ns) where events_list is:
      [{lat, lon, state, v_kmh, t_s}, ...]
    """
    sys.path.insert(0, "/home/pi5-ubuntu/Comma/sunnypilot")
    from openpilot.tools.lib.logreader import LogReader

    files = sorted(
        f for pat in ("**/*.zst", "**/*.bz2")
        for f in glob.glob(os.path.join(log_path, pat), recursive=True)
    )

    gps_tl = []     # (t_ns, lat, lon)
    scc_tl = []     # (t_ns, state, v_target_ms)

    for f in files:
        try:
            for msg in LogReader(f):
                t = msg.logMonoTime
                w = msg.which()
                if w == "liveLocationKalman":
                    loc = msg.liveLocationKalman
                    if loc.positionGeodetic.valid:
                        gps_tl.append((t, loc.positionGeodetic.value[0],
                                       loc.positionGeodetic.value[1]))
                elif w == "longitudinalPlanSP":
                    mp = msg.longitudinalPlanSP.smartCruiseControl.map
                    state = mp.state.raw if hasattr(mp.state, "raw") else int(mp.state)
                    scc_tl.append((t, state, float(mp.vTarget)))
        except Exception:
            pass

    if not gps_tl:
        return [], 0

    gps_tl.sort(key=lambda x: x[0])
    scc_tl.sort(key=lambda x: x[0])
    gps_times = [x[0] for x in gps_tl]
    t0 = gps_times[0]

    events = []
    for t_ns, state, vt in scc_tl:
        idx = min(max(bisect.bisect_left(gps_times, t_ns), 0), len(gps_tl) - 1)
        _, lat, lon = gps_tl[idx]
        events.append({
            "lat": lat, "lon": lon, "state": state,
            "v_kmh": vt * 3.6 if vt < 200 else None,
            "t_s": (t_ns - t0) / 1e9,
        })

    # State summary
    counts = Counter(e["state"] for e in events)
    total = max(sum(counts.values()), 1)
    DT = 0.05
    names = {0: "disabled", 1: "enabled", 2: "turning", 3: "overriding"}
    print(f"  SCC-Map: {len(events)} samples from log")
    for sid, name in names.items():
        n = counts.get(sid, 0)
        s = n * DT
        print(f"    {name:12s}: {int(s//60):2d}m {int(s%60):02d}s ({100*n//total}%)")

    return events, t0


def load_osm_ways(bbox):
    """
    Fetch and cache OSM highway ways in bbox (min_lat, min_lon, max_lat, max_lon).
    Reuses the same /tmp cache as mapd_test.py.
    """
    min_lat, min_lon, max_lat, max_lon = bbox
    cache_key = f"{min_lat:.5f},{min_lon:.5f},{max_lat:.5f},{max_lon:.5f}"
    cache_file = f"/tmp/mapd_osm_{hashlib.md5(cache_key.encode()).hexdigest()}.json"

    if os.path.exists(cache_file):
        print(f"Loading OSM data from cache ({cache_file})...")
        with open(cache_file) as f:
            data = json.load(f)
    else:
        query = f"""
[out:json][timeout:60];
(
  way["highway"~"motorway|trunk|primary|secondary|tertiary|residential|unclassified"]
    ({min_lat},{min_lon},{max_lat},{max_lon});
);
out geom;
"""
        data = None
        for server in OVERPASS_SERVERS:
            try:
                resp = requests.post(server, data={"data": query}, timeout=90)
                resp.raise_for_status()
                data = resp.json()
                print(f"  (used {server})")
                break
            except Exception as e:
                print(f"  {server}: {e}")

        if data is None:
            raise RuntimeError("All Overpass servers failed")

        with open(cache_file, "w") as f:
            json.dump(data, f)
        print(f"  Cached to {cache_file}")

    ways = []
    for elem in data.get("elements", []):
        if elem.get("type") == "way" and "geometry" in elem:
            pts = [Position(n["lat"], n["lon"]) for n in elem["geometry"]]
            if len(pts) >= 3:
                tags = elem.get("tags", {})
                ways.append({
                    "positions": pts,
                    "name": tags.get("name", ""),
                    "highway": tags.get("highway", ""),
                    "maxspeed": tags.get("maxspeed", ""),
                    "osm_id": elem.get("id", ""),
                })

    print(f"  Found {len(ways)} ways")
    return ways


# ── Simulation ────────────────────────────────────────────────────────────────

def run_simulation(gps_trace, ways, interval_s=2.0, lookahead_m=LOOKAHEAD_M):
    """
    Walk the GPS trace at interval_s intervals.
    At each step: map-match → build route ahead → run curvature pipeline → record targets.

    Returns list of dicts: {lat, lon, v_kmh, t_s, v_ego_kmh, d_m}
    Deduplicates by 0.0001° grid (~11 m), keeping the closest-approach observation.
    """
    if not gps_trace:
        return []

    t0_ns = gps_trace[0][2]
    interval_ns = int(interval_s * 1e9)

    seen = {}            # (lat_grid, lon_grid) → best target dict
    n_samples = 0
    n_matched = 0
    prev_t_ns = None
    prev_pos = None

    for pos, speed_kmh, t_ns in gps_trace:
        if prev_t_ns is not None and (t_ns - prev_t_ns) < interval_ns:
            prev_pos = pos
            continue
        prev_t_ns = t_ns
        n_samples += 1
        t_s = (t_ns - t0_ns) / 1e9

        if prev_pos is None:
            prev_pos = pos
            continue

        # Ignore samples with no movement (avoids atan2(0,0) bearing)
        moved = pos.distance_to(prev_pos)
        if moved < 1.0:
            continue

        car_bearing = bearing_to(prev_pos.lat, prev_pos.lon, pos.lat, pos.lon)
        prev_pos = pos

        # Map matching
        match = find_nearest_way(pos.lat, pos.lon, car_bearing, ways)
        if match is None:
            continue
        n_matched += 1

        way_idx, start_node, forward = match

        # Build route nodes ahead
        route_nodes = build_route_ahead(ways, way_idx, start_node, forward, lookahead_m)
        if len(route_nodes) < 3:
            continue

        # Curvature pipeline
        curvatures = get_curvatures(route_nodes)
        avg_curvs = get_average_curvatures(curvatures)
        targets = get_target_velocities(avg_curvs)

        # Record targets
        for tgt in targets:
            d = pos.distance_to(tgt["pos"])
            if d < 5.0:
                continue   # skip targets right at current position

            v_kmh = tgt["velocity"] * 3.6
            gk = (round(tgt["pos"].lat, 4), round(tgt["pos"].lon, 4))

            if gk not in seen or d < seen[gk]["d"]:
                seen[gk] = {
                    "lat": tgt["pos"].lat,
                    "lon": tgt["pos"].lon,
                    "v_kmh": v_kmh,
                    "t_s": t_s,
                    "v_ego_kmh": speed_kmh,
                    "d": d,
                }

    pct = 100 * n_matched // max(n_samples, 1)
    print(f"  Simulation: {n_samples} samples, {n_matched} way-matched ({pct}%), "
          f"{len(seen)} unique targets")
    return list(seen.values())


# ── HTML generation ───────────────────────────────────────────────────────────

_SCC_COLOR = {0: "#888888", 1: "#ffcc00", 2: "#ff6600", 3: "#9933cc"}
_SCC_NAME  = {0: "disabled", 1: "enabled", 2: "turning", 3: "overriding"}


def generate_html(gps_trace, scc_events, sim_targets, ways, output_path, log_name=""):
    """
    Build a folium HTML map with five toggleable layers.
    """
    if not gps_trace:
        print("No GPS trace — cannot generate map.")
        return

    lats = [p.lat for p, _, _ in gps_trace]
    lons = [p.lon for p, _, _ in gps_trace]
    centre = [sum(lats) / len(lats), sum(lons) / len(lons)]

    m = folium.Map(location=centre, zoom_start=14, tiles="CartoDB positron")

    # Build numpy GPS proximity helper (same pattern as mapd_test.py).
    import numpy as _np
    _glats = _np.array([p.lat for p, _, _ in gps_trace])
    _glons = _np.array([p.lon for p, _, _ in gps_trace])
    _DRIVEN_MAX = 50.0

    def _gps_dist(pos):
        cos_lat = math.cos(math.radians(pos.lat))
        dlat = (_glats - pos.lat) * 111_320.0
        dlon = (_glons - pos.lon) * 111_320.0 * cos_lat
        return math.sqrt(float(_np.min(dlat * dlat + dlon * dlon)))

    # ── Layer 1: OSM road network ─────────────────────────────────────────────
    fg_roads = folium.FeatureGroup(name="OSM road network", show=False)
    for way in ways:
        pts = [[p.lat, p.lon] for p in way["positions"]]
        tip = way.get("name") or way.get("highway", "road")
        folium.PolyLine(pts, color="#aaaaaa", weight=1.5, opacity=0.5,
                        tooltip=tip).add_to(fg_roads)
    fg_roads.add_to(m)

    # ── Layer 1b: OSM geometry nodes (driven route only) ─────────────────────
    fg_osm_nodes = folium.FeatureGroup(name="OSM nodes (raw geometry, driven route)", show=True)
    for way in ways:
        way_label = way.get("name") or way.get("highway", "road")
        positions  = way["positions"]
        for node_i, pos in enumerate(positions):
            if _gps_dist(pos) > _DRIVEN_MAX:
                continue
            folium.CircleMarker(
                [pos.lat, pos.lon],
                radius=3, color="#333333", weight=1,
                fill=True, fillColor="#ffffff", fillOpacity=0.85,
                tooltip=f"OSM #{node_i} — {way_label}",
                popup=folium.Popup(
                    f"<b>OSM node #{node_i} / {len(positions)-1}</b><br>"
                    f"{way_label} ({way.get('highway','')})<br>"
                    f"lat={pos.lat:.6f} lon={pos.lon:.6f}",
                    max_width=220),
            ).add_to(fg_osm_nodes)
    fg_osm_nodes.add_to(m)

    # ── Layer 2: GPS trace ────────────────────────────────────────────────────
    fg_gps = folium.FeatureGroup(name="GPS trace (actual path)", show=True)
    gps_pts = [[p.lat, p.lon] for p, _, _ in gps_trace]
    folium.PolyLine(gps_pts, color="#2255cc", weight=2.5, opacity=0.75).add_to(fg_gps)
    fg_gps.add_to(m)

    # ── Layer 3: SCC-Map state (colored trace segments) ───────────────────────
    fg_scc_trace = folium.FeatureGroup(name="SCC-Map state (colored)", show=False)
    if scc_events:
        seg_pts = [[scc_events[0]["lat"], scc_events[0]["lon"]]]
        seg_state = scc_events[0]["state"]
        for ev in scc_events[1:]:
            if ev["state"] == seg_state:
                seg_pts.append([ev["lat"], ev["lon"]])
            else:
                if len(seg_pts) >= 2:
                    folium.PolyLine(
                        seg_pts, color=_SCC_COLOR.get(seg_state, "#ffffff"),
                        weight=5, opacity=0.8,
                        tooltip=_SCC_NAME.get(seg_state, str(seg_state)),
                    ).add_to(fg_scc_trace)
                seg_pts = [[ev["lat"], ev["lon"]]]
                seg_state = ev["state"]
        if len(seg_pts) >= 2:
            folium.PolyLine(
                seg_pts, color=_SCC_COLOR.get(seg_state, "#ffffff"),
                weight=5, opacity=0.8,
                tooltip=_SCC_NAME.get(seg_state, str(seg_state)),
            ).add_to(fg_scc_trace)
    fg_scc_trace.add_to(m)

    # ── Layer 4: Logged vTarget (turning activations from device) ─────────────
    fg_log = folium.FeatureGroup(name="vTarget — device log (turning state)", show=True)
    turning_dedup = {}
    for ev in scc_events:
        if ev["state"] != 2:
            continue
        v = ev.get("v_kmh")
        if v is None or v > 200:
            continue
        key = (round(ev["lat"], 4), round(ev["lon"], 4))
        if key not in turning_dedup:
            turning_dedup[key] = ev
    for ev in turning_dedup.values():
        v = ev["v_kmh"]
        color = speed_to_color(v)
        popup = (f"<b>Device log — vTarget</b><br>"
                 f"Speed target: <b>{v:.0f} km/h</b><br>"
                 f"Drive time: +{int(ev['t_s']//60)}m{int(ev['t_s']%60):02d}s")
        folium.CircleMarker(
            [ev["lat"], ev["lon"]], radius=9,
            color="white", weight=2.5,
            fill=True, fill_color=color, fill_opacity=0.9,
            popup=popup, tooltip=f"log: {v:.0f} km/h",
        ).add_to(fg_log)
    fg_log.add_to(m)

    # ── Layer 5: Simulated velocity targets (colour-coded by speed) ───────────
    # Assign chronological node numbers before sorting by speed for rendering.
    for rank, tgt in enumerate(sorted(sim_targets, key=lambda x: x["t_s"]), 1):
        tgt["node_num"]   = rank
        tgt["node_total"] = len(sim_targets)

    # SCC-Map state lookup by drive time (scc_events is already sorted by t_s).
    scc_ts = [e["t_s"] for e in scc_events]

    def _scc_at(t_s):
        if not scc_ts:
            return None, None
        idx = bisect.bisect_left(scc_ts, t_s)
        cands = [i for i in (idx - 1, idx) if 0 <= i < len(scc_ts)]
        best = min(cands, key=lambda i: abs(scc_ts[i] - t_s))
        e = scc_events[best]
        return e["state"], e["v_kmh"]

    fg_sim = folium.FeatureGroup(
        name="Simulated targets — L⁴+Gauss (colour by speed)", show=True)
    # Draw slower (more important) targets on top
    for tgt in sorted(sim_targets, key=lambda x: x["v_kmh"], reverse=True):
        v      = tgt["v_kmh"]
        color  = speed_to_color(v)
        radius = speed_to_radius(v)
        t_m, t_s_ = int(tgt["t_s"] // 60), int(tgt["t_s"] % 60)
        num_str = f"Node #{tgt['node_num']} / {tgt['node_total']}"

        scc_state, scc_vt = _scc_at(tgt["t_s"])
        state_str = _SCC_NAME.get(scc_state, "n/a") if scc_state is not None else "n/a"
        vt_str    = f"{scc_vt:.0f} km/h" if scc_vt is not None else "—"

        popup = (
            f"<b>{num_str}</b><br>"
            f"<table style='font-size:11px;border-collapse:collapse;line-height:1.4'>"
            f"<tr><td style='padding-right:8px'>GPS time</td><td>+{t_m}m{t_s_:02d}s</td></tr>"
            f"<tr><td>Car speed</td><td>{tgt['v_ego_kmh']:.0f} km/h</td></tr>"
            f"<tr><td>Curve speed (computed)</td><td>{v:.0f} km/h</td></tr>"
            f"<tr><td>Distance ahead</td><td>{tgt['d']:.0f} m</td></tr>"
            f"<tr><td>SCC-Map state (log)</td><td>{state_str}</td></tr>"
            f"<tr><td>SCC vTarget (log)</td><td>{vt_str}</td></tr>"
            f"</table>"
        )
        folium.CircleMarker(
            [tgt["lat"], tgt["lon"]], radius=radius,
            color="#333333", weight=1,
            fill=True, fill_color=color, fill_opacity=0.85,
            popup=folium.Popup(popup, max_width=300),
            tooltip=f"#{tgt['node_num']} · {v:.0f} km/h",
        ).add_to(fg_sim)
    fg_sim.add_to(m)

    folium.LayerControl(collapsed=False).add_to(m)

    # ── Legend ────────────────────────────────────────────────────────────────
    legend = """
<div style="position:fixed;bottom:30px;right:10px;z-index:1000;
            background:rgba(255,255,255,0.93);padding:10px 14px;
            border-radius:8px;border:1px solid #bbb;font-size:12px;
            font-family:sans-serif;line-height:1.8em;min-width:170px;">
  <b>Curve speed</b><br>
  <span style="display:inline-block;width:13px;height:13px;
        background:#00cc00;border-radius:50%;vertical-align:middle;margin-right:6px;">
  </span>≥ 120 km/h<br>
  <span style="display:inline-block;width:13px;height:13px;
        background:#88cc00;border-radius:50%;vertical-align:middle;margin-right:6px;">
  </span>100 km/h<br>
  <span style="display:inline-block;width:13px;height:13px;
        background:#ff8800;border-radius:50%;vertical-align:middle;margin-right:6px;">
  </span>60 km/h<br>
  <span style="display:inline-block;width:13px;height:13px;
        background:#ff2200;border-radius:50%;vertical-align:middle;margin-right:6px;">
  </span>30 km/h<br>
  <span style="display:inline-block;width:13px;height:13px;
        background:#8b0000;border-radius:50%;vertical-align:middle;margin-right:6px;">
  </span>≤ 20 km/h<br>
  <hr style="margin:5px 0;">
  <b>Marker size</b>: larger = slower<br>
  <b>White border</b> = device log<br>
  <b>Dark border</b>  = simulated
</div>"""
    m.get_root().html.add_child(folium.Element(legend))

    # ── Title bar ─────────────────────────────────────────────────────────────
    dur_s = (gps_trace[-1][2] - gps_trace[0][2]) / 1e9
    n_turn = sum(1 for e in scc_events if e["state"] == 2)
    n_below60  = sum(1 for t in sim_targets if t["v_kmh"] < 60)
    n_below120 = sum(1 for t in sim_targets if t["v_kmh"] < 120)
    title = (f"<div style='position:fixed;top:10px;left:50%;transform:translateX(-50%);"
             f"z-index:1000;background:rgba(255,255,255,0.95);padding:7px 16px;"
             f"border-radius:6px;border:1px solid #aaa;font-family:sans-serif;"
             f"font-size:13px;text-align:center;'>"
             f"<b>mapd Drive Simulator</b>"
             f"{f' — {log_name}' if log_name else ''}"
             f" &nbsp;|&nbsp; "
             f"Duration: {int(dur_s//60)}m{int(dur_s%60):02d}s"
             f" &nbsp;|&nbsp; "
             f"Sim targets: {len(sim_targets)} "
             f"({n_below120} below 120 km/h, {n_below60} below 60 km/h)"
             f" &nbsp;|&nbsp; "
             f"Logged turning events: {n_turn}"
             f"</div>")
    m.get_root().html.add_child(folium.Element(title))

    m.save(output_path)
    print(f"Saved: {output_path}")
    print(f"Open in browser: file://{output_path}")

    # Stats
    if sim_targets:
        vmin = min(t["v_kmh"] for t in sim_targets)
        vmax = max(t["v_kmh"] for t in sim_targets)
        print(f"\nSimulated target distribution ({len(sim_targets)} total, {vmin:.0f}–{vmax:.0f} km/h):")
        for lo, hi, label in [(0, 30, "< 30"), (30, 60, "30–59"), (60, 100, "60–99"),
                               (100, 120, "100–119"), (120, 9999, "≥ 120")]:
            n = sum(1 for t in sim_targets if lo <= t["v_kmh"] < hi)
            bar = "█" * (n * 30 // max(len(sim_targets), 1))
            print(f"  {label:>8} km/h: {n:5d}  {bar}")


# ── Entry point ───────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--log", required=True, metavar="PATH",
                    help="Path to comma log directory "
                         "(e.g. /home/pi5-ubuntu/comma_logs/drive_96)")
    ap.add_argument("--output", default=None, metavar="FILE",
                    help="Output HTML file (default: /tmp/<drive_name>_sim.html)")
    ap.add_argument("--interval", type=float, default=2.0, metavar="SECONDS",
                    help="GPS sampling interval for simulation (default: 2.0 s)")
    ap.add_argument("--lookahead", type=float, default=LOOKAHEAD_M, metavar="METRES",
                    help=f"Route look-ahead distance (default: {LOOKAHEAD_M:.0f} m)")
    ap.add_argument("--lat-a", type=float, default=2.0,
                    metavar="FLOAT",
                    help="Target lateral acceleration m/s² (default: 2.0)")
    args = ap.parse_args()

    global MAP_CURVE_TARGET_LAT_A
    MAP_CURVE_TARGET_LAT_A = args.lat_a

    log_name = os.path.basename(args.log.rstrip("/"))
    if args.output is None:
        args.output = f"/tmp/{log_name}_sim.html"

    print(f"=== mapd drive simulator — {log_name} ===\n")

    # 1. Load GPS trace
    gps_trace = load_gps_trace(args.log)
    if not gps_trace:
        print("No GPS data found.")
        sys.exit(1)

    # 2. Load SCC-Map events
    print()
    scc_events, _t0 = load_scc_events(args.log)

    # 3. Fetch OSM ways for the drive bounding box
    print()
    lats = [p.lat for p, _, _ in gps_trace]
    lons = [p.lon for p, _, _ in gps_trace]
    pad = 0.002   # ~220 m padding
    bbox = (min(lats) - pad, min(lons) - pad, max(lats) + pad, max(lons) + pad)
    ways = load_osm_ways(bbox)
    if not ways:
        print("No OSM ways found for this drive area.")
        sys.exit(1)

    # 4. Run simulation
    print(f"\nRunning simulation (interval={args.interval}s, lookahead={args.lookahead:.0f}m)...")
    sim_targets = run_simulation(gps_trace, ways,
                                 interval_s=args.interval,
                                 lookahead_m=args.lookahead)

    # 5. Generate HTML
    print("\nGenerating HTML...")
    generate_html(gps_trace, scc_events, sim_targets, ways, args.output, log_name)


if __name__ == "__main__":
    main()
