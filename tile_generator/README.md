# Offline map tile generator

Builds the South Africa tiles that mapd reads on the car. Not used by openpilot at runtime. Copied unchanged from
`GrtBr/sunnypilot` `300e6f1975` on 2026-12-17.

- `generate_tiles_ver4.py`: current version. `ver3b` made the tiles of 2026-10-12. Older versions are kept for reference.
- `mapd_sim.py`: curve maths, must be in the same folder. (Its drive-log options still point at the old sunnypilot folder.)
- `test_merge_order_ver4.py`, `test_tag_repeat_ver3.py`: unit tests. `parity_check*.py`: tile checks.
- `clip_pbf.py`: cuts a smaller map. `clip_pbf_drive_analysis.py`: a second, simpler clipper. `viz_tiles.py`: draws tiles on a map.

Build, on a PC with 8 GB+ of memory (not the Pi5), with Python 3.12:

    python -m pip install osmium pycapnp numpy folium requests
    python test_merge_order_ver4.py                              # last line: 12 passed
    python generate_tiles_ver4.py south-africa-latest.osm.pbf    # writes "offline" next to the map file

Use a new, empty folder. The whole country took about 5 hours. Run `parity_check_ver4.py` only on a clip: on the whole
country it needs far more memory than the build. Map file: Geofabrik `south-africa-latest.osm.pbf`.
