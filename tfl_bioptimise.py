import argparse
import cbor2
import csv
import logging
import math
import os
import re
import sys
import contextvars
from collections import defaultdict
from contextlib import contextmanager

import networkx as nx

# ------------------------------------------------------------
# CONFIG & LOGGING
# ------------------------------------------------------------

BOARDING_PENALTY_SECONDS = 180
STATION_ENTRY_EXIT_SECONDS = 180

indent_var = contextvars.ContextVar("indent", default=0)
logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
logger = logging.getLogger("tfl")

def log_info(msg, *args):
    prefix = "  " * indent_var.get()
    logger.info(prefix + msg, *args)

@contextmanager
def log_scope(msg, *args):
    log_info(msg, *args)
    token = indent_var.set(indent_var.get() + 1)
    try:
        yield
    finally:
        indent_var.reset(token)

# ------------------------------------------------------------
# HELPERS
# ------------------------------------------------------------

def haversine_m(lat1, lon1, lat2, lon2):
    if None in (lat1, lon1, lat2, lon2): return 1000
    r = 6371000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi, dlambda = math.radians(lat2-lat1), math.radians(lon2-lon1)
    a = (math.sin(dphi/2)**2 + math.cos(p1)*math.cos(p2)*math.sin(dlambda/2)**2)
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1-a))

def cleaned_name(name):
    name = re.sub(r"\s+(Underground|Rail|DLR|Tram|Station).*$", "", name)
    name = re.sub(r"\s*\([^)]*\)", "", name)
    return name.strip()

# ------------------------------------------------------------
# BUILD REACHABILITY GRAPH
# ------------------------------------------------------------

def add_walk_links(G, walk_radius_m=200.0, walk_speed_mps=1.35):
    DEG_PER_M = 1.0 / 111320.0
    cell = walk_radius_m * DEG_PER_M
    grid = defaultdict(list)
    nodes = []

    for idx, data in G.nodes(data=True):
        lat, lon = data.get("lat"), data.get("lon")
        if lat is None or lon is None: continue
        nodes.append((idx, lat, lon))
        grid[(int(lat / cell), int(lon / cell))].append((idx, lat, lon))

    added = 0
    for idx, lat, lon in nodes:
        gx, gy = int(lat / cell), int(lon / cell)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for o_idx, olat, olon in grid.get((gx + dx, gy + dy), []):
                    if o_idx <= idx: continue
                    dist = haversine_m(lat, lon, olat, olon)
                    if dist <= walk_radius_m:
                        sec = max(1, int(round(dist / walk_speed_mps))) + STATION_ENTRY_EXIT_SECONDS
                        if G.has_edge(idx, o_idx):
                            e = G[idx][o_idx]
                            if e.get("kind") == "walk" and sec < e["weight"]: e["weight"] = sec
                        else:
                            G.add_edge(idx, o_idx, weight=sec, kind="walk", mode="walking")
                            added += 1
    log_info("added %d walking links", added)

def build_reachability_graph(payload, walk_radius_m=200.0, walk_speed_mps=1.35):
    G = nx.DiGraph()
    station_by_index = {s["index"]: s for s in payload["stations"].values()}

    for idx, s in station_by_index.items():
        G.add_node(("street", idx), lat=s.get("lat"), lon=s.get("lon"), name=s.get("name"), kind="street")
        for line in s.get("lines", []):
            on = ("on", idx, line)
            G.add_node(on, lat=s.get("lat"), lon=s.get("lon"), name=s.get("name"), kind="onboard", line=line)
            G.add_edge(on, ("street", idx), weight=0, kind="alight", mode="alight", line=line)
            G.add_edge(("street", idx), on, weight=BOARDING_PENALTY_SECONDS, kind="board", mode="board", line=line)

    for e in payload["edges"]:
        u, v, line, travel = e["u"], e["v"], e.get("line"), e.get("travel_seconds", 0)
        a, b = ("on", u, line), ("on", v, line)
        if a in G and b in G:
            G.add_edge(a, b, weight=travel, kind="ride", mode=e.get("mode"), line=line)
            G.add_edge(b, a, weight=travel, kind="ride", mode=e.get("mode"), line=line)

    street_graph = nx.Graph()
    for idx, s in station_by_index.items():
        street_graph.add_node(idx, lat=s.get("lat"), lon=s.get("lon"), name=s.get("name"))
    
    with log_scope("building walk links"):
        add_walk_links(street_graph, walk_radius_m=walk_radius_m, walk_speed_mps=walk_speed_mps)

    for u, v, data in street_graph.edges(data=True):
        G.add_edge(("street", u), ("street", v), **data)
        G.add_edge(("street", v), ("street", u), **data)

    return G, station_by_index

def build_route(path, G, station_by_index):
    def label(idx):
        s = station_by_index.get(idx, {})
        sid = s.get("id", "")
        name = cleaned_name(s.get("name", ""))
        if name:
            return f"{sid}[{name}]"
        return sid or "?"

    legs = []
    current_leg = None
    for a, b in zip(path[:-1], path[1:]):
        edge = G[a][b]
        kind = edge.get("kind")
        if kind == "walk":
            if current_leg:
                legs.append(current_leg)
                current_leg = None
            legs.append({"type": "walk", "time": int(edge.get("weight", 0))})
        elif kind == "board":
            if current_leg:
                legs.append(current_leg)
            line = edge.get("line")
            start_label = label(a[1])
            current_leg = {"type": "ride", "line": line, "time": 0, "start": start_label, "end": None}
        elif kind == "ride":
            if current_leg and current_leg.get("line") == edge.get("line"):
                current_leg["time"] += int(edge.get("weight", 0))
        elif kind == "alight":
            if current_leg:
                current_leg["end"] = label(b[1])
                legs.append(current_leg)
                current_leg = None
    if current_leg:
        legs.append(current_leg)
    
    route_parts = []
    for leg in legs:
        if leg["type"] == "walk":
            route_parts.append(f"walk({leg['time']}s)")
        elif leg["type"] == "ride":
            route_parts.append(f"ride:{leg['line']}:{leg['start']}->{leg['end']}({leg['time']}s)")
    return ";".join(route_parts)

