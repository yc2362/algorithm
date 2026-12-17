import hmac
import os
import json
from itertools import product
from pathlib import Path
from heapq import heappop, heappush
from math import ceil, dist, inf
from time import perf_counter

from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field, StrictStr

app = FastAPI(title="A* Navigation")


def require_key(request: Request):
    secret = os.environ.get("RELAY_API_KEY", "").encode()
    if len(secret) < 32:
        raise HTTPException(503, "Relay configuration unavailable")
    if not hmac.compare_digest(request.headers.get("X-API-Key", "").encode(), secret):
        raise HTTPException(403, "Forbidden")


@app.get("/", dependencies=[Depends(require_key)])
def read_root():
    return {
        "status": "ok",
        "message": "Connection successful!",
        "service": "final-exam"
    }

@app.get("/health")
def health_check():
    return {"status": "healthy"}


# OpenStreetMap의 경위도를 종로 일대의 미터 단위 평면 좌표로 한 번만 변환한다.
def project(point):
    lon, lat = point
    return (round((lon - 126.974) * 88100 + 120, 1),
            round((37.577 - lat) * 111200 + 128, 1))


def make_network():
    source = Path(__file__).with_name("seoul.geojson")
    features = json.loads(source.read_text(encoding="utf-8"))["features"]
    nodes, roads, layers = [], [], {}
    for feature in features:
        props = feature["properties"]
        geometry = feature["geometry"]
        coords = geometry["coordinates"]
        if geometry["type"] == "Point":
            x, y = project(coords)
            nodes.append({"id": props["id"], "name": props["name"], "x": x, "y": y})
        elif geometry["type"] == "LineString":
            points = list(map(project, coords))
            length = ceil(sum(dist(u, v) for u, v in zip(points, points[1:])))
            a, b = props["id"]
            roads.append({**props, "a": a, "b": b, "distance": length, "points": points})
        else:
            # 건물 외곽선, 공원, 하천, 주변 도로도 탐색 구간과 동일한 투영을 쓴다.
            layer = props["layer"]
            layers[layer] = "".join(
                "M" + " ".join(f"{round(x)},{round(y)}" for x, y in map(project, line))
                for line in coords
            )
    return {"network_version": "jongno-1", "nodes": nodes, "roads": roads, "layers": layers}


def build_graph(network):
    coords = {p["id"]: (p["x"], p["y"]) for p in network["nodes"]}
    graph = {key: [] for key in coords}
    ids = set()
    for road in network["roads"]:
        a, b, length = road["a"], road["b"], road["distance"]
        if (a not in coords or b not in coords or road["id"] in ids
                or length <= 0 or length < dist(coords[a], coords[b])
                or road["points"][0] != coords[a] or road["points"][-1] != coords[b]):
            raise ValueError("Invalid road")
        ids.add(road["id"])
        graph[a].append((b, length, road["id"]))
        graph[b].append((a, length, road["id"]))
    return coords, graph


NETWORK = make_network()
COORDS, GRAPH = build_graph(NETWORK)


def astar(coords, graph, start, goal, blocked=frozenset(), trace=True):
    started = perf_counter()
    h = {v: dist(point, coords[goal]) for v, point in coords.items()}
    g = {start: 0}
    parent = {}
    via = {}
    closed = []
    done = set()
    waiting = {start}
    heap = [(h[start], h[start], start, 0)]
    steps = []

    def ranking():
        return sorted(waiting, key=lambda v: (g[v] + h[v], h[v], v))

    # 각 단계는 독립된 스냅샷으로 저장해 역재생 시에도 비용과 부모가 일치한다.
    def record(current, before, checks):
        if not trace:
            return
        rows = {v: {"g": g.get(v), "h": h[v], "parent": parent.get(v),
                    "f": g[v] + h[v] if v in g else None} for v in coords}
        steps.append({"current": current, "before": before, "open": ranking(),
                      "closed": closed.copy(), "checks": checks, "rows": rows})

    record(None, [], [])
    while heap:
        _, _, current, cost = heappop(heap)
        if current in done or cost != g[current]:
            continue
        before = ranking() if trace else []
        waiting.remove(current)
        done.add(current)
        closed.append(current)
        checks = []
        # 직선거리 휴리스틱이 일관적이므로 목적지를 꺼낼 때 최단 거리가 확정된다.
        if current == goal:
            record(current, before, checks)
            break
        for neighbor, length, road in graph[current]:
            if road in blocked:
                continue
            candidate = cost + length
            improved = candidate < g.get(neighbor, inf)
            checks.append({"node": neighbor, "road": road, "old": g.get(neighbor),
                           "previous_parent": parent.get(neighbor),
                           "candidate": candidate, "updated": improved})
            if improved:
                g[neighbor] = candidate
                parent[neighbor] = current
                via[neighbor] = road
                waiting.add(neighbor)
                heappush(heap, (candidate + h[neighbor], h[neighbor], neighbor, candidate))
        record(current, before, checks)

    path, roads = [], []
    if goal in done:
        node = goal
        path.append(node)
        while node != start:
            roads.append(via[node])
            node = parent[node]
            path.append(node)
    return {"found": bool(path), "path": path[::-1], "road_ids": roads[::-1],
            "total_distance_m": g.get(goal), "expanded_count": len(closed),
            "elapsed_ms": round((perf_counter() - started) * 1000, 4), "steps": steps}


ROAD_IDS = {road["id"] for road in NETWORK["roads"]}


def search_routes(start, goal, blocked):
    # 앞선 경로마다 한 구간씩 제외해 우회로를 찾고 중복되는 경로를 제거한다.
    def run(exclusions, record=True):
        route = astar(COORDS, GRAPH, start, goal, blocked | exclusions, record)
        route["excluded"] = sorted(exclusions)
        return route

    best = run(set())
    others = []
    routes = [best]
    if best["road_ids"]:
        for _ in range(2):
            candidates = {}
            for edges in product(*(item["road_ids"] for item in routes)):
                exclusions = set(edges)
                trial = run(exclusions, False)
                if trial["found"]:
                    key = tuple(trial["road_ids"])
                    candidates[key] = trial
            if not candidates:
                break

            # 비슷한 길이일 때 앞선 경로와 공통 구간이 적은 길을 우선한다.
            def score(item):
                shared = max(len(set(item["road_ids"]) & set(r["road_ids"])) for r in routes)
                return (item["total_distance_m"] + shared * 90, item["total_distance_m"])

            choice = min(candidates.values(), key=score)
            routes.append(run(set(choice["excluded"])))
        others = sorted(routes[1:], key=lambda r: r["total_distance_m"])
    return {**best, "alternatives": others}


class Search(BaseModel):
    network_version: StrictStr
    start_id: StrictStr
    goal_id: StrictStr
    blocked: set[StrictStr] = Field(default_factory=set)


@app.get("/network", dependencies=[Depends(require_key)])
def get_network():
    return NETWORK


@app.post("/astar", dependencies=[Depends(require_key)])
def route(query: Search):
    if query.network_version != NETWORK["network_version"]:
        raise HTTPException(409, "Network changed")
    if query.start_id not in GRAPH or query.goal_id not in GRAPH:
        raise HTTPException(422, "Unknown place")
    if not query.blocked <= ROAD_IDS:
        raise HTTPException(422, "Unknown road")
    return search_routes(query.start_id, query.goal_id, query.blocked)


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8080))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=True)
