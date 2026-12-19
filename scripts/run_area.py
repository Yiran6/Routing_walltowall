"""Run the wall-to-wall workflow for one area (pilot or full).

Usage:
    python scripts/run_area.py --area pilot --time-limit 120
    python scripts/run_area.py --area full  --time-limit 600 --omissions
"""
from __future__ import annotations

import argparse
import json
import platform
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import geopandas as gpd  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from shapely.geometry import Point  # noqa: E402

from w2w import audit as A  # noqa: E402
from w2w import config as C  # noqa: E402
from w2w import handoff as H  # noqa: E402
from w2w import network as N  # noqa: E402
from w2w import omissions as O  # noqa: E402
from w2w import solver as S  # noqa: E402
from w2w.geo import square_m, study_polygon_m, to_ll  # noqa: E402

OSM = C.RAW / "osm_roads_20261211.json"
WATER = C.RAW / "osm_water_20261211.json"
SEATTLE = C.RAW / "seattle_streets_20261211.geojson"

# Pilot square chosen by w2w.pilot.score_squares (rank 1 of 195 candidates)
PILOT_CENTER_M = (550463.6845, 5263855.0)
# Staging: on-street at 8th Ave S & S Cloverdale St, South Park (OSM node)
STAGING_NODE = 53184641
STAGING_LABEL = "8th Ave S & S Cloverdale St, South Park (OSM node 53184641) - provisional"


class StageTimer:
    """Wall-clock time per stage; written after every stage so partial runs keep their timings."""

    def __init__(self, area, path):
        self.area, self.path, self.rows = area, path, []
        self.t_last = self.t0 = time.time()

    def mark(self, stage, note="", from_start=False):
        now = time.time()
        if from_start:
            self.t_last = self.t0
        row = {"area": self.area, "stage": stage, "start": datetime.fromtimestamp(self.t_last).isoformat(timespec="seconds"),
               "end": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
               "wall_s": round(now - self.t_last, 1), "note": note}
        self.rows.append(row)
        self.t_last = now
        pd.DataFrame(self.rows).to_csv(self.path, index=False)
        line = f"[{row['end']}] {self.area}: stage '{stage}' done in {row['wall_s']:.0f}s {note}"
        print("  " + line, flush=True)
        (C.OUT / "logs").mkdir(parents=True, exist_ok=True)
        with open(C.OUT / "logs" / "status.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def note(self, msg):
        line = f"[{datetime.now().isoformat(timespec='seconds')}] {self.area}: {msg}"
        print("  " + line, flush=True)
        with open(C.OUT / "logs" / "status.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")


def keep_awake(on=True):
    """Ask Windows not to sleep while this process runs (no settings are changed)."""
    if platform.system() != "Windows":
        return
    import ctypes
    ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
    ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0))


def checkpoint(path, fn, resume):
    """Run fn() or, with --resume, load its saved result."""
    import pickle
    if resume and path.exists():
        print(f"  resume: loaded {path.name}", flush=True)
        return pickle.loads(path.read_bytes()), True
    val = fn()
    path.write_bytes(pickle.dumps(val))
    return val, False


def jdump(obj, path):
    def conv(o):
        if isinstance(o, (np.integer,)):
            return int(o)
        if isinstance(o, (np.floating,)):
            return float(o)
        if isinstance(o, set):
            return sorted(o)
        return str(o)
    Path(path).write_text(json.dumps(obj, indent=2, default=conv))


def clean(m):
    return {k: v for k, v in m.items() if k != "passes"}


def ll_of(net, seg):
    p = net.segments.at[seg, "geometry"].interpolate(0.5, normalized=True)
    q = to_ll(p)
    return q.y, q.x


