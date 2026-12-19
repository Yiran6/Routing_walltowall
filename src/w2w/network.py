"""Road inventory, physical segments, directed arcs and the turn-aware state graph.

Terminology
-----------
segment : a physical piece of road between two graph nodes (an intersection,
          a dead end, or a boundary crossing). A two-way segment is covered by
          one pass in either legal direction.
arc     : a permitted travel direction on a segment.
state   : a node of the turn-aware graph. Each arc has a base state; via-way
          (multi-arc) restrictions add cloned states that remember the
          incoming path so the forbidden exit can be removed.
"""
from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from dataclasses import dataclass, field

import geopandas as gpd
import numpy as np
from shapely.geometry import LineString, Point
from shapely.ops import substring

from . import config as C
from .geo import study_polygon_m, to_m

# --------------------------------------------------------------------------
# Tag interpretation
# --------------------------------------------------------------------------
NON_ROAD = {
    "footway", "cycleway", "path", "steps", "pedestrian", "bridleway",
    "corridor", "elevator", "platform", "bus_stop", "crossing", "proposed",
    "street_lamp", "traffic_signals", "emergency_bay", "services", "rest_area",
    "via_ferrata", "escape", "turning_circle", "milestone", "give_way", "stop",
}


def _access_value(tags: dict) -> str | None:
    """Most specific access tag relevant to a passenger car wins."""
    val = None
    for k in ("access", "vehicle", "motor_vehicle", "motorcar"):
        if k in tags:
            val = tags[k].split(";")[0].strip()
    return val


def classify_way(tags: dict) -> tuple[str, str]:
    """Return (status, reason). status in eligible/review/excluded/non_road."""
    hw = tags.get("highway")
    if hw is None:
        return "non_road", "no highway tag"
    if hw in C.EXCLUDED_STATUS_HIGHWAY:
        return "excluded", f"highway={hw} (not open)"
    if tags.get("area") == "yes":
        return "excluded", "area=yes (not a road line)"
    if hw == "busway" or (tags.get("access") == "no" and tags.get("psv") in ("yes", "designated", "bus")
                          and _access_value(tags) in ("no", None)):
        return "excluded", "bus / transit only"
    if hw in ("track",):
        return "review", "track (unpaved / unclear access)"
    if hw in C.REVIEW_HIGHWAY:
        svc = tags.get("service", "")
        acc = _access_value(tags)
        if acc in C.RESTRICTED_ACCESS:
            return "excluded", f"service road, access={acc}"
        if svc:
            return "review", f"service={svc}"
        return "review", "service road (unclassified access)"
    if hw not in C.ELIGIBLE_HIGHWAY:
        return "non_road", f"highway={hw}"
    acc = _access_value(tags)
    if acc in C.RESTRICTED_ACCESS:
        return "excluded", f"access={acc}"
    if tags.get("oneway") == "reversible":
        return "excluded", "oneway=reversible (time-dependent direction)"
    if tags.get("conditional") or any(k.endswith(":conditional") and k.startswith(("access", "motor"))
                                      for k in tags):
        # keep but note
        return "eligible", "conditional access tag present (check driving window)"
    return "eligible", ""


def oneway_dir(tags: dict) -> int:
    """1 forward only, -1 reverse only, 0 both."""
    ow = tags.get("oneway", "").lower()
    if ow in ("yes", "true", "1"):
        return 1
    if ow == "-1":
        return -1
    if ow in ("no", "false", "0"):
        return 0
    if tags.get("junction") in ("roundabout", "circular"):
        return 1
    if tags.get("highway") in ("motorway", "motorway_link"):
        return 1
    return 0


_MPH = re.compile(r"(\d+(?:\.\d+)?)\s*(mph)?")


def speed_mph(tags: dict) -> tuple[float, str]:
    ms = tags.get("maxspeed")
    if ms:
        m = _MPH.match(ms.strip())
        if m:
            v = float(m.group(1))
            if not m.group(2):  # km/h when unit missing
                v = v / 1.609344
            return v, "maxspeed tag"
    hw = tags.get("highway", "road")
    return float(C.DEFAULT_SPEED_MPH.get(hw, 20)), f"default for {hw}"


