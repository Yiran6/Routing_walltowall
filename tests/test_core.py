"""Milestone 2 validation tests on small networks with known answers."""
from __future__ import annotations

import itertools
import random

import pytest

from w2w import config as C
from w2w import solver as S
from w2w.network import required_segments
from toy import arc_between, area_m, build, node_id

T100 = 100 / (20 * C.URBAN_SPEED_FACTOR * 0.44704)  # 100 m residential, seconds


def solve_all(net, depot, time_limit=5, restarts=30, **kw):
    inst = S.Instance(net, required_segments(net), node_id(*depot), node_id(*depot), **kw)
    return inst, S.solve(inst, time_limit=time_limit, restarts=restarts, verbose=False)


# ---------------------------------------------------------------- basics
def square(tmp_path):
    nodes = [(0, 0), (1, 0), (1, 1), (0, 1)]
    ways = [(1, [(0, 0), (1, 0)], {}), (2, [(1, 0), (1, 1)], {}),
            (3, [(1, 1), (0, 1)], {}), (4, [(0, 1), (0, 0)], {})]
    return build(tmp_path, nodes, ways)


def test_one_pass_covers_two_way_segment(tmp_path):
    net = square(tmp_path)
    inst, res = solve_all(net, (0, 0))
    m = res.metrics
    assert m["coverage_pct"] == pytest.approx(100.0)
    assert m["n_arcs"] == 4 and m["repeated_km"] == 0 and m["uturns"] == 0
    assert all(v == 1 for v in m["passes"].values())
    assert not S.validate_walk(net, res.walk, node_id(0, 0), node_id(0, 0))


def stub(tmp_path):
    nodes = [(0, 0), (1, 0)]
    return build(tmp_path, nodes, [(1, [(0, 0), (1, 0)], {})])


def test_third_pass_still_costs_2x(tmp_path):
    net = stub(tmp_path)
    ab, ba = arc_between(net, (0, 0), (1, 0)), arc_between(net, (1, 0), (0, 0))
    m = S.evaluate(net, [ab, ba, ab], set(required_segments(net)))
    t = net.arcs[ab].time_s / 60
    assert m["base_traversal_min"] == pytest.approx(3 * t)
    assert m["repeat_surcharge_min"] == pytest.approx(2 * t)       # plan example
    assert m["uturns"] == 2
    assert m["score_min"] == pytest.approx(3 * t + 2 * t + 2 * 5)


def test_uturn_adds_five_minutes_and_repeat(tmp_path):
    net = stub(tmp_path)
    ab, ba = arc_between(net, (0, 0), (1, 0)), arc_between(net, (1, 0), (0, 0))
    m = S.evaluate(net, [ab, ba], set(required_segments(net)))
    t = net.arcs[ab].time_s / 60
    assert m["uturns"] == 1
    assert m["estimated_driving_time_min"] == pytest.approx(2 * t + 5)
    assert m["repeat_surcharge_min"] == pytest.approx(t)
    assert m["score_min"] == pytest.approx(3 * t + 5)


# ------------------------------------------------- forbidden turn / restriction
def plus(tmp_path, relations=()):
    nodes = [(1, 1), (0, 1), (2, 1), (1, 0), (1, 2)]
    ways = [(1, [(0, 1), (1, 1)], {}), (2, [(1, 1), (2, 1)], {}),
            (3, [(1, 0), (1, 1)], {}), (4, [(1, 1), (1, 2)], {})]
    return build(tmp_path, nodes, ways, relations)


def test_forbidden_turn_excluded(tmp_path):
    # driving east on way 1 into the centre, a left turn goes north onto way 4
    net = plus(tmp_path, [{"kind": "no_left_turn", "from": 1, "via_node": (1, 1), "to": 4}])
    a_in = arc_between(net, (0, 1), (1, 1))
    a_left = arc_between(net, (1, 1), (1, 2))
    assert a_left not in [t for t, _, _ in net.trans[a_in]]
    walk = [arc_between(net, (1, 0), (1, 1)), arc_between(net, (1, 1), (0, 1)),
            arc_between(net, (0, 1), (1, 1)), a_left]
    errs = S.validate_walk(net, walk, node_id(1, 0), node_id(1, 2))
    assert any("no_left_turn" in e for e in errs)
    inst, res = solve_all(net, (0, 1))
    assert not S.validate_walk(net, res.walk, node_id(0, 1), node_id(0, 1))
    assert res.metrics["coverage_pct"] == pytest.approx(100.0)


def test_dead_end_needs_turnaround(tmp_path):
    net = plus(tmp_path)
    inst, res = solve_all(net, (1, 1))
    m = res.metrics
    assert m["coverage_pct"] == pytest.approx(100.0)
    assert m["uturns"] == 4                      # one per dead-end arm
    exact = S.exact_tiny(net, node_id(1, 1), node_id(1, 1)) / 60
    assert m["score_min"] == pytest.approx(exact, rel=1e-6)


