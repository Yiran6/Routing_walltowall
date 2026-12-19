"""Mixed rural postman with turn restrictions and penalties.

Formulation (after Corberan et al. 2002): each required segment is a task with
one option per legal travel direction. A route is an ordered list of task
options joined by legal shortest paths in the turn-aware state graph. Tasks
crossed by connectors are credited, so the solver may drop them.

Connector paths are weighted with a repeat proxy (``w_rep`` x traversal time),
because nearly every connector pass is a repeat pass. Every candidate is scored
by replaying the actual ordered walk (``evaluate``), so the true repeat
surcharge reflects the whole walk.
"""
from __future__ import annotations

import random
import time
from dataclasses import dataclass, field

import numpy as np
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import dijkstra

from . import config as C
from .network import Network, arcs_of_seg, covered_units, uturn_allowed, _turn_kind, turn_cost

INF = float("inf")
BIG = 1e9  # infeasible connection


# --------------------------------------------------------------------------
# Walk evaluation (the score of record)
# --------------------------------------------------------------------------
def evaluate(net: Network, walk_arcs: list[int], required: set[int],
             repeat_surcharge: float = C.REPEAT_SURCHARGE,
             turn_costs: list[float] | None = None, turn_kinds: list[str] | None = None) -> dict:
    """Score an ordered arc walk independently of how it was produced.

    Turn delays/kinds are recomputed from arc bearings unless given.
    """
    segs = net.segments
    arcs = net.arcs
    ina = getattr(net, "_in_area_cache", None)
    if ina is None:
        ina = {int(s): bool(v) for s, v in segs.in_area.items()}
        net._in_area_cache = ina
    passes = {}
    base_drive = 0.0
    turn_delay = 0.0
    surcharge = 0.0
    uturns = 0
    route_m = rep_m = out_m = out_s = rep_s = 0.0
    for i, ai in enumerate(walk_arcs):
        a = arcs[ai]
        k = passes.get(a.seg, 0)
        passes[a.seg] = k + 1
        base_drive += a.time_s
        route_m += a.length_m
        if k >= 1:
            surcharge += repeat_surcharge * a.time_s
            rep_m += a.length_m
            rep_s += a.time_s
        if not ina[a.seg]:
            out_m += a.length_m
            out_s += a.time_s
        if i > 0:
            p = arcs[walk_arcs[i - 1]]
            if p.seg == a.seg and p.u == a.v:
                uturns += 1
            else:
                kind, _ = _turn_kind(p.bearing_end, a.bearing_start)
                turn_delay += turn_cost(kind)
    uturn_s = uturns * C.UTURN_ALLOWANCE_S
    # coverage per unit (a divided road is covered by either side)
    ul = net.unit_len
    seglen = segs.length_m
    req_m = sum(ul[u] if u in ul else float(seglen[u]) for u in required)
    covered = covered_units(net, passes, required)
    cov_m = sum(ul[u] if u in ul else float(seglen[u]) for u in covered)
    km3 = sum(float(seglen[s]) for s, k in passes.items() if k >= 3)
    est = base_drive + turn_delay + uturn_s
    return {
        "n_arcs": len(walk_arcs),
        "required_km": req_m / 1000,
        "covered_km": cov_m / 1000,
        "coverage_pct": 100 * cov_m / req_m if req_m else 100.0,
        "n_required": len(required), "n_covered": len(covered),
        "route_km": route_m / 1000, "repeated_km": rep_m / 1000,
        "km_driven_3plus_times": km3 / 1000,
        "repeated_time_min": rep_s / 60, "outside_km": out_m / 1000,
        "outside_time_min": out_s / 60, "uturns": uturns,
        "base_traversal_min": base_drive / 60, "turn_delay_min": turn_delay / 60,
        "uturn_allowance_min": uturn_s / 60,
        "base_driving_time_min": (base_drive + turn_delay) / 60,
        "estimated_driving_time_min": est / 60,
        "repeat_surcharge_min": surcharge / 60,
        "score_min": (est + surcharge) / 60,
        "passes": passes,
    }


