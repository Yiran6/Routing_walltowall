# Wall-to-wall routing test: South Park / Georgetown / Boeing Field

Run date: 2026-12-14 · OSM data: BBBike Seattle extract 2026-12-05 (barriers) + Overpass roads 2026-12-12 · Staging: 8th Ave S & S Cloverdale St (provisional)

All outputs are in `outputs/pilot/` and `outputs/full/`. Run times are in `outputs/logs/runtime_summary.csv`, and the status log is `outputs/logs/status.log`.

## Headline results (full area, 10.02 km²)

| Scenario | Covered | Route km | U-turns | Est. drive time | Score | Time saved |
|---|---|---|---|---|---|---|
| Baseline (round trip) | 86.41 km (100%) | 221.2 | 94 | 899 min (15.0 h) | 1035 | – |
| 99% floor | 85.56 km (99.01%) | 205.5 | 74 | 768 min | 882 | 132 min (14.7%) |
| 95% floor | 82.18 km (95.10%) | 191.1 | 40 | 572 min | 672 | 327 min (36.4%) |

- The baseline covers every required segment (808 of 808). It includes 0 unreachable segments, and independent replay and the GPX found 0 legality errors.
- **U-turns dominate the score.** 94 U-turns × 5 min is 470 min, more than half of the 899 min estimate. Base driving is 429 min, made up of 375 min of traversal and 54 min of turn delays. Most U-turns are at dead ends, which cannot be avoided. Omitting dead-end spurs is why the 95% scenario saves so much.
- Repeated driving: 85.6 km (136 min surcharge). Driving outside the area as connectors: 80.5 km, mainly on freeways and on routes around the river and the airfield.
- The theoretical minimum is 164 min, the traversal time of the required roads alone with no connectors, turns or U-turns.

## Sensitivity tests

| Test | Result |
|---|---|
| Repeat cost 1× instead of 2× | 894 min / score 1031 vs 899 / 1035. The difference is within solver noise, so the 2× penalty barely changes the route. |
| Open route (no return to staging) | Saves only 6.8 min. Finish node 9328830365. |
| Exclude freeways/ramps from required (22.0 km) | 64.4 km required, 803 min, saving 96 min. U-turns stay at 94. |
| Pilot (~1 km², 15.7 km) | 191 min baseline. The 99% floor saves 24 min and the 95% floor saves 66 min (34.7%). |

## Validation

- 28 unit tests pass. They cover the scoring rules, forbidden turns, multi-arc restrictions, dead ends, disconnected roads, outside connectors, and 20 random grids against an exact solver. Every feasible grid matched the exact optimum. See `outputs/validation/test_report.txt`.
- Independent replay of each route matches the solver on km, repeats, coverage and U-turns. The GPX length differs from the computed length by 0.04%.
- The network audit (pilot) found:
  - length error vs geodesic: 0.04%
  - 0 directionality mismatches against Seattle Streets
  - 0 same-level crossings without a node
  - 9 grade-separated crossings, all handled correctly
- 213 turn restrictions were applied, 11 of them via-way. 21 blocking barriers were honoured.

## Road exceptions (`outputs/full/4_exceptions/`)

- **Scope/access exclusions:** 1,287 pieces, 104.6 km. These are alleys, service roads, private roads and similar, excluded as planned.
- **Unresolved map gaps:** 3 Seattle Streets segments (0.25 km) have no matching eligible OSM road. They are S Monroe St and its access road, and Dallas Ave S between 17th Ave S and S Donovan St. **These need a field or map check.**
- **Costly covered roads:** 40 segments (7.8 km) that each add 3 min or more to the route. These are the first candidates to drop.

## Run times (relaunch, PC kept awake)

| Stage | Pilot | Full |
|---|---|---|
| Network build + audit | 7 s | 37 s |
| Baseline route + validation | 121 s | 608 s |
| 1× repeat-cost run | 121 s | 605 s |
| Open-route run | 61 s | 305 s |
| No-freeway run | 60 s | 305 s |
| Driver handoff | 1 s | 2 s |
| 99% omission scenario | 121 s | 609 s |
| 95% omission scenario | 121 s | 614 s |
| Exceptions + maps | 3 s | 3 s |
| **Total** | **10.3 min** | **51.4 min** |