def travel_speed_mps(tags: dict) -> float:
    mph, _ = speed_mph(tags)
    f = C.FREEWAY_SPEED_FACTOR if tags.get("highway") in C.FREEWAY_CLASSES else C.URBAN_SPEED_FACTOR
    return mph * f * 0.44704


# --------------------------------------------------------------------------
# Data classes
# --------------------------------------------------------------------------
@dataclass
class Arc:
    id: int
    seg: int
    u: int
    v: int
    time_s: float
    length_m: float
    bearing_start: float
    bearing_end: float


@dataclass
class Network:
    segments: gpd.GeoDataFrame            # physical segments (drivable graph)
    inventory: gpd.GeoDataFrame           # all road ways, clipped, with status
    arcs: list[Arc]
    node_xy: dict                         # node id -> (x, y) metres
    node_deg: dict                        # undirected degree in drivable graph
    restrictions: list[dict]              # parsed restriction relations
    # state graph
    state_arc: np.ndarray = None          # state -> arc id
    trans: list = None                    # state -> list[(state, cost_s, kind)]
    uturn_nodes: set = field(default_factory=set)
    blocked_nodes: set = field(default_factory=set)
    barrier_tags: dict = field(default_factory=dict)
    meta: dict = field(default_factory=dict)
    # coverage units: a unit is one segment, or the two aligned sides of a
    # divided road (driving either side covers the unit). Repeats stay per segment.
    unit_of: dict = field(default_factory=dict)     # seg -> unit id (min seg id of the unit)
    unit_segs: dict = field(default_factory=dict)   # unit id -> [seg, ...]
    unit_len: dict = field(default_factory=dict)    # unit id -> coverage length (m), mean of sides

    @property
    def n_states(self):
        return len(self.state_arc)


# --------------------------------------------------------------------------
# Building
# --------------------------------------------------------------------------
# Node barriers that stop a passenger car unless access is explicitly granted
BLOCKING_BARRIERS = {"bollard", "gate", "block", "jersey_barrier", "chain", "lift_gate",
                     "swing_gate", "sliding_gate", "barrier_board", "log", "fence", "wall",
                     "kissing_gate", "turnstile", "full-height_turnstile", "planter", "debris"}
OPEN_ACCESS = {"yes", "permissive", "designated", "public"}


def barrier_blocks(tags: dict) -> bool:
    b = tags.get("barrier")
    if b not in BLOCKING_BARRIERS:
        return False
    acc = _access_value(tags)
    return acc not in OPEN_ACCESS


def load_barriers(path=None) -> dict:
    """{node_id: tags} for blocking barrier nodes (cached JSON from an OSM pbf)."""
    import json as _json
    p = path or (C.RAW / "barrier_nodes.json")
    if not p.exists():
        return {}
    d = _json.loads(p.read_text())
    return {int(k): v for k, v in d["nodes"].items() if barrier_blocks(v)}


def load_osm(path):
    d = json.loads(open(path).read())
    nodes, ways, rels = {}, {}, []
    for el in d["elements"]:
        t = el["type"]
        if t == "node":
            nodes[el["id"]] = (el["lon"], el["lat"])
        elif t == "way":
            # 'out skel' re-emits member ways without tags: keep the tagged copy
            if el["id"] in ways and "tags" in ways[el["id"]] and "tags" not in el:
                continue
            ways[el["id"]] = el
        elif t == "relation":
            rels.append(el)
    return nodes, ways, rels


def _bearing(p, q):
    return math.degrees(math.atan2(q[0] - p[0], q[1] - p[1])) % 360.0


def _line_bearings(coords):
    a, b = coords[0], coords[1]
    for c in coords[1:]:
        if c != a:
            b = c
            break
    y = coords[-1]
    z = coords[-2]
    for c in reversed(coords[:-1]):
        if c != y:
            z = c
            break
    return _bearing(a, b), _bearing(z, y)