def validate_walk(net: Network, walk_arcs: list[int], start_node: int, end_node: int) -> list[str]:
    """Independent legality check from the raw restriction list (not the state graph)."""
    errs = []
    arcs = net.arcs
    if not walk_arcs:
        return ["empty walk"]
    if arcs[walk_arcs[0]].u != start_node:
        errs.append("walk does not start at the staging node")
    if end_node is not None and arcs[walk_arcs[-1]].v != end_node:
        errs.append("walk does not end at the finish node")
    way = net.segments["osm_way_id"].to_dict()
    for i in range(1, len(walk_arcs)):
        p, a = arcs[walk_arcs[i - 1]], arcs[walk_arcs[i]]
        if p.v != a.u:
            errs.append(f"step {i}: arcs not connected ({p.id}->{a.id})")
            continue
        if p.seg == a.seg and p.u == a.v and not uturn_allowed(net, p.v, p.seg):
            errs.append(f"step {i}: U-turn not permitted at node {p.v}")
    # restrictions
    for r in net.restrictions:
        if not r.get("applied"):
            continue
        frm, to = r["from"][0], r["to"][0]
        if r["type"] == "via_node":
            via = r["via_node"][0]
            for i in range(1, len(walk_arcs)):
                p, a = arcs[walk_arcs[i - 1]], arcs[walk_arcs[i]]
                if p.v != via or way[p.seg] != frm:
                    continue
                to_hit = way[a.seg] == to and a.u == via
                if r["kind"].startswith("no_") and to_hit:
                    errs.append(f"step {i}: violates {r['kind']} rel {r['rel_id']}")
                if r["kind"].startswith("only_") and not to_hit:
                    errs.append(f"step {i}: violates {r['kind']} rel {r['rel_id']}")
        else:
            chain = r["chain_arcs"]
            F, T = set(r["from_arcs"]), set(r["to_arcs"])
            L = len(chain)
            for i in range(len(walk_arcs) - L - 1):
                if walk_arcs[i] in F and walk_arcs[i + 1:i + 1 + L] == chain:
                    nxt = walk_arcs[i + 1 + L]
                    if r["kind"].startswith("no_") and nxt in T:
                        errs.append(f"step {i+1+L}: violates via-way {r['kind']} rel {r['rel_id']}")
                    if r["kind"].startswith("only_") and nxt not in T:
                        errs.append(f"step {i+1+L}: violates via-way {r['kind']} rel {r['rel_id']}")
    return errs


