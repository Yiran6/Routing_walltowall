# Wall-to-wall driving project plan

*Revised 2026-12-16 to include the pilot and full-area test runs. Results, run times and caveats are in [REPORT.md](REPORT.md).*

## Goal and test area

Generate a legal, turn-by-turn route for mobile monitoring that covers all or nearly all drivable roads in the study area. Measure the unique road kilometers inside the boundary, estimate the distance and driving time of the actual route, and identify roads that are difficult or impossible to include under the modeled conditions. Prioritize the road inventory, maximum-coverage route, and driver handoff. Analyze selective omissions after those are working.

Start with a roughly 1 km² pilot inside the full study area. Then run the same workflow on the full Seattle test area around South Park, Georgetown, and Boeing Field. The supplied [study-area slides](wall-to-wall%20driving%20area.pptx) show an area of 10.02 km² and a perimeter of 13.05 km. They give these four WGS84 corners, listed clockwise.

| Corner | Latitude | Longitude |
| --- | ---: | ---: |
| Northwest | 47.541207 | -122.344042 |
| Northeast | 47.545460 | -122.297118 |
| Southeast | 47.522632 | -122.284814 |
| Southwest | 47.519037 | -122.342225 |

## Road inventory and coverage

- Start with a dated OpenStreetMap extract that includes the study area, a surrounding connector network, and turn-restriction relations. Cross-check road inventory gaps against Seattle's street data where available. Retain the data versions, road eligibility rules, and speed assumptions with each run. [OpenStreetMap vehicle restrictions](https://wiki.openstreetmap.org/wiki/Restrictions) · [OpenStreetMap turn restrictions](https://wiki.openstreetmap.org/wiki/Relation%3Arestriction) · [Seattle Streets dataset](https://www.seattle.gov/documents/Departments/SDOT/GIS/Seattle_Streets_OD.pdf#page=1)
  - **Data source going forward:** download a regional extract once (Geofabrik `washington-latest.osm.pbf`) and cut each test area from it locally by its lat/lon corners. Don't query the public Overpass API repeatedly. The test runs used Overpass road data dated 2026-12-12 and a BBBike Seattle extract dated 2026-12-05 for barrier nodes. The main Overpass server then blocked our network's IP for heavy automated use.
- Use publicly drivable streets, highways, and ramps as the initial coverage scope. Review alleys, service roads, and roads with unclear access. Log private or restricted roads and other mapped road exclusions with a reason. Use the monitoring vehicle and planned driving window to resolve applicable restrictions.
- Measure each physical road segment's length inside the polygon. A two-way segment counts once, and a pass in either legal direction covers it. Split geometry at the boundary for length and coverage accounting and preserve the legal connectivity of the road. Use unique eligible in-area kilometers as the coverage denominator, including eligible segments that turn out to be unreachable.
- **Divided roads (revised).** A road built as two separate one-way sides counts as covered when **either side** is driven. Two sides are treated as one road when they have the same name, run in opposite directions, and are within 70 m of each other. Ramps don't count. The two sides are first split at matching points, so each stretch has a twin opposite it, and each pair counts once at the average length of its two sides. Repeats are still counted per side: A→B on one side then B→A on the other is not a repeat, but driving the same side twice is. The earlier "count both sides separately" definition stays available for comparison.
- **Validating a new network extract and handling map mismatches.** Each new extract, such as a fresh Geofabrik download, is checked before routing:
  1. **Diff against the last accepted network.** List ways added, removed or retagged inside the area: road class, one-way, access, name, and turn restrictions. Report the change in eligible km by road class. Large or unexpected changes are reviewed before use.
  2. **Re-run the network audit:**
     - length check;
     - one-way agreement with Seattle Streets;
     - same-level crossings without a node;
     - grade-separated crossings;
     - reachability from staging;
     - count of turn restrictions applied and barriers on the network.
  3. **Cross-check against Seattle Streets in both directions.** List Seattle street segments with no drivable OSM road within 20 m, and drivable OSM roads with no Seattle segment. Every mismatch goes on a review list.
  4. **Triage each mismatch:** compare OSM, Seattle Streets and a third view (Google Maps, recent aerial imagery or Street View). Use the third view only as a visual reference; don't copy data from Google. If the sources disagree or the imagery is old, flag the road for a field check.
  5. **Record decisions in an overrides file** (`data/overrides.csv`). Each entry holds:
     - which road: OSM way or Seattle segment ID;
     - the decision: include, exclude, or change one-way;
     - the evidence, who checked, and the date.

     The network build applies these overrides, so decisions carry over to every future extract. Optionally, report confirmed errors to OpenStreetMap.
  6. **Replay the route in the navigation app** (milestone 4). This catches mismatches that matter for the actual drive, such as closures or banned turns.

  Example from the current run: the Seattle Streets segments of S Monroe St and its access road have no drivable OSM road. A check found that road closed, so excluding it is correct. Dallas Ave S between 17th Ave S and S Donovan St is in Seattle Streets and looks like a normal street on Google Maps, but OSM maps it as a footway (way 998010210). It is pending confirmation before it gets an override.
