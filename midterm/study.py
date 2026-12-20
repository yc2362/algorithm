from datetime import datetime, timedelta, timezone
from random import Random
from flask import request, jsonify
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from typing import Literal

KST = timezone(timedelta(hours=9))
ROOMS = {name: dict(id=name, cap=n, equipment=list(range(k)))
         for name, n, k in [
             ('A101', 2, 1), ('A102', 4, 2), ('A103', 4, 1),
             ('B201', 6, 2), ('B202', 6, 3), ('B203', 8, 3),
             ('C301', 8, 2), ('C302', 10, 3), ('C303', 12, 3)]}


class Booking(BaseModel):
    model_config = ConfigDict(strict=True)
    day: str = Field(max_length=10)
    room: str = Field(max_length=4)
    start: int = Field(ge=18, le=43)
    length: int = Field(ge=1, le=6)


class Query(Booking):
    action: Literal['search', 'reserve', 'cancel']
    people: int = Field(ge=2, le=12)
    needs: list[Literal[0, 1, 2]] = Field(max_length=3)
    mine: list[Booking] = Field(max_length=200)


def schedule(day):
    rng = Random(day)
    return {
        room: sorted({t for base in range(18, 42, 6)
                      for start in [rng.randint(base, base + 3)]
                      for t in range(start, start + rng.randint(1, 4)) if t < 44})
        for room in ROOMS}


def solve(data, now):
    days = [(now.date() + timedelta(days=i)).isoformat() for i in range(7)]
    clock = now.hour * 2 + now.minute / 30 + now.second / 1800
    if isinstance(data, dict) and data.get('action') == 'init':
        return dict(days=days, rooms=list(ROOMS.values()), clock=clock,
                    busy={day: schedule(day) for day in days})
    q = Query.model_validate(data)
    if q.day not in days or q.start + q.length > 44:
        return dict(error='예약 날짜와 운영 시간을 확인하세요.')
    earliest = clock if q.day == days[0] else 18
    if q.start < earliest:
        return dict(error='이미 지난 시간입니다. 시간을 다시 선택하세요.')
    mine = [b for b in q.mine if b.day == q.day]
    if q.action == 'cancel':
        return dict(ok=True) if any((b.start,b.room,b.length) == (q.start,q.room,q.length)
                                    for b in mine) else dict(error='예약을 찾을 수 없습니다.')
    busy = schedule(q.day)
    rooms = sorted((r for r in ROOMS.values() if r['cap'] >= q.people
                    and set(q.needs) <= set(r['equipment'])),
                   key=lambda r: (r['cap'], r['id']))

    def available(start):
        end = start + q.length
        if any(b.start < end and start < b.start + b.length for b in mine):
            return []
        return [r['id'] for r in rooms if not any(start <= t < end for t in busy[r['id']])]

    exact = available(q.start)
    if q.action == 'reserve':
        if q.room not in exact:
            return dict(error='예약이 겹치거나 인원·시설 조건이 맞지 않습니다.')
        return dict(ok=True)
    options = [dict(room=r, start=q.start) for r in exact]
    if not options:
        for s in sorted(range(18, 45-q.length), key=lambda t: (abs(t-q.start), -t)):
            if s >= earliest and (ids := available(s)):
                options.append(dict(room=ids[0], start=s))
                if len(options) == 3:
                    break
    return dict(options=options, exact=bool(exact))


def study():
    if (request.content_length or 0) > 65536:
        return jsonify(error='요청이 너무 큽니다.'), 413
    try:
        return jsonify(solve(request.get_json(silent=True), datetime.now(KST)))
    except ValidationError:
        return jsonify(error='예약 조건을 확인하세요.'), 400