def build_with_reachability(area, out1, pair_divided=False):
    """Plan step 2: check reachability, widen the connector network before concluding."""
    rec = {}
    chosen = None
    for buf in (C.CONNECTOR_BUFFER_M, C.WIDE_BUFFER_M):
        net = N.build_network(OSM, area, connector_buffer_m=buf, pair_divided=pair_divided)
        req = N.required_units(net)
        inst = S.Instance(net, req, STAGING_NODE, STAGING_NODE)
        reach = inst.reachable_arcs()
        aos = N.arcs_of_seg(net)
        bad = [u for u in req if not any(a in reach for s in net.unit_segs[u] for a in aos[s])]
        rec[f"buffer_{buf}m"] = {"segments": len(net.segments), "required_units": len(req),
                                 "unreachable_required": len(bad),
                                 "unreachable_km": float(sum(net.unit_len[u] for u in bad) / 1000),
                                 "unreachable_ids": bad}
        if chosen is None or len(bad) < chosen[2]:
            chosen = (net, inst, len(bad), buf, bad)
        if not bad:
            break
    net, inst, nbad, buf, bad = chosen
    rec["chosen_buffer_m"] = buf
    jdump(rec, out1 / "reachability.json")
    print(f"  reachability: {rec}")
    return net, inst, bad, buf


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--area", choices=["pilot", "full"], required=True)
    ap.add_argument("--time-limit", type=float, default=C.TIME_LIMIT_S)
    ap.add_argument("--omissions", action="store_true")
    ap.add_argument("--skip-compare", action="store_true")
    ap.add_argument("--resume", action="store_true", help="reuse finished stages from checkpoints")
    ap.add_argument("--no-pair-divided", action="store_true",
                    help="require both sides of divided roads (the original definition)")
    args = ap.parse_args()
    pair = C.PAIR_DIVIDED_ROADS and not args.no_pair_divided
    T0 = time.time()
    keep_awake(True)
    area = square_m(*PILOT_CENTER_M, 1000) if args.area == "pilot" else study_polygon_m()
    tag = args.area + ("_paired" if pair else "")
    out = C.OUT / tag
    d1, d2, d3, d4, d5 = [out / x for x in ("1_network", "2_route", "3_handoff", "4_exceptions", "5_omissions")]
    ck = out / "checkpoints"
    for d in (d1, d2, d3, d4, d5, ck):
        d.mkdir(parents=True, exist_ok=True)
    timer = StageTimer(tag, out / "runtime.csv")
    timer.note(f"run started (search limit {args.time_limit:.0f}s, omissions={args.omissions}, "
               f"resume={args.resume}, divided roads paired={pair})")
    water = A.load_water(WATER, area.buffer(4000))
    title = "Pilot (1 km2, South Park)" if args.area == "pilot" else "Full study area (South Park / Georgetown / Boeing Field)"

    # ------------------------------------------------------------ milestone 1
    print("[1] network + audit")
    net, inst, unreachable, buf = build_with_reachability(area, d1, pair_divided=pair)
    U = net.unit_len
    if pair:
        prow = []
        for u, ss in net.unit_segs.items():
            if len(ss) < 2:
                continue
            a, b = ss
            prow.append({"unit_id": u, "seg_a": a, "seg_b": b, "name": net.segments.at[a, "name"],
                         "highway": net.segments.at[a, "highway"],
                         "len_a_m": net.segments.at[a, "length_m"], "len_b_m": net.segments.at[b, "length_m"],
                         "unit_len_m": U[u]})
        pdf = pd.DataFrame(prow)
        pdf.to_csv(d1 / "divided_road_pairs.csv", index=False)
        if len(pdf):
            pdf["both_sides_km"] = (pdf.len_a_m + pdf.len_b_m) / 1000
            pdf["unit_km"] = pdf.unit_len_m / 1000
            ps = pdf.groupby(["name", "highway"]).agg(pairs=("unit_id", "count"),
                                                      both_sides_km=("both_sides_km", "sum"),
                                                      unit_km=("unit_km", "sum")).reset_index()
            ps.to_csv(d1 / "divided_road_pairs_summary.csv", index=False)
            print(f"  divided roads: {len(pdf)} pairs, {ps.both_sides_km.sum():.2f} km both sides -> "
                  f"{ps.unit_km.sum():.2f} km counted once")
            print(ps.to_string(index=False))
    gpd.GeoDataFrame(geometry=[area], crs=C.CRS_M).to_crs(C.CRS_LL).to_file(d1 / "boundary.geojson", driver="GeoJSON")
    jdump(A.boundary_report(area, args.area), d1 / "boundary_report.json")
    inv_area, inv_summary = A.inventory_tables(net, area)
    inv_summary.to_csv(d1 / "inventory_summary.csv", index=False)
    inv_area.to_file(d1 / "inventory.gpkg", layer="roads_in_area_all_status", driver="GPKG")
    segs_out = net.segments.drop(columns=["seg_id"]).reset_index()
    segs_out.to_file(d1 / "inventory.gpkg", layer="drivable_segments", driver="GPKG")
    rules = {k: (sorted(v) if isinstance(v, set) else v) for k, v in vars(C).items()
             if k.isupper() and not k.startswith(("ROOT", "DATA", "RAW", "OUT"))}
    jdump(rules, d1 / "eligibility_rules_and_assumptions.json")
    pd.DataFrame([{k: (v if not isinstance(v, list) else ";".join(map(str, v))) for k, v in r.items()}
                  for r in net.restrictions]).to_csv(d1 / "turn_restrictions.csv", index=False)
    checks, grade_sep, suspicious = A.spot_checks(net, area)
    pd.DataFrame(grade_sep).to_csv(d1 / "crossings_grade_separated.csv", index=False)
    pd.DataFrame(suspicious).to_csv(d1 / "crossings_same_level_no_node.csv", index=False)
    sea_summary, sea_gaps = A.seattle_crosscheck(net, area, SEATTLE)
    if len(sea_gaps):
        sea_gaps.to_crs(C.CRS_LL).to_file(d1 / "seattle_streets_unmatched.geojson", driver="GeoJSON")
    checks["seattle_crosscheck"] = sea_summary
    jdump(checks, d1 / "spot_checks.json")
    A.gaps_map(net, area, inv_area, sea_gaps, water, d1 / "gaps_map.png", f"{title}: road inventory and gaps")
    timer.mark("1 network build, reachability, audit")

    # ------------------------------------------------------------ milestone 2/3
    print(f"[2] baseline route (limit {args.time_limit:.0f}s, {len(inst.required)} required segments)")
    res, loaded = checkpoint(ck / "baseline.pkl", lambda: S.solve(inst, time_limit=args.time_limit, seed=1), args.resume)
    walk = res.walk
    met = res.metrics
    errs = S.validate_walk(net, walk, STAGING_NODE, STAGING_NODE)
    # independent recompute from the ordered route
    route_rows = []
    passes = {}
    for i, ai in enumerate(walk):
        a = net.arcs[ai]
        passes[a.seg] = passes.get(a.seg, 0) + 1
        route_rows.append({"step": i + 1, "arc": ai, "seg_id": a.seg, "osm_way_id": int(net.segments.at[a.seg, "osm_way_id"]),
                           "road": H.road_label(net, a.seg), "from_node": a.u, "to_node": a.v,
                           "length_m": a.length_m, "time_s": a.time_s, "pass_no": passes[a.seg],
                           "in_area": bool(net.segments.at[a.seg, "in_area"])})
    rdf = pd.DataFrame(route_rows)
    rdf.to_csv(d2 / "route_ordered_arcs.csv", index=False)
    rep = rdf[rdf.pass_no > 1]
    req_ids = set(inst.required)
    cov_ids = {net.unit_of[int(s)] for s in rdf.seg_id} & req_ids
    indep = {
        "route_km_from_arcs": rdf.length_m.sum() / 1000,
        "repeated_km_from_arcs": rep.length_m.sum() / 1000,
        "repeat_surcharge_min_from_arcs": C.REPEAT_SURCHARGE * rep.time_s.sum() / 60,
        "outside_km_from_arcs": rdf[~rdf.in_area].length_m.sum() / 1000,
        "covered_km_from_arcs": float(sum(U[u] for u in cov_ids) / 1000),
    }
    man = H.maneuver_list(net, walk)
    coords = H.write_gpx(net, walk, man, d3 / "route.gpx", f"w2w {args.area} baseline")
    indep["route_km_from_gpx_geodesic"] = H.gpx_length_km(coords)
    indep["uturns_from_maneuvers"] = int((man.action == "U-turn").sum())
    checks2 = {
        "legality_errors": errs,
        "matches_solver_metrics": {
            "route_km": abs(indep["route_km_from_arcs"] - met["route_km"]) < 1e-6,
            "repeated_km": abs(indep["repeated_km_from_arcs"] - met["repeated_km"]) < 1e-6,
            "repeat_surcharge": abs(indep["repeat_surcharge_min_from_arcs"] - met["repeat_surcharge_min"]) < 1e-6,
            "covered_km": abs(indep["covered_km_from_arcs"] - met["covered_km"]) < 1e-6,
            "uturns": indep["uturns_from_maneuvers"] == met["uturns"],
            "gpx_vs_utm_route_km_rel_diff": abs(indep["route_km_from_gpx_geodesic"] - met["route_km"]) / met["route_km"],
        },
        "independent": indep,
    }
    jdump(checks2, d2 / "validation.json")
    pd.DataFrame(res.log).to_csv(d2 / "search_log.csv", index=False)
    aos = N.arcs_of_seg(net)
    lb = sum(min(net.arcs[a].time_s for s in net.unit_segs[u] for a in aos[s]) for u in inst.required) / 60
    summary = {
        "area": args.area, "staging": STAGING_LABEL, "route_type": "round trip",
        "divided_roads": "one side covers the road" if pair else "both sides required",
        "connector_buffer_m": buf, **clean(met), "runtime_s": res.runtime_s, "search_iterations": len(res.log),
        "lower_bound_required_traversal_min": lb,
        "unique_eligible_km": met["required_km"], "unreachable_required_segments": len(unreachable),
        "legal": not errs,
    }
    jdump(summary, d2 / "summary.json")
    cov = net.segments[net.segments.in_area].drop(columns=["seg_id"]).reset_index()
    cov["passes"] = [met["passes"].get(s, 0) for s in cov.seg_id]
    cov["unit_id"] = [net.unit_of[s] for s in cov.seg_id]
    cov["divided_pair"] = [len(net.unit_segs[u]) > 1 for u in cov.unit_id]
    cov["unit_covered"] = [any(met["passes"].get(x, 0) > 0 for x in net.unit_segs[u]) for u in cov.unit_id]
    cov.to_crs(C.CRS_LL).to_file(d2 / "coverage.gpkg", layer="required_segments", driver="GPKG")
    cov[["seg_id", "unit_id", "divided_pair", "osm_way_id", "name", "highway", "length_m", "passes",
         "unit_covered"]].to_csv(d2 / "coverage_by_segment.csv", index=False)
    H.coverage_map(net, N.display_passes(net, met["passes"]), area, water, d2 / "coverage_map.png",
                   f"{title}: baseline coverage ({met['coverage_pct']:.1f}%)"
                   + (" - divided roads: one side counts" if pair else ""), inv_area=inv_area)
    print(f"  baseline: {clean(met)}  legal={not errs}")
    timer.mark("2 baseline route + validation", "resumed" if loaded else f"search limit {args.time_limit:.0f}s")

    # repeat-cost comparison and open route
    if not args.skip_compare:
        print("[2b] 1x repeat cost and open-route comparisons")
        comp = []
        inst1 = S.Instance(net, inst.required, STAGING_NODE, STAGING_NODE, surcharge=0.0)
        res1, loaded = checkpoint(ck / "repeat1x.pkl",
                                  lambda: S.solve(inst1, time_limit=args.time_limit, seed=1, verbose=False), args.resume)
        for name, r in (("optimized with 2x repeat cost (baseline)", res), ("optimized with no repeat penalty", res1)):
            m2 = S.evaluate(net, r.walk, req_ids, repeat_surcharge=1.0)
            m1 = S.evaluate(net, r.walk, req_ids, repeat_surcharge=0.0)
            comp.append({"run": name, "covered_km": m2["covered_km"], "coverage_pct": m2["coverage_pct"],
                         "route_km": m2["route_km"], "repeated_km": m2["repeated_km"],
                         "repeated_time_min": m2["repeated_time_min"], "uturns": m2["uturns"],
                         "estimated_driving_time_min": m2["estimated_driving_time_min"],
                         "score_2x_min": m2["score_min"], "score_1x_min": m1["score_min"],
                         "runtime_s": r.runtime_s})
        pd.DataFrame(comp).to_csv(d2 / "repeat_cost_comparison.csv", index=False)
        timer.mark("2b no-repeat-penalty run", "resumed" if loaded else f"search limit {args.time_limit:.0f}s")
        insto = S.Instance(net, inst.required, STAGING_NODE, None)
        reso, loaded = checkpoint(ck / "open_route.pkl",
                                  lambda: S.solve(insto, time_limit=args.time_limit / 2, seed=1, verbose=False), args.resume)
        mo = reso.metrics
        endn = net.arcs[reso.walk[-1]].v
        e_lat, e_lon = to_ll(Point(net.node_xy[endn])).y, to_ll(Point(net.node_xy[endn])).x
        jdump({"open_route": clean(mo), "finish_node": endn, "finish_latlon": [e_lat, e_lon],
               "legality_errors": S.validate_walk(net, reso.walk, STAGING_NODE, None),
               "saving_vs_round_trip_min": met["estimated_driving_time_min"] - mo["estimated_driving_time_min"],
               "score_saving_vs_round_trip_min": met["score_min"] - mo["score_min"],
               "runtime_s": reso.runtime_s}, d2 / "open_route_test.json")
        timer.mark("2c open-route run", "resumed" if loaded else f"search limit {args.time_limit/2:.0f}s")
        # scope sensitivity: freeways and ramps usable as connectors but not required
        fw = {"motorway", "motorway_link", "trunk", "trunk_link"}
        req_nofw = [t for t in inst.required if net.segments.at[t, "highway"] not in fw]
        instf = S.Instance(net, req_nofw, STAGING_NODE, STAGING_NODE)
        resf, loaded = checkpoint(ck / "no_freeway.pkl",
                                  lambda: S.solve(instf, time_limit=args.time_limit / 2, seed=1, verbose=False), args.resume)
        mf = resf.metrics
        jdump({"scope": "eligible roads excluding motorway/trunk and their ramps (still usable as connectors)",
               "required_km": mf["required_km"], "excluded_freeway_km": met["required_km"] - mf["required_km"],
               **clean(mf), "runtime_s": resf.runtime_s,
               "legality_errors": S.validate_walk(net, resf.walk, STAGING_NODE, STAGING_NODE),
               "saving_vs_baseline_min": met["estimated_driving_time_min"] - mf["estimated_driving_time_min"]},
              d2 / "scope_sensitivity_no_freeways.json")
        timer.mark("2d no-freeway scope run", "resumed" if loaded else f"search limit {args.time_limit/2:.0f}s")
        print(f"  1x run: {comp[1]}")
        print(f"  no-freeway scope: req {mf['required_km']:.2f} km, est {mf['estimated_driving_time_min']:.1f} min")
        print(f"  open route: est {mo['estimated_driving_time_min']:.1f} vs round trip {met['estimated_driving_time_min']:.1f}")

    # ------------------------------------------------------------ milestone 4
    print("[4] handoff")
    man.to_csv(d3 / "maneuvers.csv", index=False)
    H.maneuver_html(man, d3 / "maneuvers_printable.html", f"Wall-to-wall route - {title}", summary)
    H.maneuver_md(man, d3 / "maneuvers.md", f"Wall-to-wall route - {title}")
    H.route_map(net, walk, area, water, d3 / "route_map.png",
                f"{title}: ordered route, {met['route_km']:.1f} km, est. {met['estimated_driving_time_min']:.0f} min")
    H.interactive_map(net, walk, N.display_passes(net, met["passes"]), area, d3 / "route_interactive.html", f"w2w {args.area} baseline")
    timer.mark("4 driver handoff (GPX, maneuvers, maps)")

    # ------------------------------------------------------------ exceptions
    print("[3/5] exceptions")
    exc = []
    for r in inv_area[inv_area.status != "eligible"].itertuples():
        p = to_ll(r.geometry.interpolate(0.5, normalized=True))
        exc.append({"segment_id": f"way/{r.osm_way_id}", "osm_way_id": r.osm_way_id, "road_name": r.name,
                    "highway": r.highway, "in_area_km": r.in_area_m / 1000, "lat": p.y, "lon": p.x,
                    "scenario": "all", "category": "scope or access exclusion",
                    "reason": f"{r.status}: {r.reason}", "est_time_savings_min": None, "geometry": r.geometry})
    for s in unreachable:
        lat, lon = ll_of(net, s)
        exc.append({"segment_id": f"seg/{s}", "osm_way_id": int(net.segments.at[s, "osm_way_id"]),
                    "road_name": H.road_label(net, s), "highway": net.segments.at[s, "highway"],
                    "in_area_km": U[s] / 1000, "lat": lat, "lon": lon,
                    "scenario": "baseline", "category": "modeled reachability failure",
                    "reason": f"no legal path from staging and back within {buf} m connector network",
                    "est_time_savings_min": None, "geometry": N.unit_geometry(net, s)})
    base_cov = set(N.covered_units(net, met["passes"], inst.required))
    for s in inst.required:
        if s not in base_cov and s not in unreachable:
            lat, lon = ll_of(net, s)
            exc.append({"segment_id": f"seg/{s}", "osm_way_id": int(net.segments.at[s, "osm_way_id"]),
                        "road_name": H.road_label(net, s), "highway": net.segments.at[s, "highway"],
                        "in_area_km": U[s] / 1000, "lat": lat, "lon": lon,
                        "scenario": "baseline", "category": "unresolved map or search gap",
                        "reason": "reachable but not covered by best route found", "est_time_savings_min": None,
                        "geometry": N.unit_geometry(net, s)})
    for r in sea_gaps.itertuples() if len(sea_gaps) else []:
        if r.match != "missing from OSM":
            continue
        p = to_ll(r.geometry.interpolate(0.5, normalized=True))
        exc.append({"segment_id": f"seattle/{r.compkey}", "osm_way_id": None, "road_name": r.street,
                    "highway": "", "in_area_km": r.length_m / 1000, "lat": p.y, "lon": p.x, "scenario": "all",
                    "category": "unresolved map or search gap",
                    "reason": "in Seattle Streets but no eligible OSM road within 20 m (check map / access)",
                    "est_time_savings_min": None, "geometry": r.geometry})
    for rec in suspicious:
        p = to_ll(Point(rec["x"], rec["y"]))
        exc.append({"segment_id": f"seg/{rec['seg_a']}x{rec['seg_b']}", "osm_way_id": None,
                    "road_name": f"{rec['name_a']} x {rec['name_b']}", "highway": "", "in_area_km": 0.0,
                    "lat": p.y, "lon": p.x, "scenario": "all", "category": "unresolved map or search gap",
                    "reason": "roads cross at the same level without a shared node (check junction / grade)",
                    "est_time_savings_min": None, "geometry": Point(rec["x"], rec["y"])})
    # costly covered roads: proxy removal gain in the baseline tour
    seq = [inst.m] + res.tour + [inst.m]
    pos_of = {}
    for k in range(1, len(seq) - 1):
        pos_of.setdefault(int(inst.opt_task[seq[k]]), []).append(k)
    branches = O.dead_end_branches(net, req_ids)
    costly = []
    for g in [tuple(b) for b in branches] + [(t,) for t in inst.required]:
        pos = [p for s in g for p in pos_of.get(s, [])]
        if not pos:
            continue
        gain = O._removal_gain(inst.D, seq, pos) / 60
        costly.append((gain, g))
    costly.sort(reverse=True)
    seen = set()
    n_costly = 0
    for gain, g in costly:
        if gain < 3.0 or n_costly >= 40:
            break
        if set(g) & seen:
            continue
        seen |= set(g)
        n_costly += 1
        lat, lon = ll_of(net, g[0])
        dead = any(net.node_deg.get(net.segments.at[s, "u"]) == 1 or net.node_deg.get(net.segments.at[s, "v"]) == 1 for s in g)
        npass = max(met["passes"].get(x, 0) for s in g for x in net.unit_segs[s])
        reason = ("dead end: requires a U-turn (5 min) and a repeated return" if dead else
                  f"detour to reach / leave; up to {npass} passes")
        from shapely.ops import unary_union
        exc.append({"segment_id": "seg/" + "+".join(map(str, g)),
                    "osm_way_id": int(net.segments.at[g[0], "osm_way_id"]),
                    "road_name": H.road_label(net, g[0]), "highway": net.segments.at[g[0], "highway"],
                    "in_area_km": float(sum(U[s] for s in g) / 1000), "lat": lat, "lon": lon,
                    "scenario": "baseline", "category": "costly covered road", "reason": reason,
                    "est_time_savings_min": round(gain, 2), "est_basis": "proxy removal delta (score min), not rerouted",
                    "geometry": unary_union([N.unit_geometry(net, s) for s in g])})

    # ------------------------------------------------------------ milestone 5
    base_row = O.comparison_row("baseline", met, met, res.runtime_s)
    base_row["ranking"] = ""
    comp_rows = [base_row]
    scen_maps = {"baseline": (met["passes"], set())}
    if args.omissions:
        print("[5] omission scenarios")
        guard = O.SpatialGuard(net, inst.required, water)
        runs = ([("score", f) for f in C.PAIRED_SCORE_FLOORS] + [("repeat", f) for f in C.PAIRED_REPEAT_FLOORS]
                if pair else [("score", f) for f in C.COVERAGE_FLOORS])
        for rank, floor in runs:
            key = f"{int(round(floor*100))}" + ("_repeat" if rank == "repeat" else "")
            name = f"{int(round(floor*100))}% floor" + (" (repeat-ranked)" if rank == "repeat" else "")
            print(f"  scenario {name}", flush=True)
            t1 = time.time()
            (r, omitted, records, greedy_s), loaded = checkpoint(
                ck / f"scenario_{key}.pkl",
                lambda: O.run_scenario(inst, res, floor, guard, args.time_limit, rank=rank), args.resume)
            m = r.metrics
            row = O.comparison_row(name, m, met, time.time() - t1, floor)
            row["ranking"] = ("repeated km removed per km lost" if rank == "repeat"
                              else "score saved per km lost (drive + U-turn + repeat)")
            row["floor_met"] = m["covered_km"] >= floor * m["required_km"] - 1e-9
            row["legality_errors"] = len(S.validate_walk(net, r.walk, STAGING_NODE, STAGING_NODE))
            row["greedy_s"] = greedy_s
            comp_rows.append(row)
            om_segs = {x for u in omitted for x in net.unit_segs[u]}
            scen_maps[name] = (m["passes"], om_segs)
            pd.DataFrame(records).to_csv(d5 / f"omission_steps_{key}.csv", index=False)
            H.coverage_map(net, N.display_passes(net, m["passes"]), area, water, d5 / f"coverage_{key}.png",
                           f"{title}: {name} ({m['coverage_pct']:.1f}% covered)", omitted=om_segs, inv_area=inv_area)
            pd.DataFrame([{"step": i + 1, "arc": a, "seg_id": net.arcs[a].seg} for i, a in enumerate(r.walk)]
                         ).to_csv(d5 / f"route_{key}_ordered_arcs.csv", index=False)
            cov_now = set(N.covered_units(net, m["passes"], inst.required))
            for recd in records:
                g = recd["group"]
                not_driven = [s for s in g if s not in cov_now]
                if not not_driven:
                    continue
                lat, lon = ll_of(net, not_driven[0])
                from shapely.ops import unary_union
                exc.append({"segment_id": "seg/" + "+".join(map(str, not_driven)),
                            "osm_way_id": int(net.segments.at[not_driven[0], "osm_way_id"]),
                            "road_name": H.road_label(net, not_driven[0]),
                            "highway": net.segments.at[not_driven[0], "highway"],
                            "in_area_km": float(sum(U[s] for s in not_driven) / 1000),
                            "lat": lat, "lon": lon, "scenario": name, "category": "deliberate scenario omission",
                            "reason": ("dead-end branch" if recd["branch"] else "single segment")
                                      + f"; max distance to retained coverage {recd['max_gap_m']:.0f} m",
                            "est_time_savings_min": round(recd["est_saving_min"], 2),
                            "est_basis": "proxy delta when removed; scenario total from full rerun",
                            "geometry": unary_union([N.unit_geometry(net, s) for s in not_driven])})
            print(f"   -> {row}", flush=True)
            timer.mark(f"5 omission scenario {name}",
                       "resumed" if loaded else f"greedy {greedy_s:.0f}s + rerun limit {args.time_limit:.0f}s")
        O.omission_map(net, scen_maps, area, water, d5 / "omissions_map.png")
    comp = pd.DataFrame(comp_rows)
    comp.insert(1, "divided_roads", "one side covers" if pair else "both sides required")
    comp.to_csv(d5 / "scenario_comparison.csv", index=False)
    if pair:
        # side-by-side with the previous (both sides required) results, kept in outputs/<area>/
        prev_p = C.OUT / args.area / "5_omissions" / "scenario_comparison.csv"
        if prev_p.exists():
            prev = pd.read_csv(prev_p)
            prev.insert(1, "divided_roads", "both sides required")
            prev["scenario"] = "previous: " + prev["scenario"].astype(str)
            prev["uturn_allowance_min"] = prev.uturns * C.UTURN_ALLOWANCE_S / 60
            prev["repeat_surcharge_min"] = prev.score_min - prev.estimated_driving_time_min
            both = pd.concat([prev, comp], ignore_index=True)
            cols = ["scenario", "divided_roads", "ranking", "coverage_floor", "required_km", "covered_km",
                    "coverage_pct", "route_km", "repeated_km", "km_driven_3plus_times", "outside_km", "uturns",
                    "uturn_allowance_min", "repeat_surcharge_min", "estimated_driving_time_min", "score_min",
                    "floor_met", "legality_errors", "runtime_s"]
            both = both[[c for c in cols if c in both.columns]]
            both.to_csv(d5 / "comparison_with_previous.csv", index=False)
            print(both.round(2).to_string(index=False))

    exdf = gpd.GeoDataFrame(exc, geometry="geometry", crs=C.CRS_M)
    exdf.drop(columns="geometry").to_csv(d4 / "road_exceptions.csv", index=False)
    exdf.to_crs(C.CRS_LL).to_file(d4 / "road_exceptions.gpkg", layer="exceptions", driver="GPKG")
    exc_summary = exdf.groupby(["scenario", "category"]).agg(n=("segment_id", "count"),
                                                            km=("in_area_km", "sum")).reset_index()
    exc_summary.to_csv(d4 / "road_exceptions_summary.csv", index=False)
    exceptions_map(net, exdf, area, water, d4 / "exceptions_map.png", title)
    timer.mark("3 exceptions table + maps")

    meta = {
        "run_at": datetime.now().isoformat(timespec="seconds"), "area": args.area,
        "osm_extract": json.loads((C.RAW / "osm_extract_meta.json").read_text()),
        "seattle_streets": json.loads((C.RAW / "seattle_streets_meta.json").read_text()),
        "network": net.meta, "time_limit_s": args.time_limit, "total_runtime_s": time.time() - T0,
        "python": platform.python_version(), "staging": STAGING_LABEL,
    }
    jdump(meta, out / "run_meta.json")
    timer.mark("total", "whole run", from_start=True)
    # combined runtime table across areas
    import glob
    allrt = pd.concat([pd.read_csv(f) for f in glob.glob(str(C.OUT / "*" / "runtime.csv"))])
    (C.OUT / "logs").mkdir(exist_ok=True)
    allrt.to_csv(C.OUT / "logs" / "runtime_summary.csv", index=False)
    keep_awake(False)
    print(f"done in {time.time()-T0:.0f}s -> {out}")


