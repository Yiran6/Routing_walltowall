"""Milestone 5: minimise the score at coverage floors (99%, 95%) with spatial guards."""
from __future__ import annotations

import time
from collections import defaultdict

import geopandas as gpd
import matplotlib
import numpy as np
import pandas as pd
from scipy.spatial import cKDTree
from shapely.geometry import LineString
from shapely.ops import unary_union
from shapely.prepared import prep

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

from . import config as C  # noqa: E402
from . import solver as S  # noqa: E402
from . import network as N  # noqa: E402
from .network import Network  # noqa: E402


def dead_end_branches(net: Network, required: set[int]) -> list[list[int]]:
    """Chains from a dead end back to the first junction (degree >= 3)."""
    adj = defaultdict(list)
    for r in net.segments.itertuples():
        adj[r.u].append((r.seg_id, r.v))
        adj[r.v].append((r.seg_id, r.u))
    out = []
    for n, d in net.node_deg.items():
        if d != 1 or n < 0:
            continue
        chain, cur, prev_seg = [], n, None
        while True:
            nxt = [(s, o) for s, o in adj[cur] if s != prev_seg]
            if not nxt:
                break
            s, o = nxt[0]
            chain.append(s)
            prev_seg, cur = s, o
            if net.node_deg.get(cur, 0) != 2:
                break
        g = []
        for s in chain:
            u = net.unit_of.get(s, s)
            if u in required and u not in g:
                g.append(u)
        if g:
            out.append(g)
    return out


def _ulen(net, u):
    return net.unit_len[u] if u in net.unit_len else float(net.segments.at[u, "length_m"])