def _travel_vec(r):
    c = list(r["geometry"].coords)
    dx, dy = c[-1][0] - c[0][0], c[-1][1] - c[0][1]
    return (-dx, -dy) if r["oneway"] == -1 else (dx, dy)


def _opposite(r, q, min_deg=135.0):
    a, b = _travel_vec(r), _travel_vec(q)
    na, nb = math.hypot(*a), math.hypot(*b)
    if na < 1e-6 or nb < 1e-6:
        return False
    cosang = (a[0] * b[0] + a[1] * b[1]) / (na * nb)
    return cosang <= math.cos(math.radians(min_deg))


def _pair_candidate(r):
    return (r["in_area"] and r["oneway"] != 0 and bool(r["name"])
            and not str(r["highway"]).endswith("_link"))


def align_divided_roads(seg_rows, vnode, area_poly_m, max_off=C.DIVIDED_MAX_OFFSET_M,
                        min_piece=C.DIVIDED_MIN_PIECE_M):
    """Split each side of a divided road where the other side has a node.

    Afterwards the pieces of the two sides line up one-to-one, so a piece on
    one side can be paired with the piece opposite it. New split points are
    mid-block virtual nodes (degree 2: no U-turn, straight-through turn).
    """
    from shapely.strtree import STRtree
    cand = [i for i, r in enumerate(seg_rows) if _pair_candidate(r)]
    if not cand:
        return seg_rows
    geoms = [seg_rows[i]["geometry"] for i in cand]
    tree = STRtree(geoms)
    cuts = defaultdict(set)
    for k, i in enumerate(cand):
        r = seg_rows[i]
        g = r["geometry"]
        for kk in tree.query(g.buffer(max_off)):
            j = cand[kk]
            if j == i:
                continue
            q = seg_rows[j]
            if q["name"] != r["name"] or not _opposite(r, q):
                continue
            if g.distance(q["geometry"]) > max_off:
                continue
            qc = list(q["geometry"].coords)
            for p in (Point(qc[0]), Point(qc[-1])):
                d = g.project(p)
                if min_piece < d < g.length - min_piece and g.interpolate(d).distance(p) <= max_off:
                    cuts[i].add(round(d, 1))
    if not cuts:
        return seg_rows
    out = []
    for i, r in enumerate(seg_rows):
        if i not in cuts:
            out.append(r)
            continue
        g = r["geometry"]
        ds = []
        for d in sorted(cuts[i]):
            if not ds or d - ds[-1] >= min_piece:
                ds.append(d)
        bounds = [0.0] + ds + [g.length]
        ends = [r["u"]] + [vnode(g.interpolate(d)) for d in ds] + [r["v"]]
        for k in range(len(bounds) - 1):
            sub = substring(g, bounds[k], bounds[k + 1])
            nr = dict(r)
            nr.update(u=ends[k], v=ends[k + 1], geometry=sub, length_m=sub.length,
                      time_s=sub.length / r["speed_mps"],
                      in_area=bool(area_poly_m.contains(sub.interpolate(0.5, normalized=True))),
                      divided_split=True)
            out.append(nr)
    return out


def pair_divided_roads(segs, max_off=C.DIVIDED_MAX_OFFSET_M):
    """Pairs (seg_a, seg_b) of aligned opposite sides of the same named road."""
    from shapely.strtree import STRtree
    rows = {s: r for s, r in segs.iterrows() if _pair_candidate(r)}
    ids = list(rows)
    if not ids:
        return []
    tree = STRtree([rows[s].geometry for s in ids])
    cands = []
    for k, s in enumerate(ids):
        r = rows[s]
        for kk in tree.query(r.geometry.buffer(max_off)):
            t = ids[kk]
            if t <= s:
                continue
            q = rows[t]
            if q["name"] != r["name"] or not _opposite(r, q):
                continue
            lr = r.length_m / max(q.length_m, 1e-6)
            if not 0.5 <= lr <= 2.0:
                continue
            h = r.geometry.hausdorff_distance(q.geometry)
            if h <= max_off + 15.0:
                cands.append((h, s, t))
    cands.sort()
    used, pairs = set(), []
    for h, s, t in cands:
        if s in used or t in used:
            continue
        used |= {s, t}
        pairs.append((int(s), int(t)))
    return pairs


