"""Driver handoff: ordered GPX track, maneuver list, route and coverage maps."""
from __future__ import annotations

import html
import json

import geopandas as gpd
import matplotlib
import numpy as np
import pandas as pd
from shapely.geometry import LineString, Point

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.collections import LineCollection  # noqa: E402

from . import config as C  # noqa: E402
from .geo import GEOD, to_ll  # noqa: E402
from .network import Network, _turn_kind  # noqa: E402

HW_LABEL = {"motorway": "freeway", "motorway_link": "ramp", "trunk": "highway", "trunk_link": "ramp",
            "primary_link": "ramp", "secondary_link": "ramp", "tertiary_link": "slip lane"}


def arc_coords_m(net: Network, ai: int):
    a = net.arcs[ai]
    seg = net.segments.loc[a.seg]
    c = list(seg.geometry.coords)
    return c if a.u == seg.u else c[::-1]


def road_label(net: Network, seg_id: int) -> str:
    r = net.segments.loc[seg_id]
    if r["name"]:
        return r["name"]
    return f"unnamed {HW_LABEL.get(r.highway, r.highway + ' road')}"


def track_lonlat(net: Network, walk):
    pts = []
    for ai in walk:
        c = arc_coords_m(net, ai)
        if pts:
            c = c[1:]
        pts += c
    line = to_ll(LineString(pts))
    return list(line.coords)


def write_gpx(net: Network, walk, maneuvers: pd.DataFrame, path, name):
    coords = track_lonlat(net, walk)
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<gpx version="1.1" creator="w2w-routing" xmlns="http://www.topografix.com/GPX/1/1">',
           f"<metadata><name>{html.escape(name)}</name></metadata>"]
    s, e = coords[0], coords[-1]
    out.append(f'<wpt lat="{s[1]:.7f}" lon="{s[0]:.7f}"><name>START</name></wpt>')
    out.append(f'<wpt lat="{e[1]:.7f}" lon="{e[0]:.7f}"><name>FINISH</name></wpt>')
    for r in maneuvers[maneuvers.action.str.contains("U-turn")].itertuples():
        out.append(f'<wpt lat="{r.lat:.7f}" lon="{r.lon:.7f}"><name>U{r.step}</name>'
                   f"<desc>{html.escape(r.instruction)}</desc></wpt>")
    # route element: maneuver points in order (for devices that use rte)
    out.append(f"<rte><name>{html.escape(name)} maneuvers</name>")
    for r in maneuvers.itertuples():
        out.append(f'<rtept lat="{r.lat:.7f}" lon="{r.lon:.7f}"><name>{r.step}</name>'
                   f"<desc>{html.escape(r.instruction)}</desc></rtept>")
    out.append("</rte>")
    out.append(f"<trk><name>{html.escape(name)}</name><trkseg>")
    for lon, lat in coords:
        out.append(f'<trkpt lat="{lat:.7f}" lon="{lon:.7f}"/>')
    out.append("</trkseg></trk></gpx>")
    open(path, "w", encoding="utf-8").write("\n".join(out))
    return coords


def maneuver_list(net: Network, walk, in_area_lookup=None) -> pd.DataFrame:
    arcs = net.arcs
    segs = net.segments
    rows = []
    passes = {}
    cum_m = cum_s = 0.0
    leg = None

    def flush():
        if leg is not None:
            rows.append(leg)

    for i, ai in enumerate(walk):
        a = arcs[ai]
        label = road_label(net, a.seg)
        k = passes.get(a.seg, 0)
        passes[a.seg] = k + 1
        if i == 0:
            action = "Start"
        else:
            p = arcs[walk[i - 1]]
            if p.seg == a.seg and p.u == a.v:
                action = "U-turn"
            else:
                kind, _ = _turn_kind(p.bearing_end, a.bearing_start)
                action = {"straight": "Continue", "right": "Turn right", "sharp_right": "Sharp right",
                          "left": "Turn left", "sharp_left": "Sharp left"}[kind]
        new_leg = (leg is None or action != "Continue" or label != leg["road"])
        x, y = net.node_xy[a.u]
        lon, lat = to_ll(Point(x, y)).coords[0]
        if new_leg:
            flush()
            deg = net.node_deg.get(a.u, 0)
            if action == "Start":
                instr = f"Start on {label}"
            elif action == "U-turn":
                where = "at the dead end" if deg == 1 else "at the intersection"
                instr = f"Make a U-turn {where} and return on {label}"
            elif action == "Continue":
                p_hw = segs.at[arcs[walk[i - 1]].seg, "highway"]
                a_hw = segs.at[a.seg, "highway"]
                if p_hw in ("motorway", "trunk") and a_hw.endswith("_link"):
                    instr = f"Take the exit ({label})"
                elif p_hw.endswith("_link") and a_hw in ("motorway", "trunk"):
                    instr = f"Merge onto {label}"
                else:
                    instr = f"Continue onto {label}"
            else:
                instr = f"{action} onto {label}"
            leg = {"step": len(rows) + 1, "action": action, "road": label, "instruction": instr,
                   "lat": lat, "lon": lon, "leg_m": 0.0, "leg_min": 0.0, "start_km": cum_m / 1000,
                   "start_min": cum_s / 60, "repeat_m": 0.0, "outside_m": 0.0, "arcs": 0}
        leg["leg_m"] += a.length_m
        leg["leg_min"] += a.time_s / 60
        leg["arcs"] += 1
        if k >= 1:
            leg["repeat_m"] += a.length_m
        if not segs.at[a.seg, "in_area"]:
            leg["outside_m"] += a.length_m
        cum_m += a.length_m
        cum_s += a.time_s
    flush()
    x, y = net.node_xy[arcs[walk[-1]].v]
    lon, lat = to_ll(Point(x, y)).coords[0]
    rows.append({"step": len(rows) + 1, "action": "Finish", "road": "", "instruction": "Arrive at the finish",
                 "lat": lat, "lon": lon, "leg_m": 0.0, "leg_min": 0.0, "start_km": cum_m / 1000,
                 "start_min": cum_s / 60, "repeat_m": 0.0, "outside_m": 0.0, "arcs": 0})
    df = pd.DataFrame(rows)
    def note(r):
        parts = []
        if r.repeat_m > 0.5 * max(r.leg_m, 1):
            parts.append("repeat")
        if r.outside_m > 0.5 * max(r.leg_m, 1):
            parts.append("outside area")
        return ", ".join(parts)

    df["note"] = [note(r) for r in df.itertuples()]
    return df


