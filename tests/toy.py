"""Tiny synthetic OSM networks for validation tests."""
from __future__ import annotations

import json
import math
from pathlib import Path

from shapely.geometry import box

from w2w import network as N
from w2w.geo import lonlat_to_m

LAT0, LON0 = 47.53, -122.32
DLAT = 100 / 111320.0
DLON = 100 / (111320.0 * math.cos(math.radians(LAT0)))


def node_id(i, j):
    return 1000 + 10 * i + j


def make_osm(tmp: Path, grid_nodes, ways, relations=(), name="toy.json"):
    """grid_nodes: iterable of (i, j) -> node at (i*100 m east, j*100 m north).

    ways: list of (way_id, [(i,j),...], tags)
    relations: list of dicts with type/kind/from/via/to (ids or node coords)
    """
    els = []
    for (i, j) in grid_nodes:
        els.append({"type": "node", "id": node_id(i, j),
                    "lat": LAT0 + j * DLAT, "lon": LON0 + i * DLON})
    for wid, pts, tags in ways:
        t = {"highway": "residential", "name": f"W{wid}"}
        t.update(tags)
        els.append({"type": "way", "id": wid, "nodes": [node_id(*p) for p in pts], "tags": t})
    for k, r in enumerate(relations):
        members = [{"type": "way", "ref": r["from"], "role": "from"},
                   {"type": "way", "ref": r["to"], "role": "to"}]
        if "via_node" in r:
            members.append({"type": "node", "ref": node_id(*r["via_node"]), "role": "via"})
        for vw in r.get("via_ways", []):
            members.append({"type": "way", "ref": vw, "role": "via"})
        els.append({"type": "relation", "id": 900 + k, "members": members,
                    "tags": {"type": "restriction", "restriction": r["kind"]}})
    p = tmp / name
    p.write_text(json.dumps({"elements": els}))
    return p


def area_m(i0, j0, i1, j1, pad=20):
    """Box in metres covering grid cells (i0,j0)-(i1,j1) with padding (m)."""
    x0, y0 = lonlat_to_m(LON0 + i0 * DLON, LAT0 + j0 * DLAT)
    x1, y1 = lonlat_to_m(LON0 + i1 * DLON, LAT0 + j1 * DLAT)
    return box(min(x0, x1) - pad, min(y0, y1) - pad, max(x0, x1) + pad, max(y0, y1) + pad)


def build(tmp, nodes, ways, relations=(), area=None, buffer_m=500):
    p = make_osm(tmp, nodes, ways, relations)
    if area is None:
        ii = [n[0] for n in nodes]
        jj = [n[1] for n in nodes]
        area = area_m(min(ii), min(jj), max(ii), max(jj))
    return N.build_network(p, area, connector_buffer_m=buffer_m)


def arc_between(net, a, b):
    ua, ub = node_id(*a), node_id(*b)
    for arc in net.arcs:
        if arc.u == ua and arc.v == ub:
            return arc.id
    raise KeyError((a, b))