class SpatialGuard:
    def __init__(self, net: Network, required: list[int], water, step=20.0):
        self.net = net
        segs = net.segments
        # points are owned by coverage units (both sides of a divided road)
        pts, owner = [], []
        for u in required:
            for s in net.unit_segs.get(u, [u]):
                g = segs.at[s, "geometry"]
                n = max(2, int(g.length // step) + 1)
                for d in np.linspace(0, g.length, n):
                    p = g.interpolate(d)
                    pts.append((p.x, p.y))
                    owner.append(u)
        self.pts = np.array(pts)
        self.owner = np.array(owner)
        self.tree = cKDTree(self.pts)
        self.len_per_pt = {}
        cnt = defaultdict(int)
        for s in owner:
            cnt[s] += 1
        for u in required:
            self.len_per_pt[u] = _ulen(net, u) / cnt[u]
        fw = segs[segs.highway.isin(["motorway", "trunk"])]
        bar = [water] if water is not None and not water.is_empty else []
        if len(fw):
            bar.append(unary_union(list(fw.geometry)))
        self.barrier = prep(unary_union(bar)) if bar else None
        cs = C.GRID_CELL_M
        self.cell = [(int(x // cs), int(y // cs)) for x, y in self.pts]
        self.cell_total = defaultdict(float)
        for c, s in zip(self.cell, self.owner):
            self.cell_total[c] += self.len_per_pt[s]

    def max_gap(self, group: list[int], retained: set[int]) -> float:
        """Largest distance from points of ``group`` to retained coverage (barrier-aware)."""
        gset = set(group)
        idx = np.where(np.isin(self.owner, list(gset)))[0]
        worst = 0.0
        for i in idx:
            p = self.pts[i]
            ds, js = self.tree.query(p, k=40, distance_upper_bound=C.NEARBY_M * 1.5)
            best = np.inf
            for d, j in zip(np.atleast_1d(ds), np.atleast_1d(js)):
                if not np.isfinite(d):
                    break
                o = self.owner[j]
                if o in gset or o not in retained:
                    continue
                # reaching retained coverage across the river or a freeway does
                # not count as nearby (this also protects freeway mainlines)
                if self.barrier is not None and self.barrier.intersects(LineString([p, self.pts[j]])):
                    continue
                best = d
                break
            worst = max(worst, best)
            if worst > C.NEARBY_M:
                return worst
        return worst

    def cells_ok(self, group: list[int], retained: set[int]) -> bool:
        gset = set(group)
        after = defaultdict(float)
        touched = set()
        for c, s in zip(self.cell, self.owner):
            if s in gset:
                touched.add(c)
        for c, s in zip(self.cell, self.owner):
            if c in touched and s in retained and s not in gset:
                after[c] += self.len_per_pt[s]
        for c in touched:
            tot = self.cell_total[c]
            if tot >= C.MIN_CELL_KM * 1000 and after[c] < C.MIN_CELL_RETAIN * tot:
                return False
        return True


def _removal_gain(D, seq, positions):
    """Proxy saving from deleting the tasks at ``positions`` (indices into seq)."""
    if not positions:
        return 0.0
    pos = sorted(positions)
    gain = 0.0
    runs = []
    s = pos[0]
    prev = s
    for p in pos[1:]:
        if p == prev + 1:
            prev = p
            continue
        runs.append((s, prev))
        s = prev = p
    runs.append((s, prev))
    for a, b in runs:
        inner = sum(D[seq[k], seq[k + 1]] for k in range(a, b))
        gain += D[seq[a - 1], seq[a]] + inner + D[seq[b], seq[b + 1]] - D[seq[a - 1], seq[b + 1]]
    return gain


def run_scenario(inst: S.Instance, base: S.Result, floor: float, guard: SpatialGuard,
                 time_limit: float, verbose=True, rank: str = "score"):
    """Greedy omissions down to ``floor``, then a full re-solve.

    rank="score":  drop the groups that save the most score (drive time +
                   U-turn allowance + repeat surcharge) per km of coverage lost.
    rank="repeat": drop the groups that remove the most repeated km per km of
                   coverage lost (measured by replaying the walk without them).
    """
    net = inst.net
    req = list(inst.required)
    req_set = set(req)
    req_km = sum(_ulen(net, u) for u in req) / 1000
    floor_km = floor * req_km
    tour = list(base.tour)
    omitted, records = set(), []
    branches = dead_end_branches(net, req_set)
    groups = [tuple(b) for b in branches if len(b) > 1] + [(t,) for t in req]
    t0 = time.time()
    met = base.metrics
    since_ls = 0
    while True:
        passes = met["passes"]
        covered = set(N.covered_units(net, passes, req))
        cov_km = sum(_ulen(net, u) for u in covered) / 1000
        seq = [inst.m] + tour + [inst.m]
        pos_of = defaultdict(list)
        for k in range(1, len(seq) - 1):
            pos_of[int(inst.opt_task[seq[k]])].append(k)
        cands = []
        for g in groups:
            if any(s in omitted for s in g):
                continue
            # conservative: assume the group's covered length is lost; the replay
            # after the move credits any of it that connectors still drive
            lost = [s for s in g if s in covered]
            if not lost or not any(pos_of.get(s) for s in g):
                continue
            loss_km = sum(_ulen(net, u) for u in lost) / 1000
            if cov_km - loss_km < floor_km - 1e-9:
                continue
            positions = [p for s in g for p in pos_of.get(s, [])]
            gain = _removal_gain(inst.D, seq, positions)
            if gain <= 1.0:
                continue
            cands.append((gain / max(loss_km, 1e-3), gain, loss_km, g))
        if not cands:
            break
        if rank == "repeat":
            # replay the walk without each of the strongest candidates
            cands.sort(key=lambda c: -c[1])
            scored = []
            for ratio, gain, loss_km, g in cands[:C.REPEAT_RANK_CANDIDATES]:
                drop = set(g)
                t2 = [o for o in tour if int(inst.opt_task[o]) not in drop]
                if not S.feasible(inst, t2):
                    continue
                m2 = S.evaluate(net, inst.walk_arcs(t2), req_set, repeat_surcharge=inst.surcharge)
                rep_red = met["repeated_km"] - m2["repeated_km"]
                real_loss = met["covered_km"] - m2["covered_km"]
                if rep_red <= 0.005 or m2["covered_km"] < floor_km - 1e-9:
                    continue
                scored.append((rep_red / max(real_loss, 0.01), gain, loss_km, g, rep_red))
            scored.sort(key=lambda c: -c[0])
            cands = scored
        else:
            cands = [(r, gn, lk, g, None) for r, gn, lk, g in sorted(cands, key=lambda c: -c[0])]
        chosen = None
        for ratio, gain, loss_km, g, rep_red in cands[:200]:
            retained = covered - set(g)
            gap = guard.max_gap(list(g), retained)
            if gap > C.NEARBY_M:
                continue
            if not guard.cells_ok(list(g), retained):
                continue
            chosen = (ratio, gain, loss_km, g, gap, rep_red)
            break
        if chosen is None:
            break
        ratio, gain, loss_km, g, gap, rep_red = chosen
        drop = set(g)
        tour = [o for o in tour if int(inst.opt_task[o]) not in drop]
        omitted |= drop
        inst.optional = set(omitted)
        records.append({"group": list(g), "est_saving_min": gain / 60, "loss_km": loss_km,
                        "max_gap_m": gap, "branch": len(g) > 1, "rank": rank,
                        "est_repeat_km_removed": rep_red})
        since_ls += 1
        must = req_set - omitted
        if since_ls >= 5:
            tour = S.local_search(inst, tour, must, time.time() + 60)
            since_ls = 0
        else:
            tour = S.repair(inst, tour, must)
        walk = inst.walk_arcs(tour)
        met = S.evaluate(net, walk, req_set, repeat_surcharge=inst.surcharge)
        if verbose:
            print(f"   omit {g} est -{gain/60:.1f} min, loss {loss_km*1000:.0f} m, gap {gap:.0f} m -> "
                  f"cov {met['coverage_pct']:.2f}% score {met['score_min']:.1f} "
                  f"repeat {met['repeated_km']:.1f} km uturns {met['uturns']}", flush=True)
    greedy_s = time.time() - t0
    must = req_set - omitted
    res = S.solve(inst, time_limit=time_limit, init_tour=tour, cover_set=must, floor_km=floor_km,
                  verbose=False)
    inst.optional = set()
    return res, omitted, records, greedy_s


def comparison_row(name, met, base_met, runtime_s, floor=None):
    saved = base_met["estimated_driving_time_min"] - met["estimated_driving_time_min"]
    omit_km = met["required_km"] - met["covered_km"]
    base_omit = base_met["required_km"] - base_met["covered_km"]
    return {
        "scenario": name, "coverage_floor": floor, "required_km": met["required_km"],
        "covered_km": met["covered_km"], "coverage_pct": met["coverage_pct"],
        "omitted_km": omit_km, "omitted_pct": 100 * omit_km / met["required_km"],
        "route_km": met["route_km"], "repeated_km": met["repeated_km"],
        "km_driven_3plus_times": met.get("km_driven_3plus_times"), "outside_km": met["outside_km"],
        "uturns": met["uturns"], "uturn_allowance_min": met["uturn_allowance_min"],
        "repeat_surcharge_min": met["repeat_surcharge_min"], "estimated_driving_time_min": met["estimated_driving_time_min"],
        "score_min": met["score_min"], "time_saved_min": saved,
        "time_saved_pct": 100 * saved / base_met["estimated_driving_time_min"],
        "score_saved_min": base_met["score_min"] - met["score_min"],
        "min_saved_per_km_omitted": saved / (omit_km - base_omit) if omit_km - base_omit > 1e-6 else None,
        "runtime_s": runtime_s,
    }


def omission_map(net: Network, scen: dict, area_poly_m, water, path):
    """Side-by-side panels: omitted segments and 250 m-cell concentration."""
    n = len(scen)
    ncol = min(n, 3)
    nrow = -(-n // ncol)
    fig, axes = plt.subplots(nrow, ncol, figsize=(9 * ncol, 9 * nrow))
    axes = np.atleast_1d(axes).ravel()
    for ax in axes[n:]:
        ax.set_visible(False)
    segs = net.segments
    cs = C.GRID_CELL_M
    for ax, (name, (passes, omitted)) in zip(axes, scen.items()):
        passes = N.display_passes(net, passes)
        if water is not None and not water.is_empty:
            gpd.GeoSeries([water], crs=C.CRS_M).plot(ax=ax, color="#cfe3f3", zorder=0)
        req = segs[segs.in_area]
        unc = [s for s in req.index if passes.get(s, 0) == 0]
        # concentration grid
        cell_km = defaultdict(float)
        for s in unc:
            g = segs.at[s, "geometry"]
            for d in np.arange(0, g.length, 10):
                p = g.interpolate(d)
                cell_km[(int(p.x // cs), int(p.y // cs))] += 0.01
        from shapely.geometry import box
        if cell_km:
            cells = gpd.GeoDataFrame({"km": list(cell_km.values())},
                                     geometry=[box(i * cs, j * cs, (i + 1) * cs, (j + 1) * cs) for i, j in cell_km],
                                     crs=C.CRS_M)
            cells.plot(ax=ax, column="km", cmap="Reds", alpha=0.45, zorder=1, legend=True,
                       legend_kwds={"label": "uncovered km per 250 m cell", "shrink": 0.6})
        req.plot(ax=ax, color="#999999", linewidth=0.9, zorder=2)
        if unc:
            segs.loc[unc].plot(ax=ax, color="#d7191c", linewidth=3, zorder=3)
        gpd.GeoSeries([area_poly_m.exterior], crs=C.CRS_M).plot(ax=ax, color="black", linewidth=1.5,
                                                                 linestyle="--", zorder=4)
        km = segs.loc[unc, "length_m"].sum() / 1000 if unc else 0
        ax.set_title(f"{name}: {len(unc)} uncovered segments, {km:.2f} km")
        minx, miny, maxx, maxy = area_poly_m.buffer(150).bounds
        ax.set_xlim(minx, maxx)
        ax.set_ylim(miny, maxy)
        ax.set_aspect("equal")
        ax.set_xticks([])
        ax.set_yticks([])
    fig.tight_layout()
    fig.savefig(path, dpi=120)
    plt.close(fig)
