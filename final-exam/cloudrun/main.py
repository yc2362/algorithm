import hmac
import os
from heapq import heappop, heappush
from math import ceil, dist, inf
from time import perf_counter

from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, StrictStr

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


# 좌표는 가상 도시의 미터 단위 평면 좌표다. 지도와 그래프가 같은 ID를 사용한다.
PLACES = {
    "A": ("서원대", 90, 98), "B": ("시립도서관", 325, 82),
    "C": ("미술관", 590, 105), "D": ("해솔역", 820, 82),
    "E": ("서문시장", 115, 304), "F": ("시청", 328, 286),
    "G": ("중앙공원", 555, 328), "H": ("버스터미널", 805, 295),
    "I": ("체육관", 85, 520), "J": ("별빛광장", 300, 535),
    "K": ("과학관", 608, 510), "L": ("호수병원", 812, 525),
}
STREETS = [
    ("AB", "대학로", [(186, 98)]), ("BC", "북단교", [(402, 82), (515, 105)]),
    ("CD", "역전로", [(720, 105)]), ("EF", "시장길", [(230, 304)]),
    ("FG", "중앙교", [(385, 328)]), ("GH", "공원로", [(708, 328)]),
    ("IJ", "체육로", [(170, 535)]), ("JK", "별빛교", [(390, 535), (515, 510)]),
    ("KL", "호수로", [(720, 510)]), ("AE", "서원로", [(90, 205)]),
    ("BF", "시청로", [(328, 173)]), ("CG", "문화로", [(555, 192)]),
    ("DH", "해솔로", [(820, 202)]), ("EI", "서문로", [(115, 400)]),
    ("FJ", "광장길", [(300, 386)]), ("GK", "과학로", [(608, 405)]),
    ("HL", "호숫길", [(805, 412)]), ("BE", "책방길", [(240, 210)]),
    ("HK", "새봄길", [(702, 380)]),
]


def make_network():
    nodes = [{"id": key, "name": name, "x": x, "y": y}
             for key, (name, x, y) in PLACES.items()]
    roads = []
    for key, name, bends in STREETS:
        a, b = key
        points = [PLACES[a][1:], *bends, PLACES[b][1:]]
        length = ceil(sum(dist(u, v) for u, v in zip(points, points[1:])))
        roads.append({"id": key, "name": name, "a": a, "b": b,
                      "distance": length, "points": points})
    return {"network_version": "haesol-1", "nodes": nodes, "roads": roads}


def build_graph(network):
    coords = {p["id"]: (p["x"], p["y"]) for p in network["nodes"]}
    graph = {key: [] for key in coords}
    ids = set()
    for road in network["roads"]:
        a, b, length = road["a"], road["b"], road["distance"]
        if (a not in coords or b not in coords or road["id"] in ids
                or length <= 0 or length < dist(coords[a], coords[b])):
            raise ValueError("Invalid road")
        ids.add(road["id"])
        graph[a].append((b, length, road["id"]))
        graph[b].append((a, length, road["id"]))
    return coords, graph


NETWORK = make_network()
COORDS, GRAPH = build_graph(NETWORK)


def astar(coords, graph, start, goal):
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
        rows = {v: {"g": g.get(v), "h": h[v], "parent": parent.get(v),
                    "f": g[v] + h[v] if v in g else None} for v in coords}
        steps.append({"current": current, "before": before, "open": ranking(),
                      "closed": closed.copy(), "checks": checks, "rows": rows})

    record(None, [], [])
    while heap:
        _, _, current, cost = heappop(heap)
        if current in done or cost != g[current]:
            continue
        before = ranking()
        waiting.remove(current)
        done.add(current)
        closed.append(current)
        checks = []
        # 직선거리 휴리스틱이 일관적이므로 목적지를 꺼낼 때 최단 거리가 확정된다.
        if current == goal:
            record(current, before, checks)
            break
        for neighbor, length, road in graph[current]:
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


class Search(BaseModel):
    network_version: StrictStr
    start_id: StrictStr
    goal_id: StrictStr


@app.get("/network", dependencies=[Depends(require_key)])
def get_network():
    return NETWORK


@app.post("/astar", dependencies=[Depends(require_key)])
def route(query: Search):
    if query.network_version != NETWORK["network_version"]:
        raise HTTPException(409, "Network changed")
    if query.start_id not in GRAPH or query.goal_id not in GRAPH:
        raise HTTPException(422, "Unknown place")
    return astar(COORDS, GRAPH, query.start_id, query.goal_id)


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8080))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=True)
