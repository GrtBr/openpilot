#!/usr/bin/env python3
"""
viz_tiles.py — Folium HTML QA of regenerated offline tiles (κ + hazards).

Reads the binary capnp tiles under /tmp/offline/ (Garden Route smoke set)
and renders an interactive map with:

  - way polylines (light grey skeleton)
  - per-node curve-speed circle markers, sized + coloured from stored κ
    (v_kmh = 3.6 * sqrt(MAP_CURVE_TARGET_LAT_A / κ), lat_a = 2.0)
  - stop signs (red squares)
  - synthetic T-Junction stem-terminus nodes (orange triangles)
  - other hazards (yellow diamonds, off by default)
  - a top-of-page summary banner with counts
  - bottom-right legend

Read-only on the tiles. Output: garden_route_tiles.html in the repo root.

Mirrors the schema-load + per-way iteration pattern from parity_check.py and
the colour helpers from mapd_sim.py. Folium structure follows curve_map.py.
"""

import argparse
import math
import os
import sys
import tempfile
from collections import Counter

import capnp  # pycapnp
import folium

_REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from mapd_sim import (  # noqa: E402
    MAP_CURVE_TARGET_LAT_A,
    speed_to_color,
    speed_to_radius,
)


# ── Schema (verbatim mirror of generate_tiles.py:58–93) ──────────────────────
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


def _load_schema():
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
    """Read the tile fully into memory, then unpack from bytes.

    Using `from_bytes_packed` (instead of `read_packed(fh)`) closes the file
    before any lazy capnp access happens. That avoids the use-after-close
    cascade that triggers `terminate()` when a schema-mismatched tile raises
    KjException — the bytes buffer survives any exception so pycapnp's lazy
    destructors don't dereference a closed fd.
    """
    with open(path, 'rb') as f:
        data = f.read()
    msg = schema.Offline.from_bytes_packed(data, traversal_limit_in_words=2**32)
    return data, msg


def _kappa_to_kmh(kappa, lat_a=MAP_CURVE_TARGET_LAT_A):
    return 3.6 * math.sqrt(lat_a / kappa)


def _make_radius_pred(center, radius_km):
    """Return a predicate (lat, lon) -> bool that is True when the point is
    within `radius_km` of `center`. Flat-earth approximation — fine at the
    few-km scale this is used for. Returns None when no crop is requested."""
    if center is None or radius_km is None:
        return None
    clat, clon = center
    cos_lat = math.cos(math.radians(clat))
    r_m_sq = (radius_km * 1000.0) ** 2

    def _pred(lat, lon):
        dy = (lat - clat) * 111320.0
        dx = (lon - clon) * 111320.0 * cos_lat
        return (dx * dx + dy * dy) <= r_m_sq

    return _pred


