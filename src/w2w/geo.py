"""Geometry helpers (projection, boundary polygons)."""
from __future__ import annotations

from functools import lru_cache

from pyproj import Geod, Transformer
from shapely.geometry import Polygon, box
from shapely.ops import transform

from . import config as C

_fwd = Transformer.from_crs(C.CRS_LL, C.CRS_M, always_xy=True)
_inv = Transformer.from_crs(C.CRS_M, C.CRS_LL, always_xy=True)
GEOD = Geod(ellps="WGS84")


def to_m(geom):
    return transform(_fwd.transform, geom)


def to_ll(geom):
    return transform(_inv.transform, geom)


def lonlat_to_m(lon, lat):
    return _fwd.transform(lon, lat)


@lru_cache(maxsize=1)
def study_polygon_ll() -> Polygon:
    return Polygon([(lon, lat) for lat, lon in C.STUDY_CORNERS_LATLON])


@lru_cache(maxsize=1)
def study_polygon_m() -> Polygon:
    return to_m(study_polygon_ll())


def geodesic_area_perimeter(poly_ll: Polygon):
    area, perim = GEOD.geometry_area_perimeter(poly_ll)
    return abs(area), perim


def square_m(cx: float, cy: float, side: float) -> Polygon:
    h = side / 2
    return box(cx - h, cy - h, cx + h, cy + h)
