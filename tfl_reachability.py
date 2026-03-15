import argparse
import cbor2
import csv
import logging
import math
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

def reachability_cmd(args):
    with log_scope("loading network from %s", args.input):
        payload = cbor2.load(open(args.input, "rb"))
        G, station_by_index = build_reachability_graph(payload)

    # Coords vs Name lookup
    if "," in args.from_:
        lat, lon = [float(x.strip()) for x in args.from_.split(",")]
        origin_idx = max(s["index"] for s in payload["stations"].values()) + 1
        
        G.add_node(("street", origin_idx), lat=lat, lon=lon, name="Dropped Pin", kind="street")
        
        found_nearby = False
        with log_scope("linking dropped pin to stations within 800m"):
            for idx, s in station_by_index.items():
                if s.get("lat") is None or s.get("lon") is None: continue
                dist = haversine_m(lat, lon, s["lat"], s["lon"])
                if dist <= 800.0:  # Generous radius for coordinates
                    t = int(dist / 1.35) + STATION_ENTRY_EXIT_SECONDS
                    G.add_edge(("street", origin_idx), ("street", idx), weight=t, kind="walk", mode="walking")
                    found_nearby = True
                    
        if not found_nearby:
            log_info("No stations found within 800m of %s,%s.", lat, lon)
            return
            
        origin_node = ("street", origin_idx)
    else:
        origin_name = cleaned_name(args.from_).lower()
        idx = next((s["index"] for s in payload["stations"].values() if cleaned_name(s["name"]).lower() == origin_name), None)
        if idx is None:
            log_info("Station '%s' not found.", args.from_)
            return
        origin_node = ("street", idx)

    with log_scope("calculating shortest paths via dijkstra"):
        lengths, paths = nx.single_source_dijkstra(G, origin_node)
    
    results = []
    for node, seconds in lengths.items():
        if node[0] != "street" or node == origin_node: continue
        s = station_by_index[node[1]]
        path = paths.get(node, [])
        route = build_route(path, G, station_by_index)

        results.append({
            "name": s["name"],
            "lat": s["lat"],
            "lon": s["lon"],
            "seconds": int(seconds),
            "minutes": round(seconds / 60, 1),
            "route": route
        })

    results.sort(key=lambda x: x["seconds"])
    
    with open(args.output, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["name", "lat", "lon", "seconds", "minutes", "route"])
        writer.writeheader()
        writer.writerows(results)
    
    log_info("wrote %d reachable stations to %s", len(results), args.output)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--from", dest="from_", required=True, help="Starting point: station name or lat,lon")
    parser.add_argument("--input", default="tfl.cbor", help="Input CBOR file")
    parser.add_argument("--output", default="tfl_reachability.csv", help="Output CSV file")
    
    args = parser.parse_args()
    reachability_cmd(args)

if __name__ == "__main__":
    main()