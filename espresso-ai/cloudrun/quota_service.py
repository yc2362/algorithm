"""Read only operator-verified Gemini quota series. Missing samples stay unknown."""

import asyncio
import json
import os
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from google.cloud import monitoring_v3 as monitoring


UNITS = {"RPM": "요청/분", "TPM": "입력 토큰/분", "RPD": "요청/일"}
PREFIX = "generativelanguage.googleapis.com/quota/"
LABEL = re.compile(r"[A-Za-z0-9_.:/-]{1,180}")


def timestamp(value):
    return value.isoformat() if value else None


def empty_row(kind, model=None):
    return {"type": kind, "model": model, "limit": None, "used": None, "exceeded": None,
            "estimatedRemaining": None, "unit": UNITS[kind], "metricName": None,
            "sampledAt": None, "limitSampledAt": None, "usageSampledAt": None,
            "windowStart": None, "lagSeconds": None, "isEstimate": True, "status": "UNAVAILABLE"}


def mapping():
    raw = json.loads(os.environ.get("VERIFIED_QUOTAS_JSON", "[]"))
    if not isinstance(raw, list) or len(raw) > 24:
        raise ValueError
    for spec in raw:
        if (not isinstance(spec, dict) or spec.get("type") not in UNITS
                or any(not isinstance(spec.get(k), str) or not LABEL.fullmatch(spec[k])
                       for k in ("family", "model", "location", "limitName"))
                or not re.fullmatch(r"[a-z0-9_]+", spec["family"])):
            raise ValueError
    return raw


async def series(client, project, spec, suffix, start, end):
    metric = PREFIX + spec["family"] + "/" + suffix
    filters = {"metric.type": metric, "resource.type": "generativelanguage.googleapis.com/Location",
               "project": project, "resource.labels.location": spec["location"],
               "metric.labels.model": spec["model"], "metric.labels.limit_name": spec["limitName"]}
    pager = await client.list_time_series(request={
        "name": "projects/" + project, "filter": " AND ".join(f'{k} = "{v}"' for k, v in filters.items()),
        "interval": {"start_time": start, "end_time": end}, "view": "FULL", "page_size": 10000
    }, retry=None, timeout=5)
    # Never aggregate an incomplete page or a partial backend response.
    page = None
    async for first in pager.pages:
        page = first
        break
    if page is None or page.next_page_token or page.execution_errors:
        return []
    return list(page.time_series)


def points_for(series_item, kind):
    if series_item.metric_kind.name != kind or series_item.value_type.name != "INT64":
        return []
    return sorted(series_item.points, key=lambda p: p.interval.end_time)


def complete_sum(items, start, end):
    if not items:
        return None
    total = 0
    for item in items:
        cursor = start
        for point in points_for(item, "DELTA"):
            if point.interval.start_time != cursor or point.value.int64_value < 0:
                return None
            cursor = point.interval.end_time
            total += point.value.int64_value
        if cursor != end:
            return None
    return total


async def measure(client, project, spec, now):
    kind = spec["type"]
    end = (now - timedelta(minutes=3)).replace(second=0, microsecond=0)
    if kind == "RPD":
        pacific = end.astimezone(ZoneInfo("America/Los_Angeles"))
        start = pacific.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    else:
        start = end - timedelta(minutes=1)
    row = empty_row(kind, spec["model"])
    row.update(metricName=PREFIX + spec["family"], location=spec["location"], limitName=spec["limitName"],
               windowStart=timestamp(start))
    if start >= end:
        return row
    results = await asyncio.gather(
        series(client, project, spec, "limit", end - timedelta(minutes=6), end),
        series(client, project, spec, "usage", start, end),
        series(client, project, spec, "exceeded", start, end), return_exceptions=True)
    limits, usage, exceeded = [result if isinstance(result, list) else [] for result in results]
    samples = points_for(limits[0], "GAUGE") if len(limits) == 1 else []
    times = []
    if samples and samples[-1].value.int64_value >= 0:
        time = samples[-1].interval.end_time
        row.update(limit=samples[-1].value.int64_value, limitSampledAt=timestamp(time))
        times.append(time)
    used = complete_sum(usage, start, end)
    if used is not None:
        row.update(used=used, usageSampledAt=timestamp(end))
        times.append(end)
    row["exceeded"] = complete_sum(exceeded, start, end)
    if row["exceeded"] is not None:
        times.append(end)
    if times:
        time = max(times)
        row.update(sampledAt=timestamp(time), lagSeconds=int((now - time).total_seconds()), status="PARTIAL")
    if used is not None and samples and row["limit"] is not None and samples[-1].interval.end_time == end:
        row.update(estimatedRemaining=max(0, row["limit"] - used), status="AVAILABLE")
    return row


async def quota_status():
    now = datetime.now(timezone.utc)
    rows, specs = [], []
    try:
        specs = mapping()
        project = os.environ.get("MONITORING_PROJECT_ID", "")
        if specs and re.fullmatch(r"[a-z0-9-]{1,63}", project):
            async with asyncio.timeout(15):
                async with monitoring.MetricServiceAsyncClient() as client:
                    for spec in specs:
                        rows.append(await measure(client, project, spec, now))
    except Exception:
        # Credentials, permissions, timeouts and invalid mappings must not break chat.
        pass
    for spec in specs[len(rows):]:
        rows.append(empty_row(spec["type"], spec["model"]))
    for kind in UNITS:
        if not any(row["type"] == kind for row in rows):
            rows.append(empty_row(kind))
    return {"ok": True, "source": "cloud-monitoring", "queriedAt": timestamp(now),
            "sampledAt": max((r["sampledAt"] for r in rows if r["sampledAt"]), default=None),
            "quotas": rows}