def set_units(net: Network, pairs=()):
    segs = net.segments
    net.unit_of = {int(s): int(s) for s in segs.index}
    net.unit_segs = {int(s): [int(s)] for s in segs.index}
    net.unit_len = {int(s): float(l) for s, l in segs.length_m.items()}
    for a, b in pairs:
        u = min(a, b)
        o = max(a, b)
        net.unit_of[o] = u
        net.unit_segs[u] = [u, o]
        net.unit_len[u] = 0.5 * (float(segs.at[a, "length_m"]) + float(segs.at[b, "length_m"]))
        net.unit_segs.pop(o, None)
        net.unit_len.pop(o, None)


def build_network(osm_path, area_poly_m, connector_buffer_m=C.CONNECTOR_BUFFER_M,
                  include_review=False, barriers: dict | None = None,
                  pair_divided: bool = False) -> Network:
    """Build the drivable graph around ``area_poly_m``.

    Only eligible roads (or eligible + review if ``include_review``) are part
    of the drivable graph. Segments inside ``area_poly_m`` are required.
    With ``pair_divided`` the two sides of a divided road are aligned and
    paired into one coverage unit (driving either side covers it).
    """
    nodes, ways, rels = load_osm(osm_path)
    from pyproj import Transformer
    tf = Transformer.from_crs(C.CRS_LL, C.CRS_M, always_xy=True)
    lon = np.array([v[0] for v in nodes.values()])
    lat = np.array([v[1] for v in nodes.values()])
    xs, ys = tf.transform(lon, lat)
    node_xy = {nid: (x, y) for nid, x, y in zip(nodes.keys(), xs, ys)}

    load_zone = area_poly_m.buffer(connector_buffer_m)
    inv_zone = area_poly_m.buffer(1.0)
    boundary = area_poly_m.exterior

    # ---- classify ways, build inventory --------------------------------
    inv_rows = []
    drive_ways = {}
    for wid, w in ways.items():
        tags = w.get("tags", {})
        status, reason = classify_way(tags)
        if status == "non_road":
            continue
        nds = [n for n in w["nodes"] if n in node_xy]
        if len(nds) < 2:
            continue
        geom = LineString([node_xy[n] for n in nds])
        if not geom.intersects(load_zone):
            continue
        in_len = geom.intersection(area_poly_m).length if geom.intersects(inv_zone) else 0.0
        mph, src = speed_mph(tags)
        inv_rows.append({
            "osm_way_id": wid, "name": tags.get("name", ""), "ref": tags.get("ref", ""),
            "highway": tags.get("highway"), "service": tags.get("service", ""),
            "access": _access_value(tags) or "", "oneway": oneway_dir(tags),
            "status": status, "reason": reason, "in_area_m": in_len,
            "speed_mph": mph, "speed_src": src,
            "bridge": tags.get("bridge", ""), "tunnel": tags.get("tunnel", ""),
            "layer": tags.get("layer", ""), "geometry": geom,
        })
        if status == "eligible" or (include_review and status == "review"):
            drive_ways[wid] = (nds, tags)
    inventory = gpd.GeoDataFrame(inv_rows, geometry="geometry", crs=C.CRS_M)

    # ---- intersection nodes ---------------------------------------------
    count = defaultdict(int)
    for wid, (nds, _) in drive_ways.items():
        for n in nds:
            count[n] += 1
        count[nds[0]] += 1
        count[nds[-1]] += 1
    is_x = {n for n, c in count.items() if c >= 2}
    if barriers is None:
        barriers = load_barriers()
    # On freeways/arterials, a barrier node is usually a movable-bridge or
    # toll gate that is normally open (e.g. 1st Ave S Bridge lift gates), so it
    # blocks only when access is explicitly restricted. On local streets the
    # usual reading (gates, bollards, blocks close the road) applies.
    node_hw = defaultdict(set)
    for wid, (nds, tags) in drive_ways.items():
        for n in nds:
            node_hw[n].add(tags.get("highway"))
    major = {"motorway", "motorway_link", "trunk", "trunk_link", "primary", "primary_link",
             "secondary", "secondary_link", "tertiary", "tertiary_link"}
    blocked = set()
    for n, tags in barriers.items():
        if n not in count:
            continue
        if node_hw[n] and node_hw[n] <= major and _access_value(tags) not in C.RESTRICTED_ACCESS:
            continue
        blocked.add(n)
    is_x |= blocked   # split ways at barriers; the barrier node becomes a turnaround point

    # ---- segments ---------------------------------------------------------
    seg_rows = []
    vnode_id = [-1]
    vnode_lookup = {}

    def vnode(pt):
        key = (round(pt.x, 2), round(pt.y, 2))
        if key not in vnode_lookup:
            vnode_lookup[key] = vnode_id[0]
            node_xy[vnode_id[0]] = (pt.x, pt.y)
            vnode_id[0] -= 1
        return vnode_lookup[key]

    for wid, (nds, tags) in drive_ways.items():
        cuts = [0] + [i for i in range(1, len(nds) - 1) if nds[i] in is_x] + [len(nds) - 1]
        ow = oneway_dir(tags)
        spd = travel_speed_mps(tags)
        for a, b in zip(cuts[:-1], cuts[1:]):
            piece = nds[a:b + 1]
            line = LineString([node_xy[n] for n in piece])
            if line.length <= 0.01:
                continue
            if not line.intersects(load_zone):
                continue
            # split at study boundary
            parts = [(piece[0], piece[-1], line)]
            if line.crosses(boundary) or (line.intersects(boundary) and not line.touches(boundary)):
                inter = line.intersection(boundary)
                pts = [g for g in getattr(inter, "geoms", [inter]) if g.geom_type == "Point"]
                ds = sorted({round(line.project(p), 3) for p in pts if 0.5 < line.project(p) < line.length - 0.5})
                if ds:
                    parts = []
                    bounds = [0.0] + ds + [line.length]
                    ends = [piece[0]] + [vnode(line.interpolate(d)) for d in ds] + [piece[-1]]
                    for k in range(len(bounds) - 1):
                        sub = substring(line, bounds[k], bounds[k + 1])
                        parts.append((ends[k], ends[k + 1], sub))
            for u, v, g in parts:
                mid = g.interpolate(0.5, normalized=True)
                inside = area_poly_m.contains(mid)
                seg_rows.append({
                    "u": u, "v": v, "osm_way_id": wid, "name": tags.get("name", "") or tags.get("ref", ""),
                    "highway": tags.get("highway"), "oneway": ow, "length_m": g.length,
                    "speed_mps": spd, "time_s": g.length / spd, "in_area": bool(inside),
                    "bridge": tags.get("bridge", ""), "tunnel": tags.get("tunnel", ""),
                    "layer": tags.get("layer", ""), "divided_split": False, "geometry": g,
                })
    if pair_divided:
        seg_rows = align_divided_roads(seg_rows, vnode, area_poly_m)
    segs = gpd.GeoDataFrame(seg_rows, geometry="geometry", crs=C.CRS_M)
    segs["seg_id"] = np.arange(len(segs))
    segs = segs.set_index("seg_id", drop=False)
    pairs = pair_divided_roads(segs) if pair_divided else []

    # ---- arcs ---------------------------------------------------------------
    arcs = []
    deg = defaultdict(int)
    for r in segs.itertuples():
        coords = list(r.geometry.coords)
        deg[r.u] += 1
        deg[r.v] += 1
        if r.oneway in (0, 1):
            b0, b1 = _line_bearings(coords)
            arcs.append(Arc(len(arcs), r.seg_id, r.u, r.v, r.time_s, r.length_m, b0, b1))
        if r.oneway in (0, -1):
            rc = coords[::-1]
            b0, b1 = _line_bearings(rc)
            arcs.append(Arc(len(arcs), r.seg_id, r.v, r.u, r.time_s, r.length_m, b0, b1))

    net = Network(segments=segs, inventory=inventory, arcs=arcs, node_xy=node_xy,
                  node_deg=dict(deg), restrictions=[])
    net.blocked_nodes = blocked
    net.barrier_tags = {n: barriers[n] for n in blocked}
    net.restrictions = parse_restrictions(rels, ways, net)
    build_state_graph(net)
    set_units(net, pairs)
    net.meta = {
        "connector_buffer_m": connector_buffer_m, "include_review": include_review,
        "n_segments": len(segs), "n_required": int(segs.in_area.sum()),
        "n_arcs": len(arcs), "n_states": net.n_states,
        "n_restrictions": len(net.restrictions),
        "n_restrictions_applied": sum(1 for r in net.restrictions if r.get("applied")),
        "n_blocking_barriers_on_network": len(blocked),
        "barrier_source": "barrier_nodes.json" if barriers else "none (node tags unavailable)",
        "pair_divided": pair_divided, "n_divided_pairs": len(pairs),
        "divided_pair_km_both_sides": float(sum(segs.at[a, "length_m"] + segs.at[b, "length_m"]
                                               for a, b in pairs) / 1000),
        "n_required_units": len({net.unit_of[int(s)] for s in segs.index[segs.in_area]}),
    }
    return net