Nearly all of this time is the fixed search budget I set: 120 s per pilot search and 600 s per full-area search. Building the network and running the omission greedy step take seconds.

## Driver handoff (`outputs/full/3_handoff/`)

- `route.gpx`: waypoints, route and track
- `maneuvers.csv`, `.md` and `maneuvers_printable.html`: turn-by-turn instructions with repeat and outside-area notes
- `route_map.png`, plus `route_interactive.html` to view in a browser

## Caveats and open questions for the team

1. **A 15-hour drive is not one shift.** The route should be split into shifts, either by sub-area or by cutting the tour at the staging point. This hasn't been done.
2. **Not replayed in a navigation app.** Legality was checked against OSM only. Turns should be spot-checked in Google Maps, or on a test drive, before the field run.
3. **Conditional restrictions are always applied.** Time-of-day restrictions were treated as always in force, which is conservative.
4. **Barrier rule.** Barriers on major roads (tertiary and above) are ignored unless access is restricted. This rule was needed because a lift gate on the 1st Ave S Bridge would otherwise have closed the freeway.
5. **Heuristic variance of about 0.5%.** The 1× run beat the 2× baseline even when scored at 2×. A longer search or several seeds would tighten the result.
6. **Staging point is provisional.** Moving it changes the connector km but should barely change the coverage results.
7. **Data source.** The public Overpass server banned this client. Future data refreshes should use a Geofabrik or BBBike extract.

---

# Plan B: divided roads count once, plus repeat-reduction tests

Outputs: `outputs/pilot_paired/` and `outputs/full_paired/`. The earlier results are unchanged in `outputs/pilot/` and `outputs/full/`. The side-by-side table is `5_omissions/comparison_with_previous.csv`.

**Definition change.** A divided road now counts as covered when either side is driven. Each stretch is paired with the stretch opposite it, after the breaks on the two sides are lined up, and counts once at the average length of the two sides. Repeats are still counted per side: A→B on one side then B→A on the other is not a repeat. Two sides of the same named road are treated as one if they run in opposite directions within 70 m of each other. The limit is 70 m rather than 40 m because I-5's two sides are 45–60 m apart. The full area has 81 pairs, 19.3 km counted both sides: I-5, SR 509, West Marginal Way S, Beacon Ave S, the 1st Ave S Bridge, Myers Way S, Airport Way S, Highland Park Way SW and Olson Pl SW. Required road falls from 86.4 to 76.8 km. See `1_network/divided_road_pairs_summary.csv`.

| Full area | Required | Coverage | Route km | Repeated km | U-turns | Drive time | Score |
|---|---|---|---|---|---|---|---|
| Previous baseline (both sides required) | 86.4 | 100% | 221.2 | 85.6 | 94 | 899 min | 1035 |
| **Paired baseline** | 76.8 | 100% | 191.8 | 69.9 | 94 | **864 min** | 986 |
| Paired, score-ranked, 99% | 76.8 | 99.0% | 181.0 | 58.8 | 75 | 747 min | 851 |
| Paired, score-ranked, 95% | 76.8 | 95.0% | 176.1 | 58.0 | 41 | 560 min | 657 |
| Paired, score-ranked, 90% | 76.8 | 90.0% | 163.7 | 49.8 | 21 | **433 min** | 516 |
| Paired, repeat-ranked, 90% | 76.8 | 90.0% | 165.3 | 51.8 | 41 | 534 min | 619 |

Every route passes legality and independent replay checks with 0 errors. Run times were 10.3 min for the pilot and 51.5 min for the full area.

Findings:
1. **Pairing saves 30 km of driving but only 35 min**: repeated km falls 16 km and out-of-area driving falls 20 km. The 94 U-turns (470 min) are all on local dead ends and do not change.
2. **Repeat-ranked dropping did not beat score-ranked dropping, even on repeats** (51.8 vs 49.8 km at 90%). It kept twice as many U-turns, so it is 100 min slower. Most of the remaining ~50 km of repeats are structural: river and airfield crossings, interchanges and one-way streets. Dropping individual streets cannot remove them. Score-ranked dropping, which counts U-turns and repeats together, is the better method.
3. **Repeats level off at about 50–58 km** from 99% to 90% coverage. Each extra point of coverage given up mainly removes U-turns (94 → 21).
