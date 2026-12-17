#!/usr/bin/env python3
"""
Quick bbox-clipper using pyosmium with the 'complete ways' strategy.

Pass 1: nodes in bbox → in_bbox_nodes (the spatial filter).
Pass 2: ways with any node in in_bbox_nodes → keep_ways; collect every node id
        referenced by those ways → keep_nodes (superset of in_bbox_nodes, may
        include nodes just outside the bbox so each kept way is geometrically
        complete).
Pass 3: emit every kept node (with locations) and every kept way and any kept
        relation referencing them.
"""
import sys
import osmium


class _BBoxNodeFilter(osmium.SimpleHandler):
    def __init__(self, min_lat, min_lon, max_lat, max_lon):
        super().__init__()
        self.min_lat, self.min_lon = min_lat, min_lon
        self.max_lat, self.max_lon = max_lat, max_lon
        self.in_bbox = set()

    def node(self, n):
        if (self.min_lat <= n.location.lat <= self.max_lat and
                self.min_lon <= n.location.lon <= self.max_lon):
            self.in_bbox.add(n.id)


class _WayRefCollector(osmium.SimpleHandler):
    def __init__(self, in_bbox_nodes):
        super().__init__()
        self.in_bbox = in_bbox_nodes
        self.keep_ways = set()
        self.keep_nodes = set()

    def way(self, w):
        for nd in w.nodes:
            if nd.ref in self.in_bbox:
                self.keep_ways.add(w.id)
                for nd2 in w.nodes:
                    self.keep_nodes.add(nd2.ref)
                return


class _Emitter(osmium.SimpleHandler):
    def __init__(self, writer, keep_nodes, keep_ways):
        super().__init__()
        self.writer = writer
        self.keep_nodes = keep_nodes
        self.keep_ways = keep_ways

    def node(self, n):
        if n.id in self.keep_nodes:
            self.writer.add_node(n)

    def way(self, w):
        if w.id in self.keep_ways:
            self.writer.add_way(w)

    def relation(self, r):
        for member in r.members:
            if member.type == 'w' and member.ref in self.keep_ways:
                self.writer.add_relation(r)
                return
            if member.type == 'n' and member.ref in self.keep_nodes:
                self.writer.add_relation(r)
                return


def main():
    if len(sys.argv) != 7:
        print("usage: clip_pbf.py <in.pbf> <out.pbf> <min_lat> <min_lon> <max_lat> <max_lon>")
        sys.exit(1)
    in_pbf, out_pbf = sys.argv[1], sys.argv[2]
    min_lat, min_lon, max_lat, max_lon = map(float, sys.argv[3:7])

    print(f"pass 1: nodes in bbox ({min_lat},{min_lon})..({max_lat},{max_lon})")
    f1 = _BBoxNodeFilter(min_lat, min_lon, max_lat, max_lon)
    f1.apply_file(in_pbf)
    print(f"  in-bbox nodes: {len(f1.in_bbox)}")

    print("pass 2: ways referencing in-bbox nodes (collect their full node set)")
    f2 = _WayRefCollector(f1.in_bbox)
    f2.apply_file(in_pbf)
    del f1
    print(f"  keep_ways: {len(f2.keep_ways)}, keep_nodes: {len(f2.keep_nodes)}")

    print(f"pass 3: emit to {out_pbf}")
    writer = osmium.SimpleWriter(out_pbf)
    f3 = _Emitter(writer, f2.keep_nodes, f2.keep_ways)
    f3.apply_file(in_pbf)
    writer.close()
    print("done")


if __name__ == "__main__":
    main()