# --------------------------------------------------------------------------
# Instance and distance matrix
# --------------------------------------------------------------------------
@dataclass
class Instance:
    net: Network
    required: list[int]
    start_node: int
    end_node: int | None   # None: finish anywhere (open route)
    surcharge: float = C.REPEAT_SURCHARGE
    w_rep: float | None = None                   # connector proxy weight (default 1+surcharge)
    optional: set = field(default_factory=set)   # tasks whose coverage is relaxed

    def __post_init__(self):
        if self.w_rep is None:
            self.w_rep = 1.0 + self.surcharge
        net = self.net
        n = net.n_states
        self.S, self.E = n, n + 1
        arc_time = np.array([a.time_s for a in net.arcs])
        st_time = arc_time[net.state_arc]
        rows, cols, w = [], [], []
        for s, tl in enumerate(net.trans):
            for t, c, k in tl:
                rows.append(s); cols.append(t)
                w.append(c + self.w_rep * st_time[t] + 1e-6)
        for s in range(net.n_states):
            a = net.arcs[net.state_arc[s]]
            if s < len(net.arcs) and a.u == self.start_node:
                rows.append(self.S); cols.append(s); w.append(self.w_rep * st_time[s] + 1e-6)
            if self.end_node is None or a.v == self.end_node:   # None = open route
                rows.append(s); cols.append(self.E); w.append(1e-6)
        self.G = csr_matrix((w, (rows, cols)), shape=(n + 2, n + 2))
        self.st_time = st_time
        aos = arcs_of_seg(net)
        # every state of a required arc is a task option: base states and the
        # clones that via-way restrictions create (so a legal approach through
        # a restricted chain can still complete the task)
        states_of_arc = {}
        for st in range(net.n_states):
            states_of_arc.setdefault(int(net.state_arc[st]), []).append(st)
        self.opt_state, self.opt_task = [], []
        self.task_opts = {}
        # a task is a coverage unit: a segment, or both sides of a divided road
        self.unit_of = net.unit_of if net.unit_of else {}
        for t in self.required:
            ids = []
            members = net.unit_segs.get(t, [t])
            for ai in [a for s in members for a in aos[s]]:
                for st in states_of_arc.get(ai, []):
                    ids.append(len(self.opt_state))
                    self.opt_state.append(st)
                    self.opt_task.append(t)
            self.task_opts[t] = ids
        self.opt_state = np.array(self.opt_state)
        self.opt_task = np.array(self.opt_task)
        self._pred_cache = {}
        self._build_matrix()

    def _build_matrix(self):
        m = len(self.opt_state)
        srcs = np.concatenate([self.opt_state, [self.S]])
        tgts = np.concatenate([self.opt_state, [self.E]])
        D = np.empty((m + 1, m + 1), dtype=np.float64)
        # predecessor rows for every source, so walk expansion needs no search
        self.pred = np.empty((len(srcs), self.G.shape[0]), dtype=np.int32)
        for i0 in range(0, len(srcs), 400):
            blk, pr = dijkstra(self.G, directed=True, indices=srcs[i0:i0 + 400], return_predecessors=True)
            D[i0:i0 + 400] = blk[:, tgts]
            self.pred[i0:i0 + 400] = pr
        self.src_row = {int(st): i for i, st in enumerate(srcs)}
        self._leg_cache = {}
        adj = np.concatenate([(self.w_rep - 1.0) * self.st_time[self.opt_state], [0.0]])
        D -= adj[None, :]
        self.m = m
        # reachability
        self.reach_ok = np.isfinite(D[m, :m]) & np.isfinite(D[:m, m])
        D[~np.isfinite(D)] = BIG    # finite penalty keeps local-search deltas valid
        self.D = D

    def reachable_arcs(self):
        """Arcs reachable from the start that can still legally lead to the finish."""
        from scipy.sparse.csgraph import breadth_first_order
        fwd = breadth_first_order(self.G, self.S, directed=True, return_predecessors=False)
        bwd = breadth_first_order(self.G.T.tocsr(), self.E, directed=True, return_predecessors=False)
        both = set(fwd.tolist()) & set(bwd.tolist())
        return {int(self.net.state_arc[s]) for s in both if s < self.net.n_states}

    def path_states(self, src_state: int, tgt_state: int) -> list[int]:
        """States strictly after src up to and including tgt."""
        key = (int(src_state), int(tgt_state))
        hit = self._leg_cache.get(key)
        if hit is not None:
            return hit
        row = self.src_row.get(int(src_state))
        if row is not None:
            pred = self.pred[row]
        elif src_state in self._pred_cache:
            pred = self._pred_cache[src_state]
        else:
            if len(self._pred_cache) > 1500:
                self._pred_cache.clear()
            _, pred = dijkstra(self.G, directed=True, indices=[src_state], return_predecessors=True)
            self._pred_cache[src_state] = pred[0]
            pred = pred[0]
        out = []
        c = tgt_state
        while c != src_state:
            if c < 0:
                raise RuntimeError("no path")
            out.append(int(c))
            c = pred[c]
        out = out[::-1]
        if len(self._leg_cache) > 500_000:
            self._leg_cache.clear()
        self._leg_cache[key] = out
        return out

    # ---- tour helpers -------------------------------------------------
    def opt_src(self, o):
        return self.S if o == self.m else self.opt_state[o]

    def opt_tgt(self, o):
        return self.E if o == self.m else self.opt_state[o]

    def expand(self, tour: list[int]) -> list[int]:
        """Tour of option ids -> list of states (virtual nodes removed)."""
        seq = [self.m] + list(tour) + [self.m]
        states = []
        for a, b in zip(seq[:-1], seq[1:]):
            states += self.path_states(self.opt_src(a), self.opt_tgt(b))
        return [s for s in states if s < self.net.n_states]

    def walk_arcs(self, tour):
        return [int(self.net.state_arc[s]) for s in self.expand(tour)]

    def task_of_seg(self, s):
        return self.unit_of.get(s, s)

    def driven_tasks(self, walk):
        arcs = self.net.arcs
        return {self.unit_of.get(arcs[a].seg, arcs[a].seg) for a in walk}

    def tour_cost(self, tour):
        seq = [self.m] + list(tour) + [self.m]
        D = self.D
        return float(sum(D[a, b] for a, b in zip(seq[:-1], seq[1:])))


