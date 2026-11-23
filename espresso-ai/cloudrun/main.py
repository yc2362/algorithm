import hmac
import os

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers

from contracts import (AppError, Chat, Deletion, MAX_PATH, Revision, catalog, check_list,
                       check_parent, check_proof, make_proof, transitions)
from gemini_service import create, delete_path
from quota_service import quota_status


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
MAX_BODY = 256 * 1024


def failure(status, code, message):
    return JSONResponse({"ok": False, "error": {"code": code, "message": message}}, status_code=status)


class RelayGuard:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        secret = os.environ.get("RELAY_API_KEY", "").encode()
        if len(secret) < 32 or hmac.compare_digest(secret, os.environ.get("GEMINI_API_KEY", "").encode()):
            return await failure(503, "CONFIGURATION_ERROR", "중계 인증 설정이 필요합니다.")(scope, receive, send)
        if not hmac.compare_digest(headers.get("X-API-Key", "").encode(), secret):
            return await failure(403, "FORBIDDEN", "중계 인증을 확인할 수 없습니다.")(scope, receive, send)
        scope.setdefault("state", {})["secret"] = secret
        if scope["method"] != "POST":
            return await self.app(scope, receive, send)
        if headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            return await failure(415, "VALIDATION_ERROR", "JSON 요청이 필요합니다.")(scope, receive, send)
        body = bytearray()
        while True:
            event = await receive()
            if event["type"] == "http.disconnect":
                return
            chunk = event.get("body", b"")
            if len(body) + len(chunk) > MAX_BODY:
                return await failure(413, "VALIDATION_ERROR", "요청 크기 제한을 초과했습니다.")(scope, receive, send)
            body.extend(chunk)
            if not event.get("more_body"):
                break
        buffered = {"type": "http.request", "body": bytes(body), "more_body": False}

        async def replay():
            nonlocal buffered
            if buffered is None:
                return await receive()
            event, buffered = buffered, None
            return event

        await self.app(scope, replay, send)


app.add_middleware(RelayGuard)


@app.middleware("http")
async def no_store(request: Request, call_next):
    try:
        response = await call_next(request)
    except Exception:
        # Exception details can include request data. Only the public error is returned.
        response = failure(500, "INTERNAL_ERROR", "요청의 처리 결과를 확인할 수 없습니다.")
    response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(AppError)
async def known_error(request, exc):
    return JSONResponse(exc.body, status_code=exc.status)


@app.exception_handler(RequestValidationError)
async def invalid_request(request, exc):
    return failure(422, "VALIDATION_ERROR", "입력 길이, 필드 형식 또는 요청 옵션을 확인하세요.")


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/api/models")
async def models():
    available = catalog()
    preferred = "gemini-3.1-flash-lite"
    return {"ok": True, "models": available, "transitions": transitions(available), "maxTurns": MAX_PATH,
            "defaultModel": preferred if preferred in available else next(iter(available))}


async def new_turn(client, payload, parent, secret):
    if parent and payload.parentProof.model != payload.model:
        if payload.model not in transitions(catalog()).get(payload.parentProof.model, []):
            raise AppError(400, "UNSUPPORTED_CONFIGURATION", "이전 모델과의 대화 연결이 확인되지 않았습니다. 새 대화에서 선택하세요.")
    result = await create(client, payload, parent)
    result["turnProof"] = make_proof(secret, "turn", result["interactionId"], parent, payload.model).model_dump()
    return result


@app.post("/api/chat")
async def chat(payload: Chat, request: Request):
    secret = request.state.secret
    check_parent(secret, payload.previousInteractionId, payload.parentProof)
    async with httpx.AsyncClient() as client:
        return await new_turn(client, payload, payload.previousInteractionId, secret)


@app.post("/api/revise")
async def revise(payload: Revision, request: Request):
    secret = request.state.secret
    parent = payload.parentInteractionId
    check_parent(secret, parent, payload.parentProof)
    ids, proofs = payload.obsoleteInteractionIds, payload.obsoleteProofs
    check_list(ids, proofs)
    expected = parent
    for item, proof in zip(ids, proofs):
        check_proof(secret, "turn", item, proof)
        if item == parent or proof.parent != expected:
            raise AppError(400, "INVALID_LINEAGE", "폐기할 Interaction의 연결 순서를 확인할 수 없습니다.")
        expected = item
    async with httpx.AsyncClient() as client:
        result = await new_turn(client, payload, parent, secret)
        if result["interactionId"] in {*ids, parent}:
            raise AppError(502, "INVALID_LINEAGE", "독립된 새 Interaction을 확인할 수 없습니다.")
        targets = [(item, make_proof(secret, "delete", item, proof.parent, proof.model)) for item, proof in zip(ids, proofs)]
        result.update(await delete_path(client, targets))
        return result


@app.post("/api/delete-interactions")
async def retry_deletion(payload: Deletion, request: Request):
    check_list(payload.ids, payload.proofs)
    targets = list(zip(payload.ids, payload.proofs))
    for item, proof in targets:
        check_proof(request.state.secret, "delete", item, proof)
    async with httpx.AsyncClient() as client:
        return {"ok": True, **await delete_path(client, targets)}


@app.get("/api/quota-status")
async def quota():
    return await quota_status()