def maneuver_html(df: pd.DataFrame, path, title, summary: dict):
    head = (f"<h1>{html.escape(title)}</h1><p><b>Start/finish:</b> {html.escape(summary.get('staging', ''))}<br>"
            f"<b>Route:</b> {summary['route_km']:.1f} km &middot; <b>estimated driving time</b> "
            f"{summary['estimated_driving_time_min']:.0f} min (incl. {summary['uturns']} U-turns at 5 min) "
            f"&middot; {len(df)} steps</p><p>Follow this list and the GPX track if the navigation app reroutes. "
            f"'repeat' marks roads already driven; 'outside area' marks connector driving outside the boundary.</p>")
    rows = "".join(
        f"<tr><td>{r.step}</td><td>{html.escape(r.instruction)}</td><td>{r.leg_m/1000:.2f}</td>"
        f"<td>{r.start_km:.2f}</td><td>{r.start_min:.0f}</td><td>{html.escape(r.note)}</td></tr>"
        for r in df.itertuples())
    doc = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>{html.escape(title)}</title>
<style>body{{font-family:Arial,sans-serif;margin:24px;font-size:12px}}table{{border-collapse:collapse;width:100%}}
td,th{{border:1px solid #bbb;padding:3px 6px;text-align:left}}th{{background:#eee}}tr:nth-child(even){{background:#f8f8f8}}
@media print{{h1{{font-size:16px}} tr{{page-break-inside:avoid}}}}</style></head><body>{head}
<table><thead><tr><th>#</th><th>Instruction</th><th>Leg km</th><th>At km</th><th>At min</th><th>Note</th></tr></thead>
<tbody>{rows}</tbody></table></body></html>"""
    open(path, "w", encoding="utf-8").write(doc)


def maneuver_md(df: pd.DataFrame, path, title):
    lines = [f"# {title}", "", "| # | Instruction | Leg km | At km | Note |", "|---:|---|---:|---:|---|"]
    for r in df.itertuples():
        lines.append(f"| {r.step} | {r.instruction} | {r.leg_m/1000:.2f} | {r.start_km:.2f} | {r.note} |")
    open(path, "w", encoding="utf-8").write("\n".join(lines))


# --------------------------------------------------------------------------
def _frame(ax, area_poly_m, water, net):
    if water is not None and not water.is_empty:
        gpd.GeoSeries([water], crs=C.CRS_M).plot(ax=ax, color="#cfe3f3", zorder=0)
    net.segments.plot(ax=ax, color="#dddddd", linewidth=0.5, zorder=1)
    gpd.GeoSeries([area_poly_m.exterior], crs=C.CRS_M).plot(ax=ax, color="black", linewidth=1.5,
                                                             linestyle="--", zorder=6)
    minx, miny, maxx, maxy = area_poly_m.buffer(250).bounds
    ax.set_xlim(minx, maxx)
    ax.set_ylim(miny, maxy)
    ax.set_aspect("equal")
    ax.set_xticks([])
    ax.set_yticks([])
    ax.set_xlabel("")
    ax.set_ylabel("")


def route_map(net: Network, walk, area_poly_m, water, path, title):
    fig, ax = plt.subplots(figsize=(11, 11))
    _frame(ax, area_poly_m, water, net)
    segsl, cols = [], []
    n = len(walk)
    for i, ai in enumerate(walk):
        segsl.append(arc_coords_m(net, ai))
        cols.append(i / max(n - 1, 1))
    lc = LineCollection(segsl, cmap="viridis", linewidths=2.2, zorder=3)
    lc.set_array(np.array(cols))
    ax.add_collection(lc)
    cb = fig.colorbar(lc, ax=ax, fraction=0.03, pad=0.01)
    cb.set_label("position in route (start -> finish)")
    for i in range(0, n, max(1, n // 60)):
        c = np.array(arc_coords_m(net, walk[i]))
        if len(c) >= 2:
            m = len(c) // 2
            p0, p1 = c[max(m - 1, 0)], c[m] if len(c) > 2 else c[1]
            ax.annotate("", xy=p1, xytext=p0, arrowprops=dict(arrowstyle="->", color="#c2185b", lw=1.2), zorder=5)
    ut = [net.arcs[walk[i]].u for i in range(1, n)
          if net.arcs[walk[i]].seg == net.arcs[walk[i - 1]].seg]
    if ut:
        xy = np.array([net.node_xy[u] for u in ut])
        ax.scatter(xy[:, 0], xy[:, 1], marker="o", s=40, facecolor="none", edgecolor="red", zorder=7,
                   label=f"U-turn ({len(ut)})")
    sx, sy = net.node_xy[net.arcs[walk[0]].u]
    ax.scatter([sx], [sy], marker="*", s=300, color="gold", edgecolor="black", zorder=8, label="start / finish")
    ax.legend(loc="lower left")
    ax.set_title(title)
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


def coverage_map(net: Network, passes: dict, area_poly_m, water, path, title, omitted=None, inv_area=None):
    fig, ax = plt.subplots(figsize=(11, 11))
    _frame(ax, area_poly_m, water, net)
    segs = net.segments
    req = segs[segs.in_area].copy()
    req["passes"] = [passes.get(s, 0) for s in req.index]
    if inv_area is not None and len(inv_area):
        inv_area[inv_area.status != "eligible"].plot(ax=ax, color="#bbbbbb", linewidth=0.8, linestyle=":", zorder=2)
    req[req.passes == 1].plot(ax=ax, color="#1b9e77", linewidth=2, zorder=3)
    req[req.passes == 2].plot(ax=ax, color="#7570b3", linewidth=2.2, zorder=3)
    req[req.passes >= 3].plot(ax=ax, color="#e7298a", linewidth=2.6, zorder=3)
    unc = req[req.passes == 0]
    if len(unc):
        unc.plot(ax=ax, color="#d95f02", linewidth=3.2, zorder=4)
    if omitted:
        om = segs.loc[[s for s in omitted if passes.get(s, 0) == 0]]
        if len(om):
            om.plot(ax=ax, color="#ff0000", linewidth=3.5, zorder=5)
    from matplotlib.lines import Line2D
    h = [Line2D([], [], color="#1b9e77", lw=2, label=f"covered once ({(req.passes==1).sum()})"),
         Line2D([], [], color="#7570b3", lw=2, label=f"2 passes ({(req.passes==2).sum()})"),
         Line2D([], [], color="#e7298a", lw=2, label=f"3+ passes ({(req.passes>=3).sum()})"),
         Line2D([], [], color="#d95f02", lw=3, label=f"not covered ({len(unc)})"),
         Line2D([], [], color="#bbbbbb", lw=1, ls=":", label="out of scope (service/private)")]
    ax.legend(handles=h, loc="lower left")
    ax.set_title(title)
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


def interactive_map(net: Network, walk, passes, area_poly_m, path, title):
    import folium
    c = to_ll(area_poly_m.centroid)
    m = folium.Map(location=[c.y, c.x], zoom_start=15 if area_poly_m.area < 3e6 else 14, tiles="OpenStreetMap")
    folium.GeoJson(json.loads(gpd.GeoSeries([area_poly_m], crs=C.CRS_M).to_crs(C.CRS_LL).to_json()),
                   name="boundary", style_function=lambda f: {"color": "black", "fill": False, "dashArray": "6"}).add_to(m)
    segs = net.segments
    req = segs[segs.in_area].copy()
    req["passes"] = [passes.get(s, 0) for s in req.index]
    req_ll = req.to_crs(C.CRS_LL)[["seg_id", "name", "highway", "length_m", "passes", "geometry"]]
    color = lambda p: "#d95f02" if p == 0 else "#1b9e77" if p == 1 else "#7570b3" if p == 2 else "#e7298a"
    folium.GeoJson(json.loads(req_ll.to_json()), name="coverage",
                   style_function=lambda f: {"color": color(f["properties"]["passes"]), "weight": 4},
                   tooltip=folium.GeoJsonTooltip(fields=["seg_id", "name", "highway", "passes"])).add_to(m)
    coords = track_lonlat(net, walk)
    folium.PolyLine([(la, lo) for lo, la in coords], color="#3388ff", weight=2, opacity=0.7,
                    name="route track").add_to(m)
    s = coords[0]
    folium.Marker([s[1], s[0]], tooltip="start / finish", icon=folium.Icon(color="green")).add_to(m)
    folium.LayerControl().add_to(m)
    m.get_root().html.add_child(folium.Element(f"<h4 style='position:absolute;z-index:999;left:60px;top:5px;"
                                               f"background:white;padding:4px'>{html.escape(title)}</h4>"))
    m.save(path)


def gpx_length_km(coords):
    lons = [c[0] for c in coords]
    lats = [c[1] for c in coords]
    return GEOD.line_length(lons, lats) / 1000
