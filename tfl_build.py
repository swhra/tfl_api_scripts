import argparse
import cbor2
import hashlib
import json
import logging
import math
import os
import re
import sys
import time
import contextvars
from contextlib import contextmanager
from collections import defaultdict

import requests

# ------------------------------------------------------------
# CONFIG & LOGGING
# ------------------------------------------------------------

APP_KEY = "xxx"
BASE = "https://api.tfl.gov.uk"
CACHE_DIR = "/tmp/tflcache"
os.makedirs(CACHE_DIR, exist_ok=True)

MODES = ["tube", "dlr", "elizabeth-line", "overground", "tram", "bus"]

# Average speeds (m/s) for Haversine distance fallbacks
ESTIMATED_MPS_BY_MODE = {
    "tube": 15.0,           
    "elizabeth-line": 26.0, 
    "overground": 14.0,
    "dlr": 12.0,
    "tram": 10.0,
    "bus": 4.5,             
    "default": 10.0
}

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

session = requests.Session()

# ------------------------------------------------------------
# API & HELPERS
# ------------------------------------------------------------

def api(path, params=None, ttl=604800):
    if params is None: params = {}
    params = dict(params)
    params["app_key"] = APP_KEY
    url = path if path.startswith("http") else BASE + path
    key_material = url + "?" + json.dumps(params, sort_keys=True)
    key = hashlib.sha1(key_material.encode()).hexdigest()
    cache_path = os.path.join(CACHE_DIR, key)

    if os.path.exists(cache_path) and (time.time() - os.path.getmtime(cache_path)) < ttl:
        try: return json.load(open(cache_path))
        except: pass

    try:
        r = session.get(url, params=params, timeout=20)
        if r.status_code != 200: return None
        data = r.json()
        with open(cache_path, "w") as f: json.dump(data, f)
        return data
    except: return None

def canonical_stop_id(raw_id, raw_stop=None):
    if raw_stop and raw_stop.get("hubNaptanCode"): return raw_stop["hubNaptanCode"]
    if raw_stop and raw_stop.get("topMostParentId"): return raw_stop["topMostParentId"]
    # Truncate Tube platform IDs, keep Rail (910G) and Bus (490G) intact
    if raw_id.startswith("940GZZ"): return raw_id[:11]
    return raw_id

def haversine_m(lat1, lon1, lat2, lon2):
    if None in (lat1, lon1, lat2, lon2): return 1000
    r = 6371000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi, dlambda = math.radians(lat2-lat1), math.radians(lon2-lon1)
    a = (math.sin(dphi/2)**2 + math.cos(p1)*math.cos(p2)*math.sin(dlambda/2)**2)
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1-a))

# ------------------------------------------------------------
# CORE PIPELINE
# ------------------------------------------------------------

def fetch_lines():
    lines = []
    seen = set()
    with log_scope("discovering lines for modes: %s", MODES):
        for mode in MODES:
            data = api(f"/Line/Mode/{mode}")
            if not data: continue
            for line in data:
                lid = line["id"]
                if lid not in seen and lid != "cable-car":
                    seen.add(lid)
                    lines.append({"id": lid, "name": line.get("name", lid), "mode": mode})
        log_info("found %d unique lines", len(lines))
    return lines

def fetch_sequences(lines):
    stations = {}
    edges = []
    line_pivots = {} 
    
    with log_scope("mapping line sequences"):
        for line in lines:
            lid, mode = line["id"], line["mode"]
            data = api(f"/Line/{lid}/Route/Sequence/all")
            if not data: continue

            # 1. Map Stations and find Timetable Pivots
            raw_stations = data.get("stations", [])
            for s in raw_stations:
                raw_id = s["id"]
                sid = canonical_stop_id(raw_id, s)
                
                # Pick a stable Pivot ID
                if lid not in line_pivots and "HUB" not in raw_id and not raw_id.startswith("9100"):
                    if mode == "tube" and raw_id.startswith("940GZZ"):
                        line_pivots[lid] = raw_id
                    elif mode not in ["tube", "elizabeth"]:
                        line_pivots[lid] = raw_id

                st = stations.setdefault(sid, {"id": sid, "name": s.get("name") or s.get("commonName"),
                                                "lat": s.get("lat"), "lon": s.get("lon"),
                                                "lines": set(), "modes": set()})
                st["lines"].add(lid); st["modes"].add(mode)

            # 2. Map Sequence Edges
            for seq in data.get("stopPointSequences", []):
                stops = seq.get("stopPoint", [])
                for a, b in zip(stops, stops[1:]):
                    u, v = canonical_stop_id(a["id"], a), canonical_stop_id(b["id"], b)
                    if u == v: continue
                    
                    # Prevent KeyError by lazily injecting virtual waypoints
                    for raw_node, sid in [(a, u), (b, v)]:
                        if sid not in stations:
                            stations[sid] = {"id": sid, "name": raw_node.get("name") or sid,
                                                "lat": raw_node.get("lat"), "lon": raw_node.get("lon"),
                                                "lines": {lid}, "modes": {mode}}
                        else:
                            stations[sid]["lines"].add(lid); stations[sid]["modes"].add(mode)

                    # Initial timing: Geographical speed limit + 40s Dwell Time penalty
                    dist = haversine_m(stations[u]["lat"], stations[u]["lon"], stations[v]["lat"], stations[v]["lon"])
                    sec = max(60, int(dist / ESTIMATED_MPS_BY_MODE.get(mode, 10.0)) + 40)
                    edges.append({"u": u, "v": v, "line": lid, "mode": mode, "seconds": sec, "travel_seconds": sec, "resolved": False})
    
    log_info("mapped %d total stations", len(stations))
    return stations, edges, line_pivots

