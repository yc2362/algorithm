"""Gemini Interactions REST adapter. Never return upstream error text or prompts."""

import asyncio
import math
import os
import re

import httpx

from contracts import AppError, ID_PATTERN, catalog


BASE = "https://generativelanguage.googleapis.com/v1beta/interactions"
USAGE_FIELDS = {"inputTokens": "total_input_tokens", "outputTokens": "total_output_tokens",
                "thoughtTokens": "total_thought_tokens", "totalTokens": "total_tokens"}


def seconds(value):
    if isinstance(value, str) and re.fullmatch(r"\d{1,8}(?:\.\d{1,9})?s?", value):
        return math.ceil(float(value.removesuffix("s")))
    return None


def quota_type(violation):
    dimensions = violation.get("quotaDimensions")
    dimensions = dimensions if isinstance(dimensions, dict) else {}
    fields = [violation.get("quotaId"), violation.get("quotaMetric")]
    fields.extend(dimensions.get(k) for k in ("limit_name", "quota_unit", "unit", "period"))
    evidence = " ".join(v.lower() for v in fields if isinstance(v, str))
    minute = re.search(r"per[_ -]?min|/min|\bminute\b", evidence)
    day = re.search(r"per[_ -]?day|/day|\bdaily\b", evidence)
    if "token" in evidence and minute and not day and "output" not in evidence:
        return "TPM"
    if "request" in evidence and "token" not in evidence:
        if minute and not day:
            return "RPM"
        if day and not minute:
            return "RPD"
    if any(v in evidence for v in ("concurrent", "perhour", "per_hour", "per_month", "output_token")):
        return "OTHER"
    return "UNKNOWN"


def rate_error(error, retry_header):
    kinds, identifiers = set(), []
    retry = seconds(retry_header)
    details = error.get("details")
    for detail in details if isinstance(details, list) else []:
        if not isinstance(detail, dict):
            continue
        if str(detail.get("@type", "")).endswith("RetryInfo"):
            delay = seconds(detail.get("retryDelay"))
            if delay is not None:
                retry = delay
        violations = detail.get("violations")
        for violation in violations if isinstance(violations, list) else []:
            if not isinstance(violation, dict):
                continue
            kinds.add(quota_type(violation))
            quota_id = violation.get("quotaId")
            if isinstance(quota_id, str) and re.fullmatch(r"[a-zA-Z0-9_.:/-]{1,250}", quota_id):
                identifiers.append(quota_id)
    return AppError(429, "RATE_LIMIT", "요청 한도에 도달했습니다.",
                    limitType=next(iter(kinds)) if len(kinds) == 1 else "UNKNOWN",
                    limitTypes=sorted(kinds), rawQuotaId=next(iter(identifiers), None),
                    retryAfterSeconds=retry)


def data_object(response):
    try:
        result = response.json()
    except ValueError:
        return None
    return result if isinstance(result, dict) else None


async def request(client, method, item=None, body=None):
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        raise AppError(503, "CONFIGURATION_ERROR", "Gemini 연결 설정이 필요합니다.")
    headers = {"x-goog-api-key": key, "Api-Revision": "2026-05-20"}
    url = BASE if item is None else f"{BASE}/{item}"
    try:
        async with asyncio.timeout(65 if method == "POST" else 5):
            response = await client.request(method, url, headers=headers, json=body,
                                            timeout=60 if method == "POST" else 4)
    except (TimeoutError, httpx.TimeoutException):
        raise AppError(504, "TIMEOUT", "Gemini 응답 시간이 초과되었습니다. 처리 결과를 확인할 수 없습니다.")
    except httpx.RequestError:
        raise AppError(502, "UPSTREAM_ERROR", "Gemini와 통신할 수 없습니다.")
    obj = data_object(response)
    if response.is_success:
        if method == "DELETE" and (response.status_code not in (200, 204)
                                   or (response.content.strip() and obj != {})):
            raise AppError(502, "UNCONFIRMED_DELETE", "Google의 삭제 완료 응답을 확인할 수 없습니다.")
        return obj or {}
    error = (obj or {}).get("error", {})
    error = error if isinstance(error, dict) else {}
    if response.status_code == 429:
        raise rate_error(error, response.headers.get("retry-after"))
    if response.status_code == 404 and item and error.get("status") == "NOT_FOUND":
        raise AppError(404, "INTERACTION_NOT_FOUND", "이전 대화가 만료되었거나 존재하지 않습니다. 새 대화를 시작하세요.")
    # Some backends use NOT_FOUND for either a model or the previous Interaction.
    if response.status_code in (400, 404):
        msg = str(error.get("message", "")).lower()
        if body and body.get("previous_interaction_id") and ("not found" in msg or "expired" in msg) and "interaction" in msg:
            raise AppError(404, "INTERACTION_NOT_FOUND", "이전 대화를 찾을 수 없습니다. 새 대화를 시작하세요.")
        if "model" in msg or "thinking" in msg:
            raise AppError(400, "UNSUPPORTED_CONFIGURATION", "이 모델 또는 추론 설정을 사용할 수 없습니다.")
    raise AppError(502, "UPSTREAM_ERROR", "Gemini가 요청을 완료하지 못했습니다.")


