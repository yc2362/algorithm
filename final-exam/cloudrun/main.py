import hmac
import os

from collections import deque
from time import perf_counter_ns
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

app = FastAPI(title="Maze Lab")
Cell = Annotated[int, Field(strict=True, ge=0, le=1)]
Index = Annotated[int, Field(strict=True, ge=0, le=30)]
Point = tuple[Index, Index]
Row = Annotated[list[Cell], Field(min_length=5, max_length=31)]
DIRECTIONS = ((0, 1), (1, 0), (0, -1), (-1, 0))


class Maze(BaseModel):
    model_config = ConfigDict(extra="forbid")
    grid: list[Row] = Field(min_length=5, max_length=31)
    start: Point
    goal: Point

    def open(self, p: Point):
        r, c = p
        return (0 <= r < len(self.grid) and 0 <= c < len(self.grid[0])
                and self.grid[r][c] == 0)

    @model_validator(mode="after")
    def validate_maze(self):
        if any(len(row) != len(self.grid[0]) for row in self.grid):
            raise ValueError("행 길이가 서로 다릅니다.")
        if self.start == self.goal or not all(map(self.open, (self.start, self.goal))):
            raise ValueError("출발점과 출구를 서로 다른 통로에 놓으세요.")
        return self

    def neighbors(self, p: Point):
        for dr, dc in DIRECTIONS:
            q = (p[0] + dr, p[1] + dc)
            if self.open(q):
                yield q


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


def search(maze: Maze, *, depth_first: bool):
    started = perf_counter_ns()
    parent = {maze.start: None}
    steps = []
    visited = 0
    found = False

    def elapsed():
        return round((perf_counter_ns() - started) / 1_000_000, 6)

    def record(action, current, added):
        # 큐에서는 current가 새 칸들의 부모, 스택에서는 직전 top이 부모다.
        # 변화량만 보내므로 긴 경로를 매 단계 복사할 필요가 없다.
        steps.append(dict(action=action, current=current, added=added,
                          visited_count=visited, elapsed_ms=elapsed()))

    if depth_first:
        # 각 프레임의 이터레이터가 되돌아온 뒤 검사할 방향을 기억한다.
        stack = []

        def enter(p):
            nonlocal visited
            stack.append((p, maze.neighbors(p)))
            visited += 1
            record("enter", p, [p])

        enter(maze.start)
        while stack:
            p, neighbors = stack[-1]
            if p == maze.goal:
                found = True
                break
            q = next((n for n in neighbors if n not in parent), None)
            if q is not None:
                parent[q] = p
                enter(q)
            else:
                stack.pop()
                record("backtrack", stack[-1][0] if stack else None, [])
    else:
        queue = deque([maze.start])
        while queue:
            p = queue.popleft()
            visited += 1
            added = []
            found = p == maze.goal
            if not found:
                for q in maze.neighbors(p):
                    if q not in parent:
                        # 입장 즉시 발견 처리해 같은 칸이 두 번 대기하지 않게 한다.
                        parent[q] = p
                        queue.append(q)
                        added.append(q)
            record("dequeue", p, added)
            if found:
                break

    path = []
    p = maze.goal if found else None
    while p is not None:
        path.append(p)
        p = parent[p]
    path.reverse()
    return dict(steps=steps, found=found, path=path,
                path_length=len(path) - 1 if found else None,
                visited_count=visited, elapsed_ms=elapsed())


@app.post("/compare", dependencies=[Depends(require_key)])
def compare(maze: Maze):
    return {"bfs": search(maze, depth_first=False),
            "dfs": search(maze, depth_first=True)}


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8080))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=True)