def collect(tile_dir, name_filter=None, show_tjunctions=False,
            center=None, radius_km=None, highway_filter=None):
    """Walk every tile, every way, every node. Returns dict with all artefacts
    needed to render the map plus running summary counters.

    If `name_filter` is non-None, only ways whose OSM `name` matches it
    (case-insensitive, leading/trailing whitespace stripped) are kept. In that
    filtered mode hazard nodes are NOT collected — except T-junctions, which
    can be opted back in via `show_tjunctions=True` (they'll only appear on
    nodes of the filtered way(s)).

    If `highway_filter` is a non-empty set of lowercase OSM highway tags, only
    ways whose `Way.highway @14` tag is in that set are kept.

    If `center` and `radius_km` are both set, a way is kept only when at least
    one of its nodes falls within `radius_km` of `center` — the whole way is
    then rendered (polyline + markers) so geometry stays intact at the crop
    boundary."""
    schema = _load_schema()
    tile_files = _list_tile_files(tile_dir)
    if not tile_files:
        raise SystemExit(f"no tile files under {tile_dir}")

    nf = name_filter.strip().lower() if name_filter else None
    hwf = highway_filter or None    # set of lowercase highway tags, or None
    radius_pred = _make_radius_pred(center, radius_km)
    n_cropped_ways = 0

    ways = []
    curve_nodes = []   # (lat, lon, kappa, v_kmh, way_label)
    stop_nodes = []    # (lat, lon, hazard_str, way_label)
    tjct_nodes = []    # (lat, lon, way_label)
    other_nodes = []   # (lat, lon, hazard_str, way_label)
    hazard_counter = Counter()

    # Dedup keys for cross-tile overlap. Tile sub-areas overlap by `overlap`
    # so the same OSM way nodes can appear in 2–4 tiles. Round to 7 dp
    # (≈11 mm at the equator) which is well below any practical OSM precision.
    seen_curve = set()
    seen_stop = set()
    seen_tjct = set()
    seen_other = set()
    seen_way = set()   # round-tripped (first_lat, first_lon, last_lat, last_lon)

    n_curve_raw = 0
    n_stop_raw = 0
    n_tjct_raw = 0
    n_other_raw = 0
    n_way_raw = 0

    lat_sum = lon_sum = 0.0
    n_points = 0
    n_skipped_tiles = 0

    for path in tile_files:
        try:
            fh, msg = _read_tile(path, schema)
        except Exception as e:
            n_skipped_tiles += 1
            print(f"  WARN: skipping {os.path.relpath(path, tile_dir)} "
                  f"({type(e).__name__}: {str(e)[:80]})")
            continue
        try:
            try:
                ways_iter = list(msg.ways)
            except Exception as e:
                n_skipped_tiles += 1
                print(f"  WARN: bad ways list in {os.path.relpath(path, tile_dir)} "
                      f"({type(e).__name__}: {str(e)[:80]})")
                continue
            for w in ways_iter:
                try:
                    name = (w.name or '').strip()
                    ref = (w.ref or '').strip()
                    hw = (w.highway or '').strip().lower()
                except Exception as e:
                    # Schema mismatch on a single way — skip just that way.
                    print(f"  WARN: bad way in {os.path.relpath(path, tile_dir)} "
                          f"({type(e).__name__}: {str(e)[:80]})")
                    continue
                positions = []
                if nf is not None and name.lower() != nf:
                    continue
                if hwf is not None and hw not in hwf:
                    continue
                # Radius crop: keep the way only if any node is within range.
                if radius_pred is not None:
                    if not any(radius_pred(float(nd.latitude), float(nd.longitude))
                               for nd in w.nodes):
                        n_cropped_ways += 1
                        continue
                maxspeed = float(w.maxSpeed) if hasattr(w, 'maxSpeed') else 0.0
                label = ref or name or '<unnamed>'
                for nd in w.nodes:
                    lat = float(nd.latitude)
                    lon = float(nd.longitude)
                    haz = (str(nd.hazard) or '').strip()
                    k = float(nd.curvature)
                    positions.append((lat, lon))
                    lat_sum += lat
                    lon_sum += lon
                    n_points += 1
                    key = (round(lat, 7), round(lon, 7))
                    if k > 0.0:
                        n_curve_raw += 1
                        if key not in seen_curve:
                            seen_curve.add(key)
                            curve_nodes.append((lat, lon, k, _kappa_to_kmh(k), label))
                    # Hazard-collection rules:
                    #  - unfiltered (nf is None): collect every hazard.
                    #  - filtered (nf is set) + show_tjunctions: T-junctions
                    #    on the matched way still collected; stops/others
                    #    suppressed.
                    #  - filtered + show_tjunctions==False: all hazards
                    #    suppressed (curve-speed-only view).
                    if haz:
                        is_tjct = (haz == 'T-Junction')
                        if nf is None:
                            hazard_counter[haz] += 1
                            haz_lc = haz.lower()
                            if 'stop' in haz_lc:
                                n_stop_raw += 1
                                if key not in seen_stop:
                                    seen_stop.add(key)
                                    stop_nodes.append((lat, lon, haz, label))
                            elif is_tjct:
                                n_tjct_raw += 1
                                if key not in seen_tjct:
                                    seen_tjct.add(key)
                                    tjct_nodes.append((lat, lon, label))
                            else:
                                n_other_raw += 1
                                okey = (key, haz)
                                if okey not in seen_other:
                                    seen_other.add(okey)
                                    other_nodes.append((lat, lon, haz, label))
                        elif show_tjunctions and is_tjct:
                            hazard_counter[haz] += 1
                            n_tjct_raw += 1
                            if key not in seen_tjct:
                                seen_tjct.add(key)
                                tjct_nodes.append((lat, lon, label))
                if len(positions) >= 2:
                    n_way_raw += 1
                    wkey = (round(positions[0][0], 6), round(positions[0][1], 6),
                            round(positions[-1][0], 6), round(positions[-1][1], 6),
                            len(positions))
                    if wkey not in seen_way:
                        seen_way.add(wkey)
                        ways.append({
                            'name': name,
                            'ref': ref,
                            'maxspeed': maxspeed,
                            'positions': positions,
                        })
        finally:
            # `fh` is now a bytes buffer (from _read_tile) — no close() needed;
            # let it fall out of scope so the GC reclaims it.
            del fh

    if n_points == 0:
        raise SystemExit("no nodes found in tile set")

    data_center = (lat_sum / n_points, lon_sum / n_points)
    return {
        'ways': ways,
        'curve_nodes': curve_nodes,
        'stop_nodes': stop_nodes,
        'tjct_nodes': tjct_nodes,
        'other_nodes': other_nodes,
        'hazard_counter': hazard_counter,
        'center': data_center,
        'n_tiles': len(tile_files),
        'n_points': n_points,
        'n_cropped_ways': n_cropped_ways,
        'raw_counts': {
            'curve': n_curve_raw, 'stop': n_stop_raw,
            'tjct': n_tjct_raw, 'other': n_other_raw, 'ways': n_way_raw,
        },
    }


