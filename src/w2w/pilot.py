"""Choose a ~1 km2 pilot square that exercises the plan's test features."""
from __future__ import annotations

import numpy as np
from shapely.geometry import Point

from .geo import square_m, study_polygon_m
from .network import Network


def score_squares(net: Network, side=1000.0, step=100.0):
    poly = study_polygon_m()
    minx, miny, maxx, maxy = poly.bounds
    segs = net.segments
    mids = segs.geometry.interpolate(0.5, normalized=True)
    mx, my = mids.x.values, mids.y.values
    dead = [n for n, d in net.node_deg.items() if d == 1 and n >= 0]
    dxy = np.array([net.node_xy[n] for n in dead])
    rv = [r["via_node"][0] if r.get("type") == "via_node" else net.arcs[r["chain_arcs"][0]].u
          for r in net.restrictions if r.get("applied")]
    rxy = np.array([net.node_xy[n] for n in rv])
    rows = []
    for cx in np.arange(minx + side / 2, maxx - side / 2 + 1, step):
        for cy in np.arange(miny + side / 2, maxy - side / 2 + 1, step):
            sq = square_m(cx, cy, side)
            if not poly.contains(sq):
                continue
            inside = (np.abs(mx - cx) < side / 2) & (np.abs(my - cy) < side / 2)
            sub = segs[inside]
            res_km = sub[sub.highway.isin(["residential", "unclassified", "living_street"])].length_m.sum() / 1000
            n_dead = int(((np.abs(dxy[:, 0] - cx) < side / 2) & (np.abs(dxy[:, 1] - cy) < side / 2)).sum())
            n_res = int(((np.abs(rxy[:, 0] - cx) < side / 2) & (np.abs(rxy[:, 1] - cy) < side / 2)).sum()) if len(rxy) else 0
            n_ow = int((sub.oneway != 0).sum())
            n_cross = int(segs.geometry.crosses(sq.exterior).sum()) if res_km > 0 else 0
            rows.append(dict(cx=cx, cy=cy, res_km=res_km, dead_ends=n_dead, restrictions=n_res,
                             oneway_segs=n_ow, boundary_crossings=n_cross))
    import pandas as pd
    df = pd.DataFrame(rows)
    ok = df[(df.dead_ends >= 1) & (df.restrictions >= 1) & (df.oneway_segs >= 1) & (df.boundary_crossings >= 4)].copy()
    for c in ["res_km", "dead_ends", "restrictions", "oneway_segs"]:
        ok[c + "_r"] = ok[c].rank(pct=True)
    ok["score"] = ok[["res_km_r", "dead_ends_r", "restrictions_r", "oneway_segs_r"]].mean(axis=1)
    return ok.sort_values("score", ascending=False)