# --------------------------------------------------------------------------
# Search
# --------------------------------------------------------------------------
def construct(inst: Instance, rng: random.Random, credit=True, noise=0.0) -> list[int]:
    """Nearest-neighbour walk; tasks driven on connectors are credited."""
    D = inst.D
    m = inst.m
    todo = {t for t in inst.required if t not in inst.optional
            and any(inst.reach_ok[o] for o in inst.task_opts[t])}
    usable = np.array([inst.reach_ok[o] for o in range(m)])
    opt_task = inst.opt_task
    alive = np.array([opt_task[o] in todo for o in range(m)]) & usable
    cur = m
    tour = []
    while alive.any():
        row = D[cur, :m].copy()
        row[~alive] = INF
        if noise > 0:
            row = row * (1 + noise * np.array([rng.random() for _ in range(m)]))
        o = int(np.argmin(row))
        if not row[o] < BIG:
            break
        tour.append(o)
        newly = {opt_task[o]}
        if credit:
            for s in inst.path_states(inst.opt_src(cur), inst.opt_tgt(o)):
                if s < inst.net.n_states:
                    newly.add(inst.task_of_seg(int(inst.net.arcs[inst.net.state_arc[s]].seg)))
        for t in newly:
            if t in todo:
                todo.discard(t)
                for oo in inst.task_opts[t]:
                    alive[oo] = False
        cur = o
    return tour


def optimize_directions(inst: Instance, tour: list[int]) -> list[int]:
    """Layered DP: best option (direction) per task for a fixed task order."""
    if not tour:
        return tour
    D, m = inst.D, inst.m
    layers = [inst.task_opts[int(inst.opt_task[o])] for o in tour]
    layers = [[o for o in L if inst.reach_ok[o]] or L for L in layers]
    cost = {o: D[m, o] for o in layers[0]}
    back = [dict()]
    for L in layers[1:]:
        nc, bk = {}, {}
        for o in L:
            best, arg = INF, None
            for p, cp in cost.items():
                v = cp + D[p, o]
                if v < best:
                    best, arg = v, p
            nc[o], bk[o] = best, arg
        cost = nc
        back.append(bk)
    last = min(cost, key=lambda o: cost[o] + D[o, m])
    out = [last]
    for bk in reversed(back[1:]):
        out.append(bk[out[-1]])
    return out[::-1]


