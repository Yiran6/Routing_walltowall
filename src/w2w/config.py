"""Run configuration: boundary, eligibility rules, speeds, and cost parameters.

Every run writes these values into its run_meta.json so results can be traced
back to the assumptions that produced them.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"
RAW = DATA / "raw"
OUT = ROOT / "outputs"

# --- Study area (WGS84, clockwise from the slides) -------------------------
STUDY_CORNERS_LATLON = [
    (47.541207, -122.344042),  # NW
    (47.545460, -122.297118),  # NE
    (47.522632, -122.284814),  # SE
    (47.519037, -122.342225),  # SW
]
SLIDE_AREA_KM2 = 10.02
SLIDE_PERIMETER_KM = 13.05

# Projected CRS for all length / area work (UTM 10N, metres).
CRS_M = "EPSG:32610"
CRS_LL = "EPSG:4326"

# Connector network: eligible roads within this distance of the boundary are
# loaded as legal connectors. A wider buffer is tested for unreachable roads.
CONNECTOR_BUFFER_M = 1500
WIDE_BUFFER_M = 3000
DOWNLOAD_BUFFER_M = 3200

# --- Road eligibility -------------------------------------------------------
# Publicly drivable streets, highways and ramps form the baseline scope.
ELIGIBLE_HIGHWAY = {
    "motorway", "motorway_link", "trunk", "trunk_link",
    "primary", "primary_link", "secondary", "secondary_link",
    "tertiary", "tertiary_link", "unclassified", "residential",
    "living_street", "road",
}
# Drivable but held for review by the monitoring team (not in the baseline
# denominator and not used as connectors).
REVIEW_HIGHWAY = {"service"}
# Access values that make a road unavailable to the monitoring vehicle.
RESTRICTED_ACCESS = {
    "private", "no", "customers", "delivery", "agricultural", "forestry",
    "permit", "military", "emergency", "destination",
}
EXCLUDED_STATUS_HIGHWAY = {"construction", "proposed", "abandoned", "razed", "disused"}

# --- Speeds (mph) -----------------------------------------------------------
# Defaults by class, informed by Seattle's posted-limit policy (25 mph arterial
# default, 20 mph residential default) and WSDOT freeway limits. A tagged
# maxspeed overrides the default. Travel speed = limit * URBAN_SPEED_FACTOR to
# reflect signals, stop signs and traffic; freeways use FREEWAY_SPEED_FACTOR.
DEFAULT_SPEED_MPH = {
    "motorway": 60, "motorway_link": 35, "trunk": 45, "trunk_link": 30,
    "primary": 30, "primary_link": 25, "secondary": 30, "secondary_link": 25,
    "tertiary": 25, "tertiary_link": 25, "unclassified": 25, "residential": 20,
    "living_street": 10, "road": 20, "service": 10,
}
URBAN_SPEED_FACTOR = 0.75
FREEWAY_SPEED_FACTOR = 0.90
FREEWAY_CLASSES = {"motorway", "trunk"}

# --- Turn model (seconds) ----------------------------------------------------
TURN_DELAY_S = {"straight": 0.0, "right": 5.0, "left": 10.0, "sharp_left": 15.0}
UTURN_ALLOWANCE_S = 300.0  # plan: five minutes per permitted U-turn
# U-turns are allowed only at intersections or dead ends on these classes
# (never on freeways/ramps, never mid-block). RCW 46.61.295 permits a U-turn
# where it can be made safely; freeway U-turns are prohibited.
UTURN_OK_HIGHWAY = {
    "residential", "unclassified", "living_street", "road", "tertiary",
    "secondary", "primary",
}

# --- Objective --------------------------------------------------------------
# Each later pass of a physical segment costs twice its base time, i.e. a
# surcharge of 1x base on top of the base time (plan: three 1-min passes ->
# 3 min base + 2 min surcharge). The "no repeat penalty" comparison sets this to 0.
REPEAT_SURCHARGE = 1.0

# --- Divided roads -------------------------------------------------------------
# Two one-way sides of the same named road, opposite directions, within this
# offset, form one coverage unit: driving either side covers the road. Each
# side still counts its own repeats (A->B on one side, B->A on the other is
# not a repeat). Coverage length of a unit = mean of the two sides.
PAIR_DIVIDED_ROADS = True
DIVIDED_MAX_OFFSET_M = 70.0   # I-5 sides are 45-60 m apart (wide median)
DIVIDED_MIN_PIECE_M = 10.0

# --- Omission scenarios ----------------------------------------------------
COVERAGE_FLOORS = [0.99, 0.95]
PAIRED_SCORE_FLOORS = [0.99, 0.95, 0.90]   # score-ranked omissions (paired runs)
PAIRED_REPEAT_FLOORS = [0.90]              # repeat-ranked omissions (paired runs)
REPEAT_RANK_CANDIDATES = 80                # candidates replayed per greedy step
NEARBY_M = 150.0         # tentative "nearby for monitoring" distance
GRID_CELL_M = 250.0      # neighbourhood check cell size
MIN_CELL_RETAIN = 0.5    # a cell with >= MIN_CELL_KM must keep this share
MIN_CELL_KM = 0.3

# --- Search effort ----------------------------------------------------------
TIME_LIMIT_S = 600
