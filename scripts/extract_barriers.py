"""Extract barrier-tagged nodes in the download bbox from an OSM pbf."""
import json
import sys
from pathlib import Path

import osmium

ROOT = Path(__file__).resolve().parents[1]
meta = json.loads((ROOT / "data/raw/osm_extract_meta.json").read_text())
s, w, n, e = meta["bbox_s_w_n_e"]
pbf = Path(sys.argv[1])


class H(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.nodes = {}
        self.ts = None
        self.n_in_bbox = 0

    def node(self, o):
        lat, lon = o.location.lat, o.location.lon
        if not (s <= lat <= n and w <= lon <= e):
            return
        self.n_in_bbox += 1
        if "barrier" in o.tags:
            self.nodes[o.id] = {t.k: t.v for t in o.tags}
            self.nodes[o.id]["_lat"], self.nodes[o.id]["_lon"] = lat, lon


h = H()
h.apply_file(str(pbf))
hdr = osmium.io.Reader(str(pbf), osmium.osm.osm_entity_bits.NOTHING).header()
out = {"source": pbf.name, "replication_timestamp": hdr.get("osmosis_replication_timestamp", ""),
       "bbox_s_w_n_e": [s, w, n, e], "nodes_in_bbox": h.n_in_bbox, "nodes": {str(k): v for k, v in h.nodes.items()}}
(ROOT / "data/raw/barrier_nodes.json").write_text(json.dumps(out, indent=1))
from collections import Counter
print(out["replication_timestamp"], h.n_in_bbox, len(h.nodes), Counter(v["barrier"] for v in h.nodes.values()).most_common(12))
