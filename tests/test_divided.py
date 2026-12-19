"""Divided roads: one side covers the road; repeats stay per side."""
from __future__ import annotations

import json
import math

import pytest
from shapely.geometry import box

from w2w import network as N
from w2w import solver as S
from w2w.geo import lonlat_to_m
from toy import LAT0, LON0

NODES = {  # id: (x east m, y north m)
    1: (0, 0), 2: (100, 0), 3: (300, 0),          # south side, eastbound
    4: (300, 25), 5: (200, 25), 6: (0, 25),       # north side, westbound
    7: (100, -100), 8: (200, 125),                # dead-end side streets
}
DIV = {"highway": "secondary", "name": "Divided Ave", "oneway": "yes"}
WAYS = [
    (10, [1, 2, 3], DIV),
    (11, [4, 5, 6], DIV),
    (12, [1, 6], {"highway": "residential", "name": "West St"}),
    (13, [3, 4], {"highway": "residential", "name": "East St"}),
    (14, [2, 7], {"highway": "residential", "name": "South St"}),
    (15, [5, 8], {"highway": "residential", "name": "North St"}),
]


def _ll(x, y):
    return (LON0 + x / (111320.0 * math.cos(math.radians(LAT0))), LAT0 + y / 111320.0)


def build(tmp_path, pair):
    els = []
    for nid, (x, y) in NODES.items():
        lon, lat = _ll(x, y)
        els.append({"type": "node", "id": nid, "lat": lat, "lon": lon})
    for wid, nds, tags in WAYS:
        els.append({"type": "way", "id": wid, "nodes": nds, "tags": tags})
    p = tmp_path / "divided.json"
    p.write_text(json.dumps({"elements": els}))
    x0, y0 = lonlat_to_m(*_ll(-30, -130))
    x1, y1 = lonlat_to_m(*_ll(330, 155))
    area = box(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
    return N.build_network(p, area, connector_buffer_m=300, barriers={}, pair_divided=pair)


def side_arcs(net, way):
    """Arcs of one carriageway in travel order."""
    arcs = [a for a in net.arcs if int(net.segments.at[a.seg, "osm_way_id"]) == way]
    nxt = {a.u: a for a in arcs}
    heads = set(nxt) - {a.v for a in arcs}
    out, cur = [], heads.pop()
    while cur in nxt:
        out.append(nxt[cur].id)
        cur = nxt[cur].v
    return out


def arc_of_way(net, way):
    return [a.id for a in net.arcs if int(net.segments.at[a.seg, "osm_way_id"]) == way]


def paired_units(net):
    return {u for u, ss in net.unit_segs.items() if len(ss) > 1}


def test_sides_are_aligned_and_paired(tmp_path):
    net = build(tmp_path, pair=True)
    assert len(paired_units(net)) == 3
    for u in paired_units(net):
        a, b = net.unit_segs[u]
        assert net.segments.at[a, "length_m"] == pytest.approx(100, abs=0.5)
        assert net.segments.at[b, "length_m"] == pytest.approx(100, abs=0.5)
        assert net.unit_len[u] == pytest.approx(100, abs=0.5)
    # splitting keeps total length; required km counts the divided road once
    assert net.segments[net.segments.osm_way_id.isin([10, 11])].length_m.sum() == pytest.approx(600, abs=1)
    m = S.evaluate(net, [], set(N.required_units(net)))
    assert m["required_km"] == pytest.approx(0.55, abs=0.002)


def test_unpaired_matches_original_definition(tmp_path):
    net = build(tmp_path, pair=False)
    assert not paired_units(net)
    assert N.required_units(net) == N.required_segments(net)
    m = S.evaluate(net, [], set(N.required_units(net)))
    assert m["required_km"] == pytest.approx(0.85, abs=0.002)


def test_one_side_covers_the_road(tmp_path):
    net = build(tmp_path, pair=True)
    m = S.evaluate(net, side_arcs(net, 10), paired_units(net))
    assert m["coverage_pct"] == pytest.approx(100.0)
    assert m["repeated_km"] == 0


def test_both_sides_once_is_not_a_repeat(tmp_path):
    net = build(tmp_path, pair=True)
    walk = side_arcs(net, 10) + [a for a in arc_of_way(net, 13) if net.arcs[a].u == 3] + side_arcs(net, 11)
    m = S.evaluate(net, walk, paired_units(net))
    assert m["coverage_pct"] == pytest.approx(100.0)
    assert m["repeated_km"] == 0 and m["uturns"] == 0


def test_same_side_twice_is_a_repeat(tmp_path):
    net = build(tmp_path, pair=True)
    east = [a for a in arc_of_way(net, 13) if net.arcs[a].u == 3]
    west = [a for a in arc_of_way(net, 12) if net.arcs[a].u == 6]
    walk = side_arcs(net, 10) + east + side_arcs(net, 11) + west + side_arcs(net, 10)
    assert not S.validate_walk(net, walk, 1, None)   # legal open walk
    m = S.evaluate(net, walk, paired_units(net))
    assert m["repeated_km"] == pytest.approx(0.3, abs=0.002)


def test_heuristic_matches_exact_with_pairs(tmp_path):
    net = build(tmp_path, pair=True)
    inst = S.Instance(net, N.required_units(net), 1, 1)
    res = S.solve(inst, time_limit=5, restarts=30, verbose=False)
    exact = S.exact_tiny(net, 1, 1) / 60
    assert res.metrics["coverage_pct"] == pytest.approx(100.0)
    assert res.metrics["score_min"] == pytest.approx(exact, abs=1e-3)
    assert not S.validate_walk(net, res.walk, 1, 1)
    # pairing only relaxes coverage, so the optimum can never get worse
    net2 = build(tmp_path, pair=False)
    assert exact <= S.exact_tiny(net2, 1, 1) / 60 + 1e-9