def texts(parts):
    if not isinstance(parts, list):
        return []
    return [part["text"] for part in parts if isinstance(part, dict) and part.get("type") == "text"
            and isinstance(part.get("text"), str) and part["text"].strip()]


async def create(client, generation, parent):
    if generation.thinkingLevel not in catalog().get(generation.model, []):
        raise AppError(400, "UNSUPPORTED_CONFIGURATION", "확인된 모델과 지원 추론 수준을 선택하세요.")
    body = {"model": generation.model, "input": generation.message, "store": True,
            "generation_config": {"thinking_level": generation.thinkingLevel, "max_output_tokens": 2048,
                                  "thinking_summaries": "auto" if generation.includeThoughts else "none"}}
    if parent:
        body["previous_interaction_id"] = parent
    obj = await request(client, "POST", body=body)
    item = obj.get("id")
    if obj.get("status") != "completed" or not isinstance(item, str) or not re.fullmatch(ID_PATTERN, item):
        raise AppError(502, "INCOMPLETE_RESPONSE", "완료된 Interaction을 확인할 수 없습니다.")
    answer, summary = [], []
    for step in obj.get("steps") or []:
        if isinstance(step, dict) and step.get("type") == "model_output":
            answer.extend(texts(step.get("content")))
        elif generation.includeThoughts and isinstance(step, dict) and step.get("type") == "thought":
            summary.extend(texts(step.get("summary")))
    if not answer:
        raise AppError(502, "EMPTY_REPLY", "완료된 응답에 표시할 텍스트가 없습니다.")
    usage = obj.get("usage") or {}
    usage = usage if isinstance(usage, dict) else {}
    counts = {key: usage[src] if type(usage.get(src)) is int and usage[src] >= 0 else None
              for key, src in USAGE_FIELDS.items()}
    return {"ok": True, "reply": "\n".join(answer), "interactionId": item,
            "model": obj.get("model") or generation.model, "usage": counts,
            "thoughtSummary": "\n".join(summary) or None}


async def delete_path(client, targets):
    """Each target carries its independently authorized parent; process leaves first."""
    deleted, absent, failed = [], [], dict(targets)
    try:
        async with asyncio.timeout(18):
            for item, proof in reversed(targets):
                try:
                    old = await request(client, "GET", item)
                    if old.get("id") != item or old.get("previous_interaction_id") != proof.parent:
                        continue
                    await request(client, "DELETE", item)
                    deleted.append(item)
                except AppError as exc:
                    if exc.body["error"]["code"] != "INTERACTION_NOT_FOUND":
                        continue
                    absent.append(item)
                del failed[item]
    except TimeoutError:
        pass  # Preserve new branch and all unconfirmed IDs, including the in-flight target.
    return {"deletedIds": deleted, "absentIds": absent, "failedDeleteIds": list(failed),
            "deleteProofs": {key: value.model_dump() for key, value in failed.items()},
            "deletionComplete": not failed}