# --------------------------------------------------------------------------
# Restrictions
# --------------------------------------------------------------------------
def parse_restrictions(rels, ways, net: Network) -> list[dict]:
    seg_by_way = defaultdict(list)
    for r in net.segments.itertuples():
        seg_by_way[r.osm_way_id].append(r.seg_id)
    out = []
    for rel in rels:
        tags = rel.get("tags", {})
        kind = tags.get("restriction:motorcar") or tags.get("restriction")
        if not kind:
            continue
        exc = tags.get("except", "")
        if "motorcar" in exc or "motor_vehicle" in exc:
            continue
        if any(k.startswith("restriction:") and k not in ("restriction:motorcar",) for k in tags) \
                and "restriction" not in tags and "restriction:motorcar" not in tags:
            continue
        frm = [m["ref"] for m in rel["members"] if m["role"] == "from" and m["type"] == "way"]
        to = [m["ref"] for m in rel["members"] if m["role"] == "to" and m["type"] == "way"]
        via_n = [m["ref"] for m in rel["members"] if m["role"] == "via" and m["type"] == "node"]
        via_w = [m["ref"] for m in rel["members"] if m["role"] == "via" and m["type"] == "way"]
        rec = {"rel_id": rel["id"], "kind": kind, "from": frm, "to": to,
               "via_node": via_n, "via_ways": via_w, "conditional": bool(
                   [k for k in tags if "conditional" in k]), "applied": False, "note": ""}
        if len(frm) != 1 or len(to) != 1 or not (via_n or via_w):
            rec["note"] = "malformed or multi from/to; skipped"
        elif frm[0] not in seg_by_way or to[0] not in seg_by_way:
            rec["note"] = "outside modeled network"
        out.append(rec)
    return out