def _stop_icon():
    return folium.DivIcon(
        html='<div style="width:12px;height:12px;background:#cc1111;'
             'border:1.5px solid #550000;transform:rotate(0deg);"></div>',
        icon_size=(12, 12), icon_anchor=(6, 6),
    )


def _tjct_icon():
    return folium.DivIcon(
        html='<div style="width:0;height:0;border-left:7px solid transparent;'
             'border-right:7px solid transparent;border-bottom:12px solid '
             '#ff8800;"></div>',
        icon_size=(14, 12), icon_anchor=(7, 6),
    )


def _other_icon():
    return folium.DivIcon(
        html='<div style="width:10px;height:10px;background:#f0d000;'
             'border:1.5px solid #806000;transform:rotate(45deg);"></div>',
        icon_size=(14, 14), icon_anchor=(7, 7),
    )


def render(data, output_path, lat_a=MAP_CURVE_TARGET_LAT_A,
           center=None, zoom=11, name_filter=None):
    """Build the folium HTML.

    - `center`: (lat, lon) override for the map centre. If None, uses the
      Garden-Route reference centre (per project memory).
    - `zoom`: initial folium zoom level.
    - `name_filter`: if non-None, the map's banner/legend reflect that hazard
      layers are intentionally absent (collect() already skipped them).
    """
    if center is None:
        center = (-34.02714, 22.27014)   # Garden Route reference
    m = folium.Map(location=[center[0], center[1]], zoom_start=zoom,
                   tiles='OpenStreetMap')
    folium.TileLayer('CartoDB positron', name='Positron (light)').add_to(m)

    fg_ways = folium.FeatureGroup(name='Way polylines (skeleton)', show=True)
    fg_curve = folium.FeatureGroup(name='Curve-speed nodes (κ > 0)', show=True)
    # Only build hazard FeatureGroups when at least one is non-empty; otherwise
    # the LayerControl would show useless empty toggles (Phase 1.4).
    fg_stop = (folium.FeatureGroup(name='Stop signs', show=True)
               if data['stop_nodes'] else None)
    fg_tjct = (folium.FeatureGroup(name='T-Junctions (synthetic)', show=True)
               if data['tjct_nodes'] else None)
    fg_other = (folium.FeatureGroup(name='Other hazards', show=False)
                if data['other_nodes'] else None)

    # Way skeleton.
    for w in data['ways']:
        ms = w['maxspeed']
        parts = [w['name'] or '(unnamed)']
        if w['ref']:
            parts.append(w['ref'])
        if ms and ms > 0:
            parts.append(f"{ms:.0f} km/h")
        tip = ' · '.join(parts)
        folium.PolyLine(
            w['positions'], color='#888888', weight=2, opacity=0.55,
            tooltip=tip,
        ).add_to(fg_ways)

    # Curve-speed nodes. Tooltip-only (no popup) to keep the HTML compact.
    # Nodes whose v_kmh > V_KMH_DRAW_CAP are effectively straight survivors of
    # the noise floor — drop them from the drawn set, count them separately.
    V_KMH_DRAW_CAP = 150.0
    n_curve_drawn = 0
    for (lat, lon, k, v_kmh, label) in data['curve_nodes']:
        if v_kmh > V_KMH_DRAW_CAP:
            continue
        n_curve_drawn += 1
        radius_m = 1.0 / k if k > 0 else float('inf')
        tip = (f"{label} · κ={k:.2e} · r={radius_m:.0f} m · "
               f"v={v_kmh:.0f} km/h")
        folium.CircleMarker(
            [lat, lon],
            radius=speed_to_radius(v_kmh),
            color='#333333', weight=1,
            fill=True, fill_color=speed_to_color(v_kmh), fill_opacity=0.9,
            tooltip=tip,
        ).add_to(fg_curve)

    # Stop signs (tooltip-only).
    if fg_stop is not None:
        for (lat, lon, haz, label) in data['stop_nodes']:
            folium.Marker(
                [lat, lon], icon=_stop_icon(),
                tooltip=f"STOP · {label} · {haz} · ({lat:.5f}, {lon:.5f})",
            ).add_to(fg_stop)

    # T-Junctions (tooltip-only).
    if fg_tjct is not None:
        for (lat, lon, label) in data['tjct_nodes']:
            folium.Marker(
                [lat, lon], icon=_tjct_icon(),
                tooltip=f"T-Junction · {label} · ({lat:.5f}, {lon:.5f})",
            ).add_to(fg_tjct)

    # Other hazards (tooltip-only).
    if fg_other is not None:
        for (lat, lon, haz, label) in data['other_nodes']:
            folium.Marker(
                [lat, lon], icon=_other_icon(),
                tooltip=f"{haz} · {label} · ({lat:.5f}, {lon:.5f})",
            ).add_to(fg_other)

    data['n_curve_drawn'] = n_curve_drawn
    data['v_kmh_draw_cap'] = V_KMH_DRAW_CAP

    fg_ways.add_to(m)
    fg_curve.add_to(m)
    if fg_stop  is not None: fg_stop.add_to(m)
    if fg_tjct  is not None: fg_tjct.add_to(m)
    if fg_other is not None: fg_other.add_to(m)
    folium.LayerControl(collapsed=False).add_to(m)

    # Summary banner. In filtered mode, only show counts for hazard categories
    # that were actually collected (e.g. T-junctions when --show-tjunctions).
    banner_title = (f"Filtered: name = {name_filter!r}"
                    if name_filter else "Garden Route tile QA")
    if name_filter:
        bits = []
        if data['tjct_nodes']:
            bits.append(f"T-junctions: {len(data['tjct_nodes'])}")
        if data['stop_nodes']:
            bits.append(f"stops: {len(data['stop_nodes'])}")
        if data['other_nodes']:
            bits.append(f"other: {len(data['other_nodes'])}")
        hazard_summary = (' &nbsp;·&nbsp; ' + ' &nbsp;·&nbsp; '.join(bits)
                          if bits else '')
    else:
        hazard_summary = (f" &nbsp;·&nbsp; stops: {len(data['stop_nodes'])}"
                          f" &nbsp;·&nbsp; T-junctions: {len(data['tjct_nodes'])}"
                          f" &nbsp;·&nbsp; other: {len(data['other_nodes'])}")
    banner_html = f"""
    <div style="position: fixed; top: 10px; left: 50%; transform: translateX(-50%);
                z-index: 9999; background: rgba(255,255,255,0.95);
                padding: 8px 14px; border: 1px solid #888; border-radius: 6px;
                font-family: sans-serif; font-size: 12px;
                box-shadow: 0 2px 6px rgba(0,0,0,0.2);">
      <b>{banner_title}</b> &nbsp;·&nbsp;
      tiles: {data['n_tiles']} &nbsp;·&nbsp;
      ways: {len(data['ways'])} &nbsp;·&nbsp;
      κ-nodes drawn: {data['n_curve_drawn']} / {len(data['curve_nodes'])}
        (v ≤ {V_KMH_DRAW_CAP:g} km/h){hazard_summary}
    </div>
    """
    m.get_root().html.add_child(folium.Element(banner_html))

    # Legend. Hazard rows omitted when there are no hazard markers in the map.
    has_hazards = bool(data['stop_nodes'] or data['tjct_nodes']
                       or data['other_nodes'])
    hazard_legend = ("""
      <div style="margin-top:8px; font-weight:bold;">Hazard markers</div>
      <div><span style="display:inline-block;width:12px;height:12px;background:#cc1111;border:1.5px solid #550000;margin-right:6px;vertical-align:middle;"></span>stop sign</div>
      <div><span style="display:inline-block;width:0;height:0;border-left:6px solid transparent;border-right:6px solid transparent;border-bottom:11px solid #ff8800;margin-right:6px;vertical-align:middle;"></span>T-junction (synthetic)</div>
      <div><span style="display:inline-block;width:10px;height:10px;background:#f0d000;border:1.5px solid #806000;transform:rotate(45deg);margin-right:6px;vertical-align:middle;"></span>other hazard</div>
    """ if has_hazards else "")
    legend_html = f"""
    <div style="position: fixed; bottom: 30px; right: 30px; z-index: 9999;
                background: white; padding: 10px 12px; border: 1px solid #888;
                border-radius: 6px; font-family: sans-serif; font-size: 12px;
                box-shadow: 0 2px 6px rgba(0,0,0,0.2); max-width: 240px;">
      <div style="font-weight:bold; margin-bottom:4px;">
        Curve speed (a_lat = {lat_a:g} m/s²)
      </div>
      <div><span style="display:inline-block;width:14px;height:14px;background:{speed_to_color(20)};margin-right:6px;"></span>≤ 20 km/h (sharp)</div>
      <div><span style="display:inline-block;width:14px;height:14px;background:{speed_to_color(40)};margin-right:6px;"></span>~ 40 km/h</div>
      <div><span style="display:inline-block;width:14px;height:14px;background:{speed_to_color(60)};margin-right:6px;"></span>~ 60 km/h</div>
      <div><span style="display:inline-block;width:14px;height:14px;background:{speed_to_color(90)};margin-right:6px;"></span>~ 90 km/h</div>
      <div><span style="display:inline-block;width:14px;height:14px;background:{speed_to_color(120)};margin-right:6px;"></span>≥ 120 km/h (free-flow)</div>{hazard_legend}
    </div>
    """
    m.get_root().html.add_child(folium.Element(legend_html))

    m.save(output_path)


