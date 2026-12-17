#!/usr/bin/env python3
"""Fixtures for generate_tiles_ver4.py's carriageway-merge handling (_merge_order, _settle_merges).

mapd (maps/way.go NextWay) keeps the first of equal-scoring ways in a tile, so at a merge the road ahead has to be
written before the opposite carriageway, or mapd predicts a U-turn and brakes for it. The first case is the real
merge on Knysna St, George (2026-12-15, false 31 km/h on a straight road). Run: python test_merge_order_ver4.py
"""
import numpy as np

import generate_tiles_ver4 as g

W = lambda refs, oneway=False, hw="trunk", name="Knysna Street": (tuple(refs), hw, name, "N9;N12", oneway, "")


def nodes(**xy):
    """n1=(east_m, north_m) ... → node_arr around -33.9678, 22.4864."""
    rows = [(int(k[1:]), -33.9678 + y / 111320.0, 22.4864 + x / 92330.0) for k, (x, y) in xy.items()]
    return np.array(sorted(rows), dtype=[('id', np.int64), ('lat', np.float32), ('lon', np.float32)])


def order(ways, arr):
    adj = {}
    for wid, rec in ways.items():
        for end in (rec[0][0], rec[0][-1]):
            adj.setdefault(end, []).append(wid)
    return g._merge_order(ways, adj, arr)


def wd(way_id, pts, lanes=0, **kw):
    lats, lons = [p[0] for p in pts], [p[1] for p in pts]
    return dict(way_id=way_id, nodes=[(a, b, '', 0.001) for a, b in pts], lanes=lanes, minLat=min(lats),
                minLon=min(lons), maxLat=max(lats), maxLon=max(lons), **kw)


ids = lambda ways: [w['way_id'] for w in ways]
SIDE = {1: W([1, 9], True), 2: W([9, 2], True), 3: W([9, 3])}       # in (northbound), return, road ahead
MERGE = nodes(n9=(0, 0), n1=(4, -30), n2=(-8, -30), n3=(0, 40))


def test_merge_is_found():
    assert order(SIDE, MERGE) == {2: [3]}


def test_road_ahead_drawn_towards_the_merge():
    assert order({**SIDE, 3: W([3, 9])}, MERGE) == {2: [3]}


def test_two_way_road_ending_on_a_one_way_street_is_not_a_merge():
    # one-way street straight through node 9, side road joining: no reversal to prevent
    arr = nodes(n9=(0, 0), n1=(-40, 0), n2=(40, 0), n3=(0, 40))
    assert order(SIDE, arr) == {}


def test_no_road_ahead_leaves_the_u_turn_alone():
    # the only other way leaves at 90 degrees: the reversal may be the real route
    arr = nodes(n9=(0, 0), n1=(4, -30), n2=(-8, -30), n3=(40, 0))
    assert order(SIDE, arr) == {}


def test_one_way_road_ahead_arriving_is_not_drivable():
    assert order({**SIDE, 3: W([3, 9], True)}, MERGE) == {}


def test_ramp_ahead_is_ignored():
    assert order({**SIDE, 3: W([9, 3], hw="trunk_link")}, MERGE) == {}


P = [(-33.96, 22.48), (-33.961, 22.481), (-33.962, 22.482)]


def test_only_the_pair_moves():
    ways = [wd(7, P), wd(2, P), wd(8, P), wd(3, P), wd(3, P), wd(9, P)]
    assert ids(g._settle_merges(ways, {2: [3]})) == [7, 3, 3, 2, 8, 9]


def test_already_in_order_and_absent_ways_change_nothing():
    for ways in ([wd(3, P), wd(2, P)], [wd(7, P), wd(8, P)], [wd(2, P), wd(8, P)]):
        assert g._settle_merges(list(ways), {2: [3]}) == ways


def test_cycle_keeps_every_way_once():
    ways = [wd(1, P), wd(2, P), wd(3, P)]
    assert sorted(ids(g._settle_merges(ways, {1: [2], 2: [3], 3: [1]}))) == [1, 2, 3]


def test_equal_lanes_are_not_split():
    out = g._settle_merges([wd(2, P, 2), wd(3, P, 2)], {2: [3]})
    assert [(w['way_id'], w['lanes'], len(w['nodes'])) for w in out] == [(3, 2, 3), (2, 2, 3)]


def test_differing_lanes_split_only_the_first_segment():
    src = wd(2, P, 2, name="Knysna Street")
    out = g._settle_merges([src, wd(3, P, 4)], {2: [3]})
    assert [(w['way_id'], w['lanes'], len(w['nodes'])) for w in out] == [(3, 4, 3), (2, 0, 2), (2, 2, 2)]
    stub, rest = out[1:]
    assert stub['nodes'] + rest['nodes'][1:] == src['nodes'], "geometry and kappa must be unchanged"
    assert stub['nodes'][-1] == rest['nodes'][0] and stub['name'] == rest['name'] == "Knysna Street"
    assert (stub['minLat'], stub['maxLat'], rest['minLat'], rest['maxLat']) == (-33.961, -33.96, -33.962, -33.961)
    assert src['lanes'] == 2 and len(src['nodes']) == 3, "input way is shared between tiles: never modify it"


def test_two_node_return_way_keeps_one_row():
    out = g._settle_merges([wd(2, P[:2], 2), wd(3, P, 4)], {2: [3]})
    assert [(w['way_id'], w['lanes'], len(w['nodes'])) for w in out] == [(3, 4, 3), (2, 0, 2)]


if __name__ == '__main__':
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith('test_')]
    for name, fn in tests:
        fn()
        print('ok  ', name)
    print(f'{len(tests)} passed')
