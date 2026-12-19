"""Download a dated OpenStreetMap extract (roads, turn restrictions, water)."""
from __future__ import annotations

import json
import time
from datetime import date

import requests
from shapely.geometry import Polygon

from . import config as C
from .geo import study_polygon_m, to_ll

OVERPASS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
HEADERS = {"User-Agent": "w2w-routing-research/0.1"}


def _bbox(buffer_m: float):
    poly_ll = to_ll(study_polygon_m().buffer(buffer_m))
    w, s, e, n = poly_ll.bounds
    return s, w, n, e


def _query(q: str) -> dict:
    last = None
    for url in OVERPASS:
        for attempt in range(3):
            try:
                r = requests.post(url, data={"data": q}, headers=HEADERS, timeout=300)
                if r.status_code == 200:
                    return r.json()
                last = f"{url} HTTP {r.status_code}: {r.text[:200]}"
            except Exception as exc:  # network hiccup
                last = f"{url}: {exc}"
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"Overpass failed: {last}")


def fetch(buffer_m: float = C.DOWNLOAD_BUFFER_M) -> dict:
    s, w, n, e = _bbox(buffer_m)
    bb = f"{s:.6f},{w:.6f},{n:.6f},{e:.6f}"
    roads_q = f"""
[out:json][timeout:240];
(
  way["highway"]({bb});
  relation["type"="restriction"]({bb});
);
out body;
>;
out skel qt;
"""
    water_q = f"""
[out:json][timeout:240];
(
  way["natural"="water"]({bb});
  relation["natural"="water"]({bb});
  way["waterway"="riverbank"]({bb});
);
out geom;
"""
    roads = _query(roads_q)
    water = _query(water_q)
    stamp = roads.get("osm3s", {}).get("timestamp_osm_base", "unknown")
    tag = date.today().strftime("%Y%m%d")
    C.RAW.mkdir(parents=True, exist_ok=True)
    rp = C.RAW / f"osm_roads_{tag}.json"
    wp = C.RAW / f"osm_water_{tag}.json"
    rp.write_text(json.dumps(roads))
    wp.write_text(json.dumps(water))
    meta = {
        "downloaded": date.today().isoformat(),
        "osm_base_timestamp": stamp,
        "bbox_s_w_n_e": [s, w, n, e],
        "buffer_m": buffer_m,
        "roads_file": rp.name,
        "water_file": wp.name,
        "n_elements_roads": len(roads["elements"]),
        "n_elements_water": len(water["elements"]),
    }
    (C.RAW / "osm_extract_meta.json").write_text(json.dumps(meta, indent=2))
    return meta


if __name__ == "__main__":
    print(json.dumps(fetch(), indent=2))