def _turn_kind(b_in: float, b_out: float) -> tuple[str, float]:
    d = (b_out - b_in + 540) % 360 - 180  # -180..180, + = right turn
    if abs(d) <= 30:
        return "straight", d
    if d > 0:
        return ("right" if d <= 150 else "sharp_right"), d
    return ("left" if d >= -150 else "sharp_left"), d


def turn_cost(kind: str) -> float:
    if kind == "sharp_right":
        return C.TURN_DELAY_S["right"]
    return C.TURN_DELAY_S.get(kind, 0.0)


def hw_ok_for_turnaround(hw: str) -> bool:
    return hw not in ("motorway", "motorway_link", "trunk", "trunk_link")


def uturn_allowed(net: Network, node: int, seg_id: int) -> bool:
    if node < 0:  # boundary virtual node: mid-block
        return False
    if node in net.blocked_nodes:
        # the road is closed by a barrier: turning around is the only option
        return hw_ok_for_turnaround(net.segments.at[seg_id, "highway"])
    hw = net.segments.at[seg_id, "highway"]
    deg = net.node_deg.get(node, 0)
    if deg == 1:
        # dead end: turnaround is the only way out; allowed on non-freeway roads
        return hw not in ("motorway", "motorway_link", "trunk", "trunk_link")
    if deg == 2:
        return False  # mid-block / way joint
    return hw in C.UTURN_OK_HIGHWAY