def test_multi_arc_restriction(tmp_path):
    """no_u_turn from way 1 via ways 5,6 (two arcs) to way 2: a divided-road style loop."""
    #   (0,0)-1->(1,0)-5->(2,0)
    #             |        |
    #   (0,1)<-2-(1,1)<-6-(2,1)      way 5 east, way 7 north (2,0)->(2,1), way 6 west
    nodes = [(0, 0), (1, 0), (2, 0), (2, 1), (1, 1), (0, 1)]
    ways = [(1, [(0, 0), (1, 0)], {"oneway": "yes"}),
            (5, [(1, 0), (2, 0)], {"oneway": "yes"}),
            (7, [(2, 0), (2, 1)], {"oneway": "yes"}),
            (6, [(2, 1), (1, 1)], {"oneway": "yes"}),
            (2, [(1, 1), (0, 1)], {"oneway": "yes"}),
            (8, [(1, 0), (1, 1)], {}),           # cross street
            (9, [(0, 1), (0, 0)], {})]
    net = build(tmp_path, nodes, ways,
                [{"kind": "no_straight_on", "from": 1, "via_ways": [5, 7, 6], "to": 2}])
    rs = [r for r in net.restrictions if r.get("applied")]
    assert rs and rs[0]["type"] == "via_way" and len(rs[0]["chain_arcs"]) == 3
    seq = [arc_between(net, (0, 0), (1, 0)), arc_between(net, (1, 0), (2, 0)),
           arc_between(net, (2, 0), (2, 1)), arc_between(net, (2, 1), (1, 1)),
           arc_between(net, (1, 1), (0, 1))]
    errs = S.validate_walk(net, seq, node_id(0, 0), node_id(0, 1))
    assert any("via-way" in e for e in errs)
    inst, res = solve_all(net, (0, 0))
    assert not S.validate_walk(net, res.walk, node_id(0, 0), node_id(0, 0))
    assert res.metrics["coverage_pct"] == pytest.approx(100.0)
    exact = S.exact_tiny(net, node_id(0, 0), node_id(0, 0)) / 60
    assert res.metrics["score_min"] == pytest.approx(exact, rel=1e-6)
    # the same loop without the restriction is cheaper, so the restriction binds
    net2 = build(tmp_path, nodes, ways)
    exact2 = S.exact_tiny(net2, node_id(0, 0), node_id(0, 0)) / 60
    assert exact2 < exact


def test_disconnected_road_reported(tmp_path):
    nodes = [(0, 0), (1, 0), (1, 1), (0, 1), (5, 0), (6, 0)]
    ways = [(1, [(0, 0), (1, 0)], {}), (2, [(1, 0), (1, 1)], {}),
            (3, [(1, 1), (0, 1)], {}), (4, [(0, 1), (0, 0)], {}),
            (10, [(5, 0), (6, 0)], {})]          # island
    net = build(tmp_path, nodes, ways)
    inst, res = solve_all(net, (0, 0))
    reach = inst.reachable_arcs()
    island = [s for s in required_segments(net) if net.segments.at[s, "osm_way_id"] == 10]
    assert island and not any(net.arcs[a].seg in island for a in reach)
    assert res.metrics["n_covered"] == res.metrics["n_required"] - 1
    assert not S.validate_walk(net, res.walk, node_id(0, 0), node_id(0, 0))


def test_outside_connector_used(tmp_path):
    # two one-way required streets inside x in [0,1]; they connect only through
    # roads at x=2, which lie outside the study box
    nodes = [(0, 0), (1, 0), (0, 1), (1, 1), (2, 0), (2, 1)]
    ways = [(1, [(0, 0), (1, 0)], {"oneway": "yes"}),
            (2, [(1, 1), (0, 1)], {"oneway": "yes"}),
            (3, [(1, 0), (1, 1)], {"highway": "service"}),     # not drivable in model
            (4, [(1, 0), (2, 0)], {}), (5, [(2, 0), (2, 1)], {}),
            (6, [(2, 1), (1, 1)], {}), (7, [(0, 1), (0, 0)], {"oneway": "yes"})]
    area = area_m(0, 0, 1, 1)
    net = build(tmp_path, nodes, ways, area=area)
    inst, res = solve_all(net, (0, 0))
    m = res.metrics
    assert m["coverage_pct"] == pytest.approx(100.0)
    assert m["outside_km"] > 0
    assert not S.validate_walk(net, res.walk, node_id(0, 0), node_id(0, 0))


# ------------------------------------------------ heuristic vs exact optimum
def random_grid(tmp_path, seed):
    rng = random.Random(seed)
    nodes = [(i, j) for i in range(3) for j in range(3)]
    ways, wid = [], 1
    for i, j in nodes:
        for di, dj in ((1, 0), (0, 1)):
            q = (i + di, j + dj)
            if q in nodes and rng.random() < 0.85:
                tags = {}
                r = rng.random()
                if r < 0.2:
                    tags["oneway"] = "yes"
                elif r < 0.3:
                    tags["oneway"] = "-1"
                ways.append((wid, [(i, j), q], tags))
                wid += 1
    return build(tmp_path, nodes, ways), ways


@pytest.mark.parametrize("seed", range(20))
def test_heuristic_matches_exact_on_small_grids(tmp_path, seed):
    net, ways = random_grid(tmp_path, seed)
    depot = (1, 1) if node_id(1, 1) in net.node_deg else (0, 0)
    if node_id(*depot) not in net.node_deg:
        pytest.skip("depot not in network")
    try:
        exact = S.exact_tiny(net, node_id(*depot), node_id(*depot)) / 60
    except RuntimeError:
        pytest.skip("too large for exact search")
    if exact == float("inf"):
        # no legal closed walk exists; the solver must say so, not invent one
        try:
            inst, res = solve_all(net, depot, restarts=60)
        except RuntimeError as exc:
            assert "no feasible walk" in str(exc)
            return
        assert res.metrics["coverage_pct"] < 100
        return
    inst, res = solve_all(net, depot, restarts=60)
    assert res.metrics["coverage_pct"] == pytest.approx(100.0)
    assert not S.validate_walk(net, res.walk, node_id(*depot), node_id(*depot))
    # heuristic is not guaranteed optimal; record the gap
    gap = res.metrics["score_min"] / exact - 1
    print(f"seed {seed}: heuristic {res.metrics['score_min']:.2f} exact {exact:.2f} gap {gap:.1%}")
    assert gap <= 0.10
