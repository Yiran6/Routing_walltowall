"""Milestone 1: road inventory, eligibility, gap map and independent spot checks."""
from __future__ import annotations

import json
from collections import defaultdict

import geopandas as gpd
import matplotlib
import numpy as np
import pandas as pd
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import polygonize, unary_union
from shapely.strtree import STRtree

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

from . import config as C  # noqa: E402
from .geo import GEOD, geodesic_area_perimeter, to_ll, to_m  # noqa: E402
from .network import Network  # noqa: E402


# --------------------------------------------------------------------------
def load_water(path, clip_poly_m=None):
    d = json.loads(open(path).read())
    lines, polys = [], []
    for el in d["elements"]:
        if el["type"] == "way" and "geometry" in el:
            pts = [(p["lon"], p["lat"]) for p in el["geometry"]]
            if len(pts) >= 4 and pts[0] == pts[-1]:
                polys.append(Polygon(pts))
            elif len(pts) >= 2:
                lines.append(LineString(pts))
        elif el["type"] == "relation":
            for m in el.get("members", []):
                if m.get("geometry") and m.get("role") in ("outer", ""):
                    pts = [(p["lon"], p["lat"]) for p in m["geometry"] if p]
                    if len(pts) >= 2:
                        lines.append(LineString(pts))
    polys += list(polygonize(unary_union(lines))) if lines else []
    polys = [p.buffer(0) for p in polys if p.is_valid or p.buffer(0).is_valid]
    if not polys:
        return None
    water = to_m(unary_union(polys))
    if clip_poly_m is not None:
        water = water.intersection(clip_poly_m)
    return water


# --------------------------------------------------------------------------
def boundary_report(area_poly_m, name):
    ll = to_ll(area_poly_m)
    a, p = geodesic_area_perimeter(ll)
    rep = {"area": name, "area_km2_geodesic": a / 1e6, "perimeter_km_geodesic": p / 1000,
           "area_km2_utm": area_poly_m.area / 1e6}
    if name == "full":
        rep["slide_area_km2"] = C.SLIDE_AREA_KM2
        rep["slide_perimeter_km"] = C.SLIDE_PERIMETER_KM
    return rep


def inventory_tables(net: Network, area_poly_m):
    inv = net.inventory.copy()
    inv["geometry"] = inv.geometry.intersection(area_poly_m)
    inv = inv[~inv.geometry.is_empty & (inv.in_area_m > 0.5)].copy()
    summ = (inv.groupby(["status", "reason", "highway"]).in_area_m.sum().div(1000)
            .rename("in_area_km").reset_index().sort_values(["status", "in_area_km"], ascending=[True, False]))
    return inv, summ