def or_opt(inst: Instance, tour: list[int], K=12, max_len=3, deadline=None) -> list[int]:
    """Relocate chains of 1..max_len tasks (orientation re-chosen for singletons)."""
    D, m = inst.D, inst.m
    n = len(tour)
    if n < 3:
        return tour
    # neighbour lists on options
    Dm = D[:m, :m].copy()
    np.fill_diagonal(Dm, INF)
    Kk = min(K, m - 1)
    near_pred = np.argpartition(Dm, Kk, axis=0)[:Kk, :].T   # near_pred[o] = opts with small D[x,o]
    near_succ = np.argpartition(Dm, Kk, axis=1)[:, :Kk]
    improved = True
    seq = [m] + list(tour) + [m]
    while improved:
        improved = False
        if deadline and time.time() > deadline:
            break
        pos_task = {int(inst.opt_task[o]): i for i, o in enumerate(seq) if o != m}
        i = 1
        while i < len(seq) - 1:
            moved = False
            for L in range(1, max_len + 1):
                if i + L > len(seq) - 1:
                    break
                f, l = seq[i], seq[i + L - 1]
                p, nx = seq[i - 1], seq[i + L]
                rem_gain = D[p, f] + D[l, nx] - D[p, nx]
                if rem_gain <= 1e-9:
                    continue
                cand_first = inst.task_opts[int(inst.opt_task[f])] if L == 1 else [f]
                best = (1e-6, None)
                for ff in cand_first:
                    ll = ff if L == 1 else l
                    targets = set()
                    for x in near_pred[ff]:
                        j = pos_task.get(int(inst.opt_task[x]))
                        if j is not None:
                            targets.add(j)       # insert after j
                    for y in near_succ[ll]:
                        j = pos_task.get(int(inst.opt_task[y]))
                        if j is not None:
                            targets.add(j - 1)   # insert before j
                    targets.add(0)
                    for j in targets:
                        if i - 1 <= j <= i + L - 1:
                            continue
                        a, b = seq[j], seq[j + 1]
                        add = D[a, ff] + D[ll, b] - D[a, b]
                        gain = rem_gain - add
                        if gain > best[0]:
                            best = (gain, (j, ff, ll))
                if best[1] is not None:
                    j, ff, ll = best[1]
                    chunk = [ff] if L == 1 else seq[i:i + L]
                    del seq[i:i + L]
                    jj = j if j < i else j - L
                    seq[jj + 1:jj + 1] = chunk
                    pos_task = {int(inst.opt_task[o]): k for k, o in enumerate(seq) if o != m}
                    improved = moved = True
                    break
            if not moved:
                i += 1
    return seq[1:-1]


def two_opt_flip(inst: Instance, tour: list[int], max_seg=60, deadline=None) -> list[int]:
    """Reverse a sub-sequence and flip each task's direction (needs both options)."""
    D, m = inst.D, inst.m
    seq = [m] + list(tour) + [m]
    other = {}
    for t, opts in inst.task_opts.items():
        if len(opts) == 2 and all(inst.opt_state[o] < len(inst.net.arcs) for o in opts):
            other[opts[0]], other[opts[1]] = opts[1], opts[0]
    improved = True
    while improved:
        improved = False
        if deadline and time.time() > deadline:
            break
        for i in range(1, len(seq) - 2):
            inner = 0.0
            rev_inner = 0.0
            for j in range(i, min(len(seq) - 1, i + max_seg)):
                if seq[j] not in other:
                    break
                if j > i:
                    inner += D[seq[j - 1], seq[j]]
                    rev_inner += D[other[seq[j]], other[seq[j - 1]]]
                old = D[seq[i - 1], seq[i]] + inner + D[seq[j], seq[j + 1]]
                new = D[seq[i - 1], other[seq[j]]] + rev_inner + D[other[seq[i]], seq[j + 1]]
                if new < old - 1e-6:
                    seq[i:j + 1] = [other[o] for o in reversed(seq[i:j + 1])]
                    improved = True
                    break
            if improved:
                break
    return seq[1:-1]