def build_state_graph(net: Network):
    arcs = net.arcs
    out_by_node = defaultdict(list)
    in_by_node = defaultdict(list)
    for a in arcs:
        out_by_node[a.u].append(a.id)
        in_by_node[a.v].append(a.id)
    segs = net.segments
    # base transitions
    trans = [dict() for _ in arcs]  # state -> {next_state: (cost, kind)}
    for v, ins in in_by_node.items():
        outs = out_by_node.get(v, [])
        for ai in ins:
            a = arcs[ai]
            for bi in outs:
                b = arcs[bi]
                if b.seg == a.seg:
                    if b.u == a.v and b.v == a.u:
                        if uturn_allowed(net, v, a.seg):
                            trans[ai][bi] = (C.UTURN_ALLOWANCE_S, "uturn")
                            net.uturn_nodes.add(v)
                    continue
                if v in net.blocked_nodes:
                    continue   # cannot pass through a barrier
                kind, _ = _turn_kind(a.bearing_end, b.bearing_start)
                # a sharp reversal onto a different segment at the same node is
                # treated as a left/right turn (e.g. hairpin ramps)
                trans[ai][bi] = (turn_cost(kind), kind)

    # map ways to arcs touching nodes
    seg_by_way = defaultdict(list)
    for r in segs.itertuples():
        seg_by_way[r.osm_way_id].append(r.seg_id)
    arcs_by_seg = defaultdict(list)
    for a in arcs:
        arcs_by_seg[a.seg].append(a.id)

    def way_arcs_into(way, node):
        return [ai for s in seg_by_way.get(way, []) for ai in arcs_by_seg[s] if arcs[ai].v == node]

    def way_arcs_out(way, node):
        return [ai for s in seg_by_way.get(way, []) for ai in arcs_by_seg[s] if arcs[ai].u == node]

    state_arc = list(range(len(arcs)))

    # via-node restrictions first
    for r in net.restrictions:
        if r["note"] or not r["via_node"]:
            continue
        via = r["via_node"][0]
        F = way_arcs_into(r["from"][0], via)
        T = set(way_arcs_out(r["to"][0], via))
        if not F or not T:
            r["note"] = "from/to arcs not found at via node (direction or clipping)"
            continue
        for f in F:
            if r["kind"].startswith("no_"):
                for t in T:
                    trans[f].pop(t, None)
            elif r["kind"].startswith("only_"):
                for t in list(trans[f]):
                    if t not in T:
                        trans[f].pop(t)
        r["applied"] = True
        r["type"] = "via_node"

    # via-way restrictions: clone the via chain
    def via_chain(r):
        frm, to, vws = r["from"][0], r["to"][0], r["via_ways"]
        via_segs = {s for w in vws for s in seg_by_way.get(w, [])}
        if not via_segs:
            return None, None, None
        f_segs = seg_by_way.get(frm, [])
        t_segs = seg_by_way.get(to, [])
        f_nodes = {segs.at[s, "u"] for s in f_segs} | {segs.at[s, "v"] for s in f_segs}
        t_nodes = {segs.at[s, "u"] for s in t_segs} | {segs.at[s, "v"] for s in t_segs}
        via_arcs = [ai for s in via_segs for ai in arcs_by_seg[s]]
        # BFS from arcs starting at a from-node to arcs ending at a to-node
        starts = [ai for ai in via_arcs if arcs[ai].u in f_nodes]
        best = None
        for s0 in starts:
            prev = {s0: None}
            q = [s0]
            while q:
                cur = q.pop(0)
                if arcs[cur].v in t_nodes:
                    chain = []
                    c = cur
                    while c is not None:
                        chain.append(c)
                        c = prev[c]
                    chain = chain[::-1]
                    if best is None or len(chain) < len(best):
                        best = chain
                    break
                for nx in via_arcs:
                    if nx not in prev and arcs[nx].u == arcs[cur].v and arcs[nx].seg != arcs[cur].seg:
                        prev[nx] = cur
                        q.append(nx)
        if best is None:
            return None, None, None
        F = way_arcs_into(frm, arcs[best[0]].u)
        T = set(way_arcs_out(to, arcs[best[-1]].v))
        return F, best, T

    for r in net.restrictions:
        if r["note"] or not r["via_ways"]:
            continue
        F, chain, T = via_chain(r)
        if not F or not chain or not T:
            r["note"] = "via-way chain not resolved in modeled network"
            continue
        clones = []
        for ai in chain:
            sid = len(state_arc)
            state_arc.append(state_arc[ai] if ai < len(arcs) else ai)
            trans.append(dict(trans[ai]))
            clones.append(sid)
        for f in F:
            if chain[0] in trans[f]:
                trans[f][clones[0]] = trans[f].pop(chain[0])
        for k in range(len(chain) - 1):
            c, nxt = clones[k], chain[k + 1]
            if nxt in trans[c]:
                trans[c][clones[k + 1]] = trans[c].pop(nxt)
        last = clones[-1]
        if r["kind"].startswith("no_"):
            for t in T:
                trans[last].pop(t, None)
        else:
            for t in list(trans[last]):
                if state_arc[t] not in T:
                    trans[last].pop(t)
        r["applied"] = True
        r["type"] = "via_way"
        r["chain_arcs"] = chain
        r["from_arcs"] = F
        r["to_arcs"] = sorted(T)

    net.state_arc = np.array(state_arc, dtype=np.int64)
    net.trans = [[(t, c, k) for t, (c, k) in d.items()] for d in trans]