def spot_checks(net: Network, area_poly_m, seed=0):
    rng = np.random.default_rng(seed)
    segs = net.segments
    req = segs[segs.in_area]
    out = {}
    # (a) clipped length: UTM vs geodesic, and segment sum vs inventory clip
    ll = to_ll_series(req.geometry)
    geod = np.array([GEOD.geometry_length(g) for g in ll])
    utm = req.length_m.values
    out["length_total_utm_km"] = float(utm.sum() / 1000)
    out["length_total_geodesic_km"] = float(geod.sum() / 1000)
    out["length_utm_vs_geodesic_rel_diff"] = float(abs(utm.sum() - geod.sum()) / geod.sum())
    inv_elig = net.inventory[net.inventory.status == "eligible"]
    out["inventory_clip_eligible_km"] = float(inv_elig.in_area_m.sum() / 1000)
    out["segment_vs_inventory_clip_rel_diff"] = float(abs(utm.sum() / 1000 - out["inventory_clip_eligible_km"])
                                                     / out["inventory_clip_eligible_km"])
    idx = rng.choice(len(req), size=min(12, len(req)), replace=False)
    out["length_sample"] = [
        {"seg_id": int(req.index[i]), "name": req.iloc[i]["name"], "highway": req.iloc[i]["highway"],
         "utm_m": round(float(utm[i]), 1), "geodesic_m": round(float(geod[i]), 1)} for i in idx]
    # boundary splitting: crossing pieces must sum to the original crossing length
    cross = segs[(segs.u < 0) | (segs.v < 0)]
    out["boundary_virtual_nodes"] = int(len({n for n in list(cross.u) + list(cross.v) if n < 0}))
    out["boundary_split_pieces"] = int(len(cross))
    # (b) directionality
    arcs_per_seg = defaultdict(int)
    for a in net.arcs:
        arcs_per_seg[a.seg] += 1
    bad_dir = [int(s) for s, r in segs.iterrows()
               if arcs_per_seg[s] != (2 if r.oneway == 0 else 1)]
    out["directionality_mismatches"] = bad_dir
    out["required_oneway_segments"] = int((req.oneway != 0).sum())
    out["required_oneway_km"] = float(req[req.oneway != 0].length_m.sum() / 1000)
    ow_sample = req[req.oneway != 0].sample(min(8, int((req.oneway != 0).sum())), random_state=seed)
    out["oneway_sample"] = [{"seg_id": int(i), "name": r["name"], "highway": r.highway,
                             "osm_way_id": int(r.osm_way_id), "oneway": int(r.oneway)}
                            for i, r in ow_sample.iterrows()]
    # (c) separated carriageways: same-name one-way pairs running in parallel
    ow = req[(req.oneway != 0) & (req["name"] != "")]
    pairs = []
    tree = STRtree(list(ow.geometry))
    owl = list(ow.itertuples())
    for i, r in enumerate(owl):
        for j in tree.query(r.geometry.buffer(40)):
            if j <= i:
                continue
            q = owl[j]
            if q.name != r.name or q.osm_way_id == r.osm_way_id:
                continue
            if r.geometry.distance(q.geometry) > 5 and r.geometry.hausdorff_distance(q.geometry) < 80:
                pairs.append((int(r.seg_id), int(q.seg_id), r.name))
    dual_names = sorted({p[2] for p in pairs})
    out["separated_carriageway_pairs"] = len(pairs)
    out["separated_carriageway_roads"] = dual_names
    # (d) crossings without a shared node
    allg = list(segs.geometry)
    tree = STRtree(allg)
    grade_sep, suspicious = [], []
    for i, r in enumerate(segs.itertuples()):
        if not area_poly_m.buffer(50).intersects(r.geometry):
            continue
        for j in tree.query(r.geometry):
            if j <= i:
                continue
            q = segs.iloc[j]
            if {r.u, r.v} & {q.u, q.v}:
                continue
            inter = r.geometry.intersection(q.geometry)
            if inter.is_empty or inter.geom_type not in ("Point", "MultiPoint"):
                continue
            levels_differ = (r.bridge or r.tunnel or q.bridge or q.tunnel or (r.layer or "0") != (q.layer or "0"))
            rec = {"seg_a": int(r.seg_id), "name_a": r.name, "seg_b": int(q.seg_id), "name_b": q["name"],
                   "bridge_a": r.bridge, "bridge_b": q.bridge, "layer_a": r.layer, "layer_b": q.layer,
                   "x": inter.centroid.x, "y": inter.centroid.y}
            (grade_sep if levels_differ else suspicious).append(rec)
    # connectivity check: no transition between crossing segments
    arcs_of = defaultdict(list)
    for a in net.arcs:
        arcs_of[a.seg].append(a.id)
    connected = 0
    for rec in grade_sep + suspicious:
        A, B = set(arcs_of[rec["seg_a"]]), set(arcs_of[rec["seg_b"]])
        for s in range(net.n_states):
            if net.state_arc[s] in A and any(net.state_arc[t] in B for t, _, _ in net.trans[s]):
                connected += 1
                break
    out["grade_separated_crossings"] = len(grade_sep)
    out["same_level_crossings_without_node"] = len(suspicious)
    out["crossings_wrongly_connected"] = connected
    return out, grade_sep, suspicious


def to_ll_series(geoms):
    return gpd.GeoSeries(list(geoms), crs=C.CRS_M).to_crs(C.CRS_LL)