def drop_redundant(inst: Instance, tour: list[int], required_cover: set[int]) -> list[int]:
    """Remove tasks that the walk already drives on connectors; repair if lost."""
    D, m = inst.D, inst.m
    for _ in range(6):
        if not feasible(inst, tour):
            return tour
        walk = inst.walk_arcs(tour)
        passes = {}   # per task (unit)
        for ai in walk:
            s = inst.task_of_seg(inst.net.arcs[ai].seg)
            passes[s] = passes.get(s, 0) + 1
        seq = [m] + tour + [m]
        cands = []
        for k in range(1, len(seq) - 1):
            t = int(inst.opt_task[seq[k]])
            if passes.get(t, 0) >= 2 or t in inst.optional:
                g = D[seq[k - 1], seq[k]] + D[seq[k], seq[k + 1]] - D[seq[k - 1], seq[k + 1]]
                if g > 1e-6:
                    cands.append((g, k))
        if not cands:
            break
        cands.sort(reverse=True)
        drop, blocked = set(), set()
        for g, k in cands:
            if k in blocked:
                continue
            drop.add(k)
            blocked |= {k - 1, k + 1}
        new = [o for k, o in enumerate(seq[1:-1], start=1) if k not in drop]
        new = repair(inst, new, required_cover)
        if missing_tasks(inst, new, required_cover):
            break
        if inst.tour_cost(new) < inst.tour_cost(tour) - 1e-6:
            tour = new
        else:
            break
    return tour


def feasible(inst: Instance, tour: list[int]) -> bool:
    return inst.tour_cost(tour) < BIG


def missing_tasks(inst: Instance, tour: list[int], required_cover: set[int]) -> list[int]:
    if not feasible(inst, tour):
        return list(required_cover)
    driven = inst.driven_tasks(inst.walk_arcs(tour))
    return [t for t in required_cover if t not in driven
            and any(inst.reach_ok[o] for o in inst.task_opts[t])]


def repair(inst: Instance, tour: list[int], required_cover: set[int]) -> list[int]:
    """Insert any required task the walk no longer drives at its cheapest spot."""
    D, m = inst.D, inst.m
    for _ in range(50):
        if not feasible(inst, tour):
            return tour
        walk = inst.walk_arcs(tour)
        driven = inst.driven_tasks(walk)
        missing = [t for t in required_cover if t not in driven
                   and any(inst.reach_ok[o] for o in inst.task_opts[t])]
        if not missing:
            return tour
        progressed = False
        for t in missing:
            seq = [m] + tour + [m]
            best = (INF, None, None)
            for o in inst.task_opts[t]:
                if not inst.reach_ok[o]:
                    continue
                add = D[np.array(seq[:-1]), o] + D[o, np.array(seq[1:])] - D[np.array(seq[:-1]), np.array(seq[1:])]
                j = int(np.argmin(add))
                if add[j] < best[0]:
                    best = (add[j], j, o)
            if best[1] is not None and best[0] < BIG / 2:
                tour = tour[:best[1]] + [best[2]] + tour[best[1]:]
                progressed = True
        if not progressed:
            return tour
    return tour


def ruin(inst: Instance, tour: list[int], rng: random.Random, frac=(0.05, 0.25)) -> list[int]:
    """Remove a spatial cluster of tasks around a random seed task."""
    if len(tour) < 4:
        return list(tour)
    k = max(2, int(len(tour) * rng.uniform(*frac)))
    seed = rng.choice(tour)
    d = inst.D[seed, tour] + inst.D[tour, seed]
    order = np.argsort(d)[:k]
    drop = {tour[i] for i in order}
    return [o for o in tour if o not in drop]


def local_search(inst: Instance, tour, must, deadline):
    tour = optimize_directions(inst, tour)
    prev = INF
    for _ in range(30):
        tour = or_opt(inst, tour, deadline=deadline)
        tour = two_opt_flip(inst, tour, deadline=deadline)
        tour = optimize_directions(inst, tour)
        tour = drop_redundant(inst, tour, must)
        c = inst.tour_cost(tour)
        if c > prev - 1e-3 or time.time() > deadline:
            break
        prev = c
    return repair(inst, tour, must)


@dataclass
class Result:
    tour: list
    walk: list
    metrics: dict
    runtime_s: float
    log: list