# --------------------------------------------------------------------------
# Convenience
# --------------------------------------------------------------------------
def required_segments(net: Network) -> list[int]:
    return [int(s) for s in net.segments.index[net.segments.in_area]]


def required_units(net: Network) -> list[int]:
    """Required coverage units (identical to required_segments without pairing)."""
    return sorted({net.unit_of.get(s, s) for s in required_segments(net)})


def unit_geometry(net: Network, u: int):
    from shapely.ops import unary_union
    return unary_union([net.segments.at[s, "geometry"] for s in net.unit_segs.get(u, [u])])


def covered_units(net: Network, passes: dict, units) -> list[int]:
    us = net.unit_segs
    return [u for u in units if any(passes.get(s, 0) > 0 for s in us.get(u, (u,)))]


def display_passes(net: Network, passes: dict) -> dict:
    """Per-segment passes for maps: an undriven side of a covered divided road
    shows its twin's passes (it is covered)."""
    out = dict(passes)
    for u, ss in net.unit_segs.items():
        if len(ss) > 1:
            m = max(passes.get(s, 0) for s in ss)
            for s in ss:
                if out.get(s, 0) == 0:
                    out[s] = m
    return out


def arcs_of_seg(net: Network) -> dict:
    d = defaultdict(list)
    for a in net.arcs:
        d[a.seg].append(a.id)
    return d


def nearest_node(net: Network, x: float, y: float, require_deg3=False) -> int:
    best, bd = None, 1e18
    for n, (nx, ny) in net.node_xy.items():
        if n not in net.node_deg or n < 0:
            continue
        if require_deg3 and net.node_deg[n] < 3:
            continue
        d = (nx - x) ** 2 + (ny - y) ** 2
        if d < bd:
            best, bd = n, d
    return best