# ------------------------------------------------------------
# CLI COMMANDS
# ------------------------------------------------------------

def bioptimise_cmd(args):
    with log_scope("loading network from %s", args.input):
        payload = cbor2.load(open(args.input, "rb"))
        G, station_by_index = build_reachability_graph(payload)

    # Parse A
    if "," in args.a:
        lat, lon = [float(x.strip()) for x in args.a.split(",")]
        a_idx = max(s["index"] for s in payload["stations"].values()) + 1
        
        G.add_node(("street", a_idx), lat=lat, lon=lon, name="Dropped Pin A", kind="street")
        
        found_nearby = False
        with log_scope("linking dropped pin A to stations within 800m"):
            for idx, s in station_by_index.items():
                if s.get("lat") is None or s.get("lon") is None: continue
                dist = haversine_m(lat, lon, s["lat"], s["lon"])
                if dist <= 800.0:  # Generous radius for coordinates
                    t = int(dist / 1.35) + STATION_ENTRY_EXIT_SECONDS
                    G.add_edge(("street", a_idx), ("street", idx), weight=t, kind="walk", mode="walking")
                    found_nearby = True
                    
        if not found_nearby:
            log_info("No stations found within 800m of A: %s,%s.", lat, lon)
            return
            
        a_node = ("street", a_idx)
    else:
        a_name = cleaned_name(args.a).lower()
        idx = next((s["index"] for s in payload["stations"].values() if cleaned_name(s["name"]).lower() == a_name), None)
        if idx is None:
            log_info("Station A '%s' not found.", args.a)
            return
        a_node = ("street", idx)

    # Parse B
    if "," in args.b:
        lat, lon = [float(x.strip()) for x in args.b.split(",")]
        b_idx = max(s["index"] for s in payload["stations"].values()) + 1
        if "," in args.a: b_idx += 1  # Increment if A was also a coordinate
        
        G.add_node(("street", b_idx), lat=lat, lon=lon, name="Dropped Pin B", kind="street")
        
        found_nearby = False
        with log_scope("linking dropped pin B to stations within 800m"):
            for idx, s in station_by_index.items():
                if s.get("lat") is None or s.get("lon") is None: continue
                dist = haversine_m(lat, lon, s["lat"], s["lon"])
                if dist <= 800.0:  # Generous radius for coordinates
                    t = int(dist / 1.35) + STATION_ENTRY_EXIT_SECONDS
                    G.add_edge(("street", b_idx), ("street", idx), weight=t, kind="walk", mode="walking")
                    found_nearby = True
                    
        if not found_nearby:
            log_info("No stations found within 800m of B: %s,%s.", lat, lon)
            return
            
        b_node = ("street", b_idx)
    else:
        b_name = cleaned_name(args.b).lower()
        idx = next((s["index"] for s in payload["stations"].values() if cleaned_name(s["name"]).lower() == b_name), None)
        if idx is None:
            log_info("Station B '%s' not found.", args.b)
            return
        b_node = ("street", idx)

    with log_scope("calculating shortest paths from A"):
        lengths_a, paths_a = nx.single_source_dijkstra(G, a_node)
    
    with log_scope("calculating shortest paths from B"):
        lengths_b, paths_b = nx.single_source_dijkstra(G, b_node)
    
    results = []
    for idx, s in station_by_index.items():
        node = ("street", idx)
        if node not in lengths_a or node not in lengths_b: continue
        time_a = lengths_a[node]
        time_b = lengths_b[node]
        
        # build route_a
        path_a = paths_a.get(node, [])
        route_a = build_route(path_a, G, station_by_index)
        
        # build route_b
        path_b = paths_b.get(node, [])
        route_b = build_route(path_b, G, station_by_index)
        
        total = time_a + time_b
        avg = total / 2
        if args.objective == "total":
            objective = total
        elif args.objective == "avg":
            objective = avg
        else:
            objective = max(time_a, time_b)
        
        results.append({
            "name": s["name"],
            "lat": s["lat"],
            "lon": s["lon"],
            "time_a": int(time_a),
            "time_b": int(time_b),
            "total_seconds": int(total),
            "avg_seconds": int(avg),
            "objective": round(objective, 1),
            "route_a": route_a,
            "route_b": route_b
        })

    if not results:
        log_info("No common reachable stations found.")
        return

    results.sort(key=lambda x: x["objective"])

    with open(args.output, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["name", "lat", "lon", "time_a", "time_b", "total_seconds", "avg_seconds", "objective", "route_a", "route_b"])
        writer.writeheader()
        writer.writerows(results)
    
    log_info("wrote %d optimal meeting points to %s", len(results), args.output)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("-a", "--a", required=True, help="Starting point A: station name or lat,lon")
    parser.add_argument("-b", "--b", required=True, help="Starting point B: station name or lat,lon")
    parser.add_argument("--input", default="tfl.cbor", help="Input CBOR file")
    parser.add_argument(
        "--objective",
        choices=["total", "avg", "minimax"],
        default="minimax",
        help="Objective: total (sum), avg (mean), or minimax (minimize max(time A, time B))",
    )
    parser.add_argument("--output", default="tfl_bioptimise.csv", help="Output CSV file")
    
    args = parser.parse_args()
    bioptimise_cmd(args)

if __name__ == "__main__":
    main()