def main():
    parser = argparse.ArgumentParser(
        description="Render an interactive folium HTML over mapd offline tiles.")
    parser.add_argument('tile_dir', nargs='?', default='/tmp/offline',
                        help='Directory holding offline.capnp tiles '
                             '(default: /tmp/offline).')
    parser.add_argument('-o', '--out',
                        default=os.path.join(_REPO_ROOT, 'garden_route_tiles.html'),
                        help='HTML output path '
                             '(default: <repo>/garden_route_tiles.html).')
    parser.add_argument('--name', default=None,
                        help='Only render ways whose OSM `name` matches this '
                             'string (case-insensitive exact match). Hazard '
                             'layers suppressed when set.')
    parser.add_argument('--center', default=None,
                        help='Map centre override as "lat,lon".')
    parser.add_argument('--zoom', type=int, default=11,
                        help='Initial folium zoom level (default 11).')
    parser.add_argument('--show-tjunctions', action='store_true',
                        help='When --name is set, still draw T-junction markers '
                             'on nodes of the filtered way(s). No effect when '
                             '--name is unset (all hazards are drawn anyway).')
    parser.add_argument('--radius-km', type=float, default=None,
                        help='Crop the render to ways with at least one node '
                             'within this many km of --center. Requires --center. '
                             'Keeps HTML small for a focused zoomed-in view.')
    parser.add_argument('--highway', default=None,
                        help='Comma-separated OSM highway classes to keep '
                             '(e.g. "motorway,secondary,unclassified"). Ways '
                             'with any other highway tag are dropped. '
                             'Matches Way.highway exactly (case-insensitive).')
    args = parser.parse_args()

    if args.radius_km is not None and not args.center:
        parser.error('--radius-km requires --center')

    center_arg = None
    if args.center:
        parts = args.center.split(',')
        if len(parts) != 2:
            parser.error(f"--center must be 'lat,lon', got: {args.center!r}")
        try:
            center_arg = (float(parts[0]), float(parts[1]))
        except ValueError:
            parser.error(f"--center components must be numeric: {args.center!r}")

    highway_arg = None
    if args.highway:
        highway_arg = {h.strip().lower() for h in args.highway.split(',')
                       if h.strip()}
        if not highway_arg:
            highway_arg = None

    tile_dir = args.tile_dir
    out_path = args.out

    print(f"viz_tiles.py — reading tiles from {tile_dir}")
    if args.name:
        print(f"  name filter         : {args.name!r} (case-insensitive)")
        if args.show_tjunctions:
            print(f"  T-junctions         : SHOWN (--show-tjunctions)")
    if highway_arg:
        print(f"  highway filter      : {sorted(highway_arg)}")
    if center_arg:
        print(f"  centre override     : {center_arg[0]:.5f}, {center_arg[1]:.5f}"
              f"  (zoom {args.zoom})")
    if args.radius_km is not None:
        print(f"  radius crop         : {args.radius_km:g} km around centre")
    data = collect(tile_dir, name_filter=args.name,
                   show_tjunctions=args.show_tjunctions,
                   center=center_arg, radius_km=args.radius_km,
                   highway_filter=highway_arg)
    raw = data['raw_counts']
    print(f"  tiles               : {data['n_tiles']}")
    print(f"  ways (raw / unique) : {raw['ways']:>7} / {len(data['ways'])}")
    print(f"  total nodes (raw)   : {data['n_points']:>7}")
    print(f"  κ-nodes (raw/unique): {raw['curve']:>7} / {len(data['curve_nodes'])}")
    print(f"  stops (raw / unique): {raw['stop']:>7} / {len(data['stop_nodes'])}")
    print(f"  T-juncs (raw/uniq)  : {raw['tjct']:>7} / {len(data['tjct_nodes'])}")
    print(f"  other (raw / unique): {raw['other']:>7} / {len(data['other_nodes'])}")
    print(f"  centre (data)       : {data['center'][0]:.5f}, {data['center'][1]:.5f}")
    if args.radius_km is not None:
        print(f"  ways cropped out    : {data['n_cropped_ways']}")
    print(f"  hazard strings observed (verbatim, with counts):")
    for s, c in sorted(data['hazard_counter'].items(), key=lambda kv: -kv[1]):
        print(f"    {c:>5}  {s!r}")

    vs = sorted(c[3] for c in data['curve_nodes'])
    if vs:
        vmin, vmax = vs[0], vs[-1]
        vmed = vs[len(vs) // 2]
        print(f"  v_kmh        : min={vmin:.1f}  median={vmed:.1f}  max={vmax:.1f}")
        buckets = Counter()
        for v in vs:
            lo = int(v // 10) * 10
            buckets[lo] += 1
        print(f"  v_kmh histogram (10 km/h buckets):")
        for lo in sorted(buckets):
            bar = '#' * min(60, buckets[lo])
            print(f"    {lo:>4}-{lo+9:<3} ({buckets[lo]:>5})  {bar}")
    else:
        print(f"  v_kmh        : (no κ-populated nodes)")

    print(f"  → rendering to {out_path}")
    render(data, out_path, center=center_arg, zoom=args.zoom,
           name_filter=args.name)
    print(f"  ok ({os.path.getsize(out_path):,} bytes)")


if __name__ == '__main__':
    main()
