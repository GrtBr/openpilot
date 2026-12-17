#!/usr/bin/env python3
"""Cut a bbox clip out of a big .osm.pbf using pyosmium (no osmium CLI needed).
Usage: clip_pbf.py IN.pbf OUT.pbf MINLAT MINLON MAXLAT MAXLON"""
import os, sys, osmium

IN, OUT = sys.argv[1], sys.argv[2]
MINLAT, MINLON, MAXLAT, MAXLON = (float(v) for v in sys.argv[3:7])
_DRIVABLE = {'motorway','motorway_link','trunk','trunk_link','primary','primary_link',
             'secondary','secondary_link','tertiary','tertiary_link','unclassified',
             'residential','living_street','road'}

class _InBox(osmium.SimpleHandler):
    def __init__(self): super().__init__(); self.ids=set()
    def node(self, n):
        if MINLAT <= n.location.lat <= MAXLAT and MINLON <= n.location.lon <= MAXLON:
            self.ids.add(n.id)

class _Ways(osmium.SimpleHandler):
    def __init__(self, in_box): super().__init__(); self.in_box=in_box; self.way_ids=set(); self.needed=set()
    def way(self, w):
        if (w.tags.get('highway') or '') not in _DRIVABLE: return
        refs=[nd.ref for nd in w.nodes]
        if any(r in self.in_box for r in refs):
            self.way_ids.add(w.id); self.needed.update(refs)

class _Writer(osmium.SimpleHandler):
    def __init__(self, writer, needed, way_ids):
        super().__init__(); self.w=writer; self.needed=needed; self.way_ids=way_ids; self.n=0; self.m=0
    def node(self, n):
        if n.id in self.needed: self.w.add_node(n); self.n+=1
    def way(self, w):
        if w.id in self.way_ids: self.w.add_way(w); self.m+=1

a=_InBox(); a.apply_file(IN); print(f"nodes in bbox: {len(a.ids):,}", flush=True)
b=_Ways(a.ids); b.apply_file(IN); del a
print(f"drivable ways: {len(b.way_ids):,}  nodes needed: {len(b.needed):,}", flush=True)
if os.path.exists(OUT): os.unlink(OUT)
wr=osmium.SimpleWriter(OUT); c=_Writer(wr,b.needed,b.way_ids); c.apply_file(IN); wr.close()
print(f"wrote {c.n:,} nodes, {c.m:,} ways -> {OUT} ({os.path.getsize(OUT)/1e6:.1f} MB)")