def solve(inst: Instance, time_limit=C.TIME_LIMIT_S, restarts=None, seed=0,
          cover_set: set | None = None, init_tour=None, verbose=True,
          floor_km: float | None = None) -> Result:
    """Best route found within the time limit.

    Lexicographic acceptance: (more covered required km, lower actual score).
    """
    t0 = time.time()
    deadline = t0 + time_limit
    rng = random.Random(seed)
    req = set(inst.required)
    must = cover_set if cover_set is not None else {t for t in req if t not in inst.optional}
    best = None
    log = []
    it = 0
    while True:
        it += 1
        if init_tour is not None and it == 1:
            tour = list(init_tour)
        elif best is None or it <= 2 or rng.random() < 0.25:
            tour = construct(inst, rng, credit=True, noise=0.0 if it == 1 else 0.15)
        else:
            # iterated local search: ruin a cluster of the best tour, recreate
            tour = repair(inst, ruin(inst, best[1], rng), must)
        tour = local_search(inst, tour, must, deadline)
        if not feasible(inst, tour):
            log.append({"iter": it, "infeasible": True})
            if time.time() > deadline or (restarts is not None and it >= restarts):
                break
            continue
        walk = inst.walk_arcs(tour)
        met = evaluate(inst.net, walk, req, repeat_surcharge=inst.surcharge)
        if floor_km is None:
            key = (-round(met["covered_km"], 4), met["score_min"])
        else:
            key = (0 if met["covered_km"] >= floor_km - 1e-9 else 1, met["score_min"])
        log.append({"iter": it, "proxy_cost_min": inst.tour_cost(tour) / 60,
                    "covered_km": met["covered_km"], "score_min": met["score_min"],
                    "elapsed_s": time.time() - t0})
        if best is None or key < best[0]:
            best = (key, tour, walk, met)
            if verbose:
                print(f"  iter {it}: covered {met['covered_km']:.3f} km, score {met['score_min']:.1f} min, "
                      f"est {met['estimated_driving_time_min']:.1f} min ({time.time()-t0:.0f}s)")
        if time.time() > deadline or (restarts is not None and it >= restarts):
            break
    if best is None:
        raise RuntimeError("no feasible walk found (check depot connectivity)")
    _, tour, walk, met = best
    return Result(tour=tour, walk=walk, metrics=met, runtime_s=time.time() - t0, log=log)


# --------------------------------------------------------------------------
# Exact solver for tiny instances (validation)
# --------------------------------------------------------------------------
def exact_tiny(net: Network, start_node: int, end_node: int, max_states=2_000_000):
    """Exact minimum score, all units required, via Dijkstra on (state, mask).

    The mask is per segment (repeats are per segment); the walk is complete
    when every coverage unit has at least one driven segment.
    """
    import heapq
    segs = list(net.segments.index)
    idx = {s: i for i, s in enumerate(segs)}
    units = net.unit_segs or {s: [s] for s in segs}
    ubits = [sum(1 << idx[s] for s in ss) for ss in units.values()]

    def complete(mask):
        return all(mask & b for b in ubits)
    st_time = [net.arcs[net.state_arc[s]].time_s for s in range(net.n_states)]
    st_seg = [idx[net.arcs[net.state_arc[s]].seg] for s in range(net.n_states)]
    pq = []
    dist = {}
    for s in range(len(net.arcs)):
        if net.arcs[s].u == start_node:
            k = (s, 1 << st_seg[s])
            dist[k] = st_time[s]
            heapq.heappush(pq, (st_time[s], s, 1 << st_seg[s]))
    while pq:
        d, s, mask = heapq.heappop(pq)
        if dist.get((s, mask), INF) < d:
            continue
        if complete(mask) and net.arcs[net.state_arc[s]].v == end_node:
            return d
        for t, c, k in net.trans[s]:
            bit = 1 << st_seg[t]
            mult = 1.0 if not (mask & bit) else 1.0 + C.REPEAT_SURCHARGE
            nd = d + c + mult * st_time[t]
            key = (t, mask | bit)
            if nd < dist.get(key, INF):
                dist[key] = nd
                heapq.heappush(pq, (nd, t, mask | bit))
        if len(dist) > max_states:
            raise RuntimeError("tiny instance too large")
    return INF