def seattle_crosscheck(net: Network, area_poly_m, seattle_path, tol_m=20.0):
    sea = gpd.read_file(seattle_path).to_crs(C.CRS_M)
    sea = sea[sea.STATUS.str.strip() == "INSVC"].copy()
    sea["geometry"] = sea.geometry.intersection(area_poly_m)
    sea = sea[~sea.geometry.is_empty & (sea.geometry.length > 5)]
    segs = net.segments[net.segments.in_area]
    inv = net.inventory[net.inventory.in_area_m > 0]
    elig_union = unary_union(list(segs.geometry)).buffer(tol_m)
    any_union = unary_union(list(inv.geometry)).buffer(tol_m)
    rows = []
    for r in sea.itertuples():
        g = r.geometry
        frac_elig = g.intersection(elig_union).length / g.length
        frac_any = g.intersection(any_union).length / g.length
        if frac_elig < 0.5:
            rows.append({"compkey": r.COMPKEY, "street": r.UNITDESC, "length_m": g.length,
                         "seattle_speed": r.SPEEDLIMIT, "art": r.ARTDESCRIPT,
                         "match": "in OSM but not eligible" if frac_any >= 0.5 else "missing from OSM",
                         "geometry": g})
    gaps = gpd.GeoDataFrame(rows, geometry="geometry", crs=C.CRS_M) if rows else \
        gpd.GeoDataFrame({"geometry": []}, geometry="geometry", crs=C.CRS_M)
    # one-way and speed agreement on matched segments
    stree = STRtree(list(segs.geometry))
    seglist = list(segs.itertuples())
    ow_agree = ow_dis = 0
    speed_pairs = []
    dis = []
    for r in sea.itertuples():
        mid = r.geometry.interpolate(0.5, normalized=True)
        cand = stree.query(mid.buffer(tol_m))
        if len(cand) == 0:
            continue
        best = min(cand, key=lambda k: seglist[k].geometry.distance(mid))
        s = seglist[best]
        if s.geometry.distance(mid) > tol_m:
            continue
        sea_ow = r.ONEWAY == "Y"
        osm_ow = s.oneway != 0
        if sea_ow == osm_ow:
            ow_agree += 1
        else:
            ow_dis += 1
            dis.append({"street": r.UNITDESC, "seattle_oneway": r.ONEWAY, "osm_oneway": int(s.oneway),
                        "seg_id": int(s.seg_id), "osm_way_id": int(s.osm_way_id)})
        if r.SPEEDLIMIT and r.SPEEDLIMIT > 0:
            speed_pairs.append((r.SPEEDLIMIT, s.speed_mps / 0.44704 /
                                (C.FREEWAY_SPEED_FACTOR if s.highway in C.FREEWAY_CLASSES else C.URBAN_SPEED_FACTOR)))
    sp = np.array(speed_pairs) if speed_pairs else np.zeros((0, 2))
    summary = {
        "seattle_segments_in_area": int(len(sea)), "seattle_km_in_area": float(sea.geometry.length.sum() / 1000),
        "seattle_not_matched_to_eligible_osm": int(len(gaps)),
        "seattle_unmatched_km": float(gaps.geometry.length.sum() / 1000) if len(gaps) else 0.0,
        "unmatched_by_type": gaps.groupby("match").length_m.sum().div(1000).round(3).to_dict() if len(gaps) else {},
        "oneway_agree": ow_agree, "oneway_disagree": ow_dis, "oneway_disagreements": dis,
        "speed_limit_exact_match_share": float(np.mean(np.isclose(sp[:, 0], sp[:, 1]))) if len(sp) else None,
        "speed_limit_mean_abs_diff_mph": float(np.mean(np.abs(sp[:, 0] - sp[:, 1]))) if len(sp) else None,
        "note": "Seattle Streets covers City of Seattle right-of-way only; tolerance %.0f m" % tol_m,
    }
    return summary, gaps


def gaps_map(net: Network, area_poly_m, inv_area, sea_gaps, water, path, title):
    fig, ax = plt.subplots(figsize=(11, 11))
    if water is not None and not water.is_empty:
        gpd.GeoSeries([water], crs=C.CRS_M).plot(ax=ax, color="#cfe3f3", zorder=0)
    segs = net.segments
    segs[~segs.in_area].plot(ax=ax, color="#d0d0d0", linewidth=0.6, zorder=1)
    segs[segs.in_area].plot(ax=ax, color="#333333", linewidth=1.3, zorder=3)
    colors = {"review": "#e69f00", "excluded": "#d55e00"}
    for st, col in colors.items():
        sub = inv_area[inv_area.status == st]
        if len(sub):
            sub.plot(ax=ax, color=col, linewidth=1.0, zorder=2)
    if sea_gaps is not None and len(sea_gaps):
        sea_gaps.plot(ax=ax, color="#cc00cc", linewidth=3, zorder=4, alpha=0.8)
    gpd.GeoSeries([area_poly_m.exterior], crs=C.CRS_M).plot(ax=ax, color="black", linewidth=2, linestyle="--", zorder=5)
    from matplotlib.lines import Line2D
    handles = [Line2D([], [], color="#333333", lw=2, label="eligible (required)"),
               Line2D([], [], color="#e69f00", lw=2, label="review: service / alley / track"),
               Line2D([], [], color="#d55e00", lw=2, label="excluded: private / restricted"),
               Line2D([], [], color="#cc00cc", lw=3, label="Seattle Streets not matched to eligible OSM"),
               Line2D([], [], color="#d0d0d0", lw=2, label="connector network (outside)"),
               Line2D([], [], color="black", lw=2, ls="--", label="boundary")]
    ax.legend(handles=handles, loc="lower left", fontsize=9)
    minx, miny, maxx, maxy = area_poly_m.buffer(150).bounds
    ax.set_xlim(minx, maxx)
    ax.set_ylim(miny, maxy)
    ax.set_aspect("equal")
    ax.set_xticks([])
    ax.set_yticks([])
    ax.set_xlabel("")
    ax.set_ylabel("")
    ax.set_title(title)
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)