- Allow legal outside-area connections where useful. Include their kilometers, travel time, and repeat costs in route totals and show their contribution separately. Test a wider network around suspected disconnections before concluding that a road is unreachable in the model. The 1.5 km connector buffer left 11 pilot segments unreachable, so the buffer is widened to 3 km when needed.

## Routing method and objective

Use a **mixed rural postman model with turn restrictions and penalties**. The required objects are road segments, or divided-road pairs. Represent each permitted travel direction as a directed arc and connect arcs only through legal turns. Track enough of the incoming path to enforce restrictions spanning several arcs. Represent a legal turnaround as an explicit maneuver, and review proposed turnaround locations and ambiguous access before handing off a route. [Mixed rural postman problem with turn penalties](https://www.sciencedirect.com/science/article/pii/S0305054800000915) · [Washington U-turn rule](https://app.leg.wa.gov/RCW/default.aspx?cite=46.61.295)

1. Choose a publicly accessible staging point and use a round trip as the provisional baseline. Keep endpoints fixed for comparisons. If the crew can finish elsewhere, also test an open route to measure the potential savings. The provisional staging point is 8th Ave S & S Cloverdale St, South Park (OSM node 53184641).
2. Check which travel arcs can be reached from the start and then legally lead to the finish. Flag failures for review. Construct an initial walk by joining uncovered segments or short groups of segments with legal shortest-path connectors, using the current repeat and turn costs to guide path selection. Credit eligible roads driven on those connectors.
3. Improve the walk by trying alternative coverage directions, segment group orderings, and connector paths. Score the actual ordered traversal after each change so the repeat cost reflects the whole walk. Use Python with GeoPandas/Shapely for the geometry and a turn-aware graph for the search. Start with the heuristic, check small cases with known solutions, and record runtime and coverage on both study areas. Report the best route found and any gaps under the run's time limit.

How the method was implemented:
- **Turn-aware graph.** Each node of the graph is one direction of travel on one segment, and each link is one legal turn. A link carries its turn delay: 0 s straight, 5 s right, 10 s left, 15 s sharp left. A U-turn is a link with the 5-minute allowance. U-turns are allowed only at dead ends, at barrier-closed roads, and at junctions with 3 or more legs on local or arterial roads. Banned turns have no link. Restrictions spanning several streets get duplicated nodes, so the rule holds whichever way the route arrives.
- **Search.** Each required item becomes a task with one option per travel direction, as a generalized travel-salesman problem (Corberán et al., 2002). Shortest legal connections come from Dijkstra's algorithm. The search builds a nearest-neighbour tour, then improves it:
  - moves short chains of tasks to other positions (or-opt) and reverses stretches of the tour (2-opt);
  - re-chooses each task's direction with a layered dynamic program;
  - drops tasks already driven on connectors;
  - repeatedly tears out a nearby cluster of tasks and rebuilds that part of the tour (iterated local search).

  Every candidate route is scored by replaying the actual ordered drive.
- **Barriers.** Gates and bollards close local streets. On major roads, a barrier only closes the road when access is explicitly restricted. This rule exists because lift gates on the 1st Ave S Bridge would otherwise have closed the freeway.

For the baseline, maximize **unique eligible kilometers covered** first. Among routes with that coverage, minimize the score below.

| Cost component | Treatment |
| --- | --- |
| Base driving time | Sum the directional traversal time for every pass plus any modeled ordinary turn delay. Start with documented road-class speeds informed by available speed limits, then check against pilot drive times if available. Used in the test runs: posted limit or road-class default × 0.75 on urban roads, × 0.90 on freeways. |
| Repeat penalty | The first pass costs its base traversal time. Each later pass of the same physical segment, in either direction, costs twice that pass's base traversal time. For three one-minute passes, the base time is three minutes and the repeat surcharge is two minutes. The setting `REPEAT_SURCHARGE = 1.0` is this rule: 1× extra on top of base, 2× in total. |
| U-turn allowance | Add five minutes per permitted U-turn to modeled driving time and carry that allowance into the score. A U-turn that leads to a repeat incurs both costs. |

**Estimated driving time** = base driving time + U-turn allowance. **Optimization score** = estimated driving time + repeat surcharge. Report the two values separately. The driver estimate includes the actual time spent retracing roads once and the requested U-turn allowance. The score is only the search objective. Record the speed and delay assumptions alongside it.

## Pilot test (completed)

**Pilot area.** A 1 km × 1 km square centred near 47.526, -122.330 in South Park, chosen by scoring 195 candidate squares for:
- local streets and dead ends;
- turn restrictions and one-way roads;
- roads crossing the boundary.

It includes SR 509, West Marginal Way S, Myers Way S and residential grids. It holds 15.7 km of eligible road: 157 segments, or 13.8 km when one side of a divided road counts.

**Synthetic validation tests** (34, all passing; `outputs/validation/`):
- **Scoring rules:** one pass covers a two-way segment; a third pass still costs 2×; a U-turn adds 5 min plus a repeat.
- **Network rules:**
  - a forbidden turn is excluded;
  - a dead end needs a turnaround;
  - a multi-arc (via-way) restriction is enforced;
  - a disconnected road is reported;
  - an outside-area connector is used.
- **Divided roads:**
  - the two sides line up and pair;
  - one side covers the road;
  - driving both sides once is not a repeat;
  - driving the same side twice is.
- **Search quality:** on 20 random small grids and one paired network, the heuristic matched an exact solver whenever the grid had a feasible route.

**Pilot network audit:**
- Length check: projected vs geodesic length differs by 0.04%.
- 0 directionality mismatches against Seattle Streets.
- 0 same-level crossings without a shared node.
- 9 grade-separated crossings, all handled correctly.
- 213 turn restrictions applied (full-area network).

**Pilot route runs.** The search limit was 120 s per search.
- **Baseline round trip:** covered 100%, drove 54.3 km, made 20 U-turns, took 191 min.
- **Divided roads counted once:** 181 min.
- **Comparisons:** a no-repeat-penalty run, an open route, a no-freeway scope run, and omission scenarios at 99/95/90%.

## Evaluating the results

Every route is checked and compared the same way.

1. **Legality.** An independent check replays the ordered route against the raw restriction list, not the graph built from it, and rejects:
   - banned turns;
   - disconnected steps;
   - U-turns where none is permitted;
   - a wrong start or finish.

   All routes so far have 0 errors.
2. **Independent recompute.** Route km, repeated km, repeat surcharge, covered km and U-turn count are recomputed from the ordered arc list, the GPX file (geodesic length) and the maneuver list. They must match the solver's figures; the GPX length differs by 0.04%.
3. **Metrics reported per run:**
   - coverage: unique eligible and covered km, coverage %;
   - distance: route km, repeated km, km driven 3+ times, outside-area km and time;
   - U-turns: count and allowance minutes;
   - totals: repeat surcharge, estimated driving time, score, runtime.
4. **Lower bound.** Driving each required road once, with no connectors, turns or U-turns, takes 164 min for the full area. That is the theoretical floor for any route.
5. **Comparisons at equal settings.** Comparisons share the same endpoints, network, costs and search time:
   - repeat penalty on vs off;
   - round trip vs open route;
   - freeways required vs not;
   - divided roads both sides vs one side;
   - each coverage floor.
6. **Heuristic variance.** Repeat runs differ by about 0.5%. Read differences smaller than that as noise.

## Balancing U-turns, repeats and coverage

U-turns and repeats are separate costs that partly overlap. Every U-turn creates repeat driving, because the route backs out over the street it just drove. Most repeats, though, involve no U-turn: they come from re-driving streets to reach other parts of the route. In the full-area baseline (both sides required):

| Source of cost | Amount |
|---|---|
| 94 U-turns (almost all at local dead ends) | 470 min of allowance, more than half the 899-min estimate |
| Repeats right after a U-turn (backing out of dead ends) | 17.3 km |
| Repeats with no U-turn (river and airfield crossings, interchanges, one-way streets, outside-area connectors) | 68.3 km |

To trade coverage against cost, the omission method drops roads one group at a time until a coverage floor is reached, then re-optimizes the whole route. Every drop must pass these guards:
- every dropped point stays within 150 m of retained coverage, without crossing the river or a freeway;
- freeway mainlines are never dropped;
- each 250 m grid cell keeps at least half its road length.

Two ways of choosing which roads to drop were tested:
- **Score-ranked:** drop the roads that save the most score per km of coverage lost. Score counts drive time, U-turns and repeats together.
- **Repeat-ranked:** drop the roads that remove the most repeated km per km of coverage lost, measured by replaying the route without them.

Full-area results with one side of a divided road counting (76.8 km required):

| Run | Coverage | U-turns | Repeated km | Drive time | Score |
|---|---|---|---|---|---|
| Baseline | 100% | 94 | 69.9 | 864 min | 986 |
| Score-ranked, 99% floor | 99.0% | 75 | 58.8 | 747 min | 851 |
| Score-ranked, 95% floor | 95.0% | 41 | 58.0 | 560 min | 657 |
| Score-ranked, 90% floor | 90.0% | 21 | 49.8 | 433 min | 516 |
| Repeat-ranked, 90% floor | 90.0% | 41 | 51.8 | 534 min | 619 |

Conclusions:
- **Giving up coverage mostly buys fewer U-turns.** From 100% down to 90% coverage, U-turns fall from 94 to 21, while repeated km levels off at about 50–58 km.
- **The remaining repeats are structural.** They come from the river and airfield crossings, interchanges and one-way streets, and dropping individual streets can't remove them.
- **Repeat-ranked dropping is worse on every measure**, including repeats. Use score-ranked dropping.
- **Counting one side of a divided road saves 30 km of driving but only 35 min**, because the U-turns are on local dead ends and are unaffected.
- **The 2× repeat penalty barely changes the route.** Without it the drive time is 894 vs 899 min. An open route saves only about 7 min.
- **Recommended:** one side of a divided road counts, and omissions are score-ranked. The floor is the team's choice: 100% is about 14.4 h of driving and 90% about 7.2 h.

## Hard-to-cover roads and optional omissions

After delivering the baseline, minimize the same score at coverage floors of **99%**, **95%** and **90%** of eligible road kilometers, subject to spatial coverage. Start with the baseline walk and test likely high-cost segments or short branches, such as a long detour or dead end with repeated approaches. Relax their coverage requirement and rerun the whole route with the same endpoints, network, costs, and comparable search effort. A relaxed segment still counts as covered if the resulting route drives it. Compare scenarios by:
- estimated minutes and percentage of driving time saved;
- actual unique kilometers and percentage omitted;
- minutes saved per kilometer omitted.

Report a coverage shortfall explicitly if the requested floor cannot be demonstrated.

Measure distance from points along each candidate omission to the nearest retained coverage. Review major barriers such as the river or freeway when interpreting proximity. Protect isolated roads, inspect retained road length by neighborhood or grid cell, and reject scenarios that remove coverage from a whole neighborhood. The guards listed in the previous section are provisional until the team agrees on what counts as nearby for monitoring.

Produce a map and a table of difficult and uncovered roads. Include the segment ID, road name, in-area length, location, scenario, reason, and estimated time savings where a reroute was tested. Reasons should distinguish scope or access exclusions, modeled reachability failures, unresolved map or search gaps, and deliberate scenario omissions. Flag costly covered roads too, so the team can see which detours or turnarounds the baseline requires.

## Deliverables and milestones

| Milestone | Output and completion check | Status |
| --- | --- | --- |
| 1. Build and audit the pilot network | Save the boundary, road inventory, eligibility rules, and a map of gaps. Independently spot-check clipped road lengths, directionality, separated carriageways, and crossings at different grades. | Done |
| 2. Generate and validate the pilot route | Produce the ordered route and replay it against the travel graph. Run the synthetic tests listed under Pilot test. Recompute distance, time, repeat charges, and coverage independently from the ordered route. Compare runs with and without the repeat penalty at equal coverage. | Done (34 tests pass) |
| 3. Generate the full-area route | Provide a summary of unique eligible and covered kilometers, coverage percentage, total route kilometers, repeated and outside-area kilometers and time, U-turn count, estimated driving time, score, and runtime. Include the coverage map and road-level exceptions as GIS data and CSV. | Done, for both divided-road definitions |
| 4. Deliver the driver handoff | Provide a route map, ordered GPX track, and a printable maneuver list with start and finish, street names, turn instructions, and distances. Replay the route in the chosen navigation tool and check that it preserves the intended segment order, including repeats. Use the track and maneuver list when app rerouting changes the route. | Files done. Navigation-app replay and splitting into shifts are still to do |
| 5. Evaluate selective omissions | Provide a side-by-side comparison of the baseline and the 99%, 95% and 90% runs, with score-ranked and repeat-ranked dropping, and a map showing the location and concentration of omissions. Report the savings and coverage gaps for each run. | Done |
| 6. Next steps | Switch the road data to a local Geofabrik extract cut by lat/lon, with the extract-validation steps and an overrides file for map mismatches. Split the route into shifts. Replay the route in the navigation app. Field-check the open map gaps. Calibrate speeds and the U-turn allowance against a pilot drive. | Open |

## Questions

1. **Start and end point.** The route currently starts at 8th Ave S & S Cloverdale St in South Park. Is that a good place to park and start? Does the driver have to come back to the same place at the end? Finishing somewhere else saves only about 7 minutes, so returning to the start costs little.
2. **Length of a driving day.** Driving every road takes about 14.4 hours. What is the longest a driver can work in one shift, and over how many days or shifts can the drive be split? Should each shift cover its own part of the area, for example one on each side of the river?
3. **How much of the area must be driven?** Skipping a small share of the roads saves a lot of time:

   | Share of roads driven | Driving time |
   |---|---|
   | 100% | about 14.4 h |
   | 99% | about 12.5 h |
   | 95% | about 9.3 h |
   | 90% | about 7.2 h |

   Which level is acceptable for the monitoring goals?
4. **Roads split by a median.** Some roads, like I-5, SR 509 and Beacon Ave S, have two separate one-way sides. We now count such a road as covered when the car drives either side. Should any of them still be driven on both sides, for example if traffic on each side differs a lot? We treat two sides as one road when they are within 70 m of each other, which is wide enough to include I-5. Is that reasonable?
5. **Which roads to include.** Freeways and their on/off ramps are included (22 km, about 1.5 hours of driving). Alleys and service roads (driveways, parking-lot roads) are left out. Should we keep it this way? Are there other roads that shouldn't be sampled?
6. **How close is close enough?** When we choose to skip a road to save time (for the 99%, 95% or 90% options), we only skip roads that are near roads the car still drives, so every area is still measured. Current rules:
   - every part of a skipped road must be **within 150 m** (about 1.5 city blocks) of a road the car does drive;
   - that nearby road can't be across the river or a freeway, because those separate neighbourhoods;
   - if the map is cut into 250 m × 250 m squares, each square still gets at least half of its roads driven, so no neighbourhood is skipped entirely;
   - freeways are never skipped.

   Are these distances right for what the monitoring equipment can represent? Would a smaller or larger distance be better?
7. **Time and cost assumptions.** The plan uses these assumptions:
   - each turnaround (U-turn) costs 5 minutes;
   - driving the same road again counts double, so the route prefers new roads;
   - speeds come from the posted speed limits, reduced for city traffic.

   Should these assumptions stay? (The "counts double" rule turned out to make little difference to the route.) Any real information would help us make the time estimates more accurate, such as actual driving speeds on these roads or how long a turnaround really takes. Records from earlier monitoring drives would also be useful.
8. **Navigation and driving times.** Which navigation app or device, vehicle, and time of day will be used? Some roads have rules that apply only at certain hours; for now we assume those rules always apply.
9. **When maps disagree.** Our road map (OpenStreetMap), the City of Seattle's street list and Google Maps sometimes disagree about whether a road exists or can be driven. Which one should we trust? Our proposal:
   - check the road in Street View or in person first;
   - otherwise, trust the City's list for whether the street exists, and OpenStreetMap for one-way streets and turn rules;
   - write each decision down so it's reused next time.

   Who should approve these decisions? Is a recent Street View image enough, or does someone need to visit the street?
10. **Map data and checks.** Is it OK to use a dated download of OpenStreetMap from Geofabrik (a standard free source) for all test areas, and to run the checks described under "Road inventory and coverage" every time we download new map data?
11. **How do we judge whether a route is good?** Two parts:
    - **Following the route.** The route drives some roads more than once, so a single map of the whole route is hard to follow by eye. Options include:
      - one map per part of the drive, such as per hour or per shift, with numbered stops;
      - colours that change along the route to show the order of driving;
      - a clickable map that replays the drive step by step.

      Which would be most useful for reviewing a route and for the driver?
    - **Judging coverage beyond "every road was driven".** Today a route is judged by two things. First, how much of the road length it drives. Second, a score that adds up the driving time, 5 minutes for each U-turn, and extra time for driving a road again. Every road counts the same. Should some roads count more than others? Possible reasons:
      - many people live nearby;
      - sensitive places are nearby, such as schools, daycares, clinics or senior housing;
      - pollution sources are nearby, such as freeways, truck routes, rail yards, the airport or industrial sites.

      With weights like these, the time-saving options (99%, 95%, 90%) would skip low-priority roads first and keep high-priority ones. Is that wanted? If so, which data sources should we use for residents, sensitive places and pollution sources?

      A related question: for monitoring, is driving some important roads more than once, or at different times of day, actually useful rather than wasted time?
