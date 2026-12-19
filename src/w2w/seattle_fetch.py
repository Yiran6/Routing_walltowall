"""Download SDOT 'Seattle Streets' features around the study area (cross-check)."""
from __future__ import annotations

import json
from datetime import date

import requests

from . import config as C
from .geo import study_polygon_m, to_ll

URL = ("https://services.arcgis.com/ZOyb2t4B0UYuYNYH/arcgis/rest/services/"
       "Seattle_Streets_1/FeatureServer/0/query")


def fetch(buffer_m: float = 300) -> dict:
    w, s, e, n = to_ll(study_polygon_m().buffer(buffer_m)).bounds
    feats, offset = [], 0
    while True:
        params = {
            "where": "1=1", "outFields": "*", "f": "geojson", "outSR": 4326,
            "geometry": f"{w},{s},{e},{n}", "geometryType": "esriGeometryEnvelope",
            "inSR": 4326, "spatialRel": "esriSpatialRelIntersects",
            "resultOffset": offset, "resultRecordCount": 2000,
        }
        r = requests.get(URL, params=params, timeout=120)
        r.raise_for_status()
        d = r.json()
        batch = d.get("features", [])
        feats += batch
        if len(batch) < 2000:
            break
        offset += len(batch)
    tag = date.today().strftime("%Y%m%d")
    out = {"type": "FeatureCollection", "features": feats}
    p = C.RAW / f"seattle_streets_{tag}.geojson"
    p.write_text(json.dumps(out))
    meta = {"downloaded": date.today().isoformat(), "file": p.name,
            "n_features": len(feats), "source": URL}
    (C.RAW / "seattle_streets_meta.json").write_text(json.dumps(meta, indent=2))
    return meta


if __name__ == "__main__":
    print(fetch())