def exceptions_map(net, exdf, area, water, path, title):
    import matplotlib.pyplot as plt
    from matplotlib.lines import Line2D
    fig, ax = plt.subplots(figsize=(11, 11))
    H._frame(ax, area, water, net)
    net.segments[net.segments.in_area].plot(ax=ax, color="#888888", linewidth=1, zorder=2)
    cols = {"scope or access exclusion": "#bbbbbb", "modeled reachability failure": "#000000",
            "unresolved map or search gap": "#cc00cc", "costly covered road": "#ff7f00",
            "deliberate scenario omission": "#e41a1c"}
    widths = {"scope or access exclusion": 0.8}
    for cat, col in cols.items():
        sub = exdf[exdf.category == cat]
        if not len(sub):
            continue
        pts = sub[sub.geometry.geom_type == "Point"]
        lns = sub[sub.geometry.geom_type != "Point"]
        if len(lns):
            lns.plot(ax=ax, color=col, linewidth=widths.get(cat, 3), zorder=3)
        if len(pts):
            pts.plot(ax=ax, color=col, markersize=30, marker="x", zorder=4)
    ax.legend(handles=[Line2D([], [], color=c, lw=3, label=k) for k, c in cols.items()], loc="lower left")
    ax.set_title(f"{title}: difficult and uncovered roads")
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


if __name__ == "__main__":
    main()