def apply_timetable_intervals(lines, edges, line_pivots):
    edge_lookup = defaultdict(list)
    for e in edges: edge_lookup[(e["line"], e["u"], e["v"])].append(e)

    # 1. PRIMARY: Legacy Timetable API
    with log_scope("Phase 1: Timetable API (Tube/DLR)"):
        for line in lines:
            lid = line["id"]
            if line["mode"] == "bus": continue 
            
            # Strict Override: Paddington Rail is the ONLY reliable pivot for Elizabeth Line
            pivot = "910GPADTLL" if lid == "elizabeth" else line_pivots.get(lid)
            if not pivot: continue
            
            with log_scope("scanning %s via pivot %s", lid, pivot):
                root = api(f"/Line/{lid}/Timetable/{pivot}")
                if not root: continue

                scenarios = []
                if "disambiguation" in root:
                    for opt in root["disambiguation"].get("disambiguationOptions", []):
                        scenarios.append(api(opt["uri"]))
                else: scenarios.append(root)

                matches = 0
                for sn in scenarios:
                    if not sn or "timetable" not in sn: continue
                    for route in sn["timetable"].get("routes", []):
                        for group in route.get("stationIntervals", []):
                            ints = group.get("intervals", [])
                            for i in range(len(ints)-1):
                                u, v = canonical_stop_id(ints[i]["stopId"]), canonical_stop_id(ints[i+1]["stopId"])
                                dur = (float(ints[i+1]["timeToArrival"]) - float(ints[i]["timeToArrival"])) * 60
                                if dur <= 0: continue
                                
                                found = False
                                for e in edge_lookup.get((lid, u, v), []) + edge_lookup.get((lid, v, u), []):
                                    if e.get("travel_seconds") != dur:
                                        e["travel_seconds"] = dur; e["seconds"] = dur; e["resolved"] = True
                                        found = True
                                
                                # Fuzzy Prefix Match (Handle 910G vs 940G NaPTAN mismatches)
                                if not found:
                                    u_p, v_p = u[:11], v[:11]
                                    for (l, u_e, v_e), lst in edge_lookup.items():
                                        if l == lid and ((u_e[:11] == u_p and v_e[:11] == v_p) or (u_e[:11] == v_p and v_e[:11] == u_p)):
                                            for e in lst: 
                                                if e.get("travel_seconds") != dur:
                                                    e["travel_seconds"] = dur; e["seconds"] = dur; e["resolved"] = True
                                                    found = True
                                if found: matches += 1
                if matches > 0: log_info("updated %d edges", matches)

    # 2. SECONDARY: Journey Planner API Fallback 
    rail_modes = ["elizabeth-line", "overground", "dlr", "tram"]
    unresolved = [e for e in edges if not e["resolved"] and e["mode"] in rail_modes]
    
    if unresolved:
        with log_scope("Phase 2: Journey Planner Fallback (Overground/Tram)"):
            log_info("fetching exact timings for %d unresolved rail edges...", len(unresolved))
            jp_matches = 0
            for e in unresolved:
                if e["resolved"]: continue 
                
                u, v, lid = e["u"], e["v"], e["line"]
                jp = api(f"/Journey/JourneyResults/{u}/to/{v}", {"mode": e["mode"]})
                
                if jp and "journeys" in jp and jp["journeys"]:
                    durations = [j.get("duration") for j in jp["journeys"] if j.get("duration")]
                    if durations:
                        dur = min(durations)
                        for target in edge_lookup.get((lid, u, v), []) + edge_lookup.get((lid, v, u), []):
                            target["travel_seconds"] = dur * 60
                            target["seconds"] = dur * 60
                            target["resolved"] = True
                            jp_matches += 1
            log_info("updated %d edges via Journey Planner", jp_matches)



# ------------------------------------------------------------
# CLI COMMANDS
# ------------------------------------------------------------

def build_cmd(args):
    lines = fetch_lines()
    stations, edges, line_pivots = fetch_sequences(lines)
    apply_timetable_intervals(lines, edges, line_pivots)
    
    with log_scope("writing network to %s", args.output):
        idx_map = {sid: i for i, sid in enumerate(sorted(stations.keys()))}
        s_out = {sid: {**s, "index": idx_map[sid], "lines": list(s["lines"]), "modes": list(s["modes"])} 
                 for sid, s in stations.items()}
        e_out = []
        for e in edges:
            clean_e = {k: v for k, v in e.items() if k != "resolved"}
            clean_e["u"] = idx_map[e["u"]]
            clean_e["v"] = idx_map[e["v"]]
            e_out.append(clean_e)

        with open(args.output, "wb") as f: cbor2.dump({"stations": s_out, "edges": e_out}, f)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="tfl.cbor")
    args = parser.parse_args()
    build_cmd(args)

if __name__ == "__main__":
    main()
