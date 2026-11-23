"""Browser/GAS wire types and stateless authorization for Interaction references."""

import hashlib
import hmac
import json
import os
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints


MAX_PATH = 128
ID_PATTERN = r"^[A-Za-z0-9_-]{1,512}$"
InteractionId = Annotated[str, StringConstraints(pattern=ID_PATTERN)]
ModelId = Annotated[str, StringConstraints(pattern=r"^gemini-[a-z0-9.-]{1,96}$")]
Level = Literal["minimal", "low", "medium", "high"]
LEVELS = ("minimal", "low", "medium", "high")


class AppError(Exception):
    def __init__(self, status: int, code: str, message: str, **details):
        self.status = status
        self.body = {"ok": False, "error": {"code": code, "message": message, **details}}


class Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Proof(Wire):
    parent: InteractionId | None
    model: ModelId
    tag: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


class Generation(Wire):
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]
    model: ModelId
    thinkingLevel: Level
    includeThoughts: bool = False
    parentProof: Proof | None = None


class Chat(Generation):
    previousInteractionId: InteractionId | None = None


Ids = Annotated[list[InteractionId], Field(min_length=1, max_length=MAX_PATH)]
Proofs = Annotated[list[Proof], Field(min_length=1, max_length=MAX_PATH)]


class Revision(Generation):
    parentInteractionId: InteractionId | None = None
    obsoleteInteractionIds: Ids
    obsoleteProofs: Proofs


class Deletion(Wire):
    ids: Ids
    proofs: Proofs


class Catalog(Wire):
    models: dict[ModelId, list[Level]]


def catalog():
    try:
        models = Catalog(models=json.loads(os.environ.get("VERIFIED_MODELS_JSON", "{}"))).models
        if not models or any(not levels or len(set(levels)) != len(levels) for levels in models.values()):
            raise ValueError
        return {key: [level for level in LEVELS if level in levels] for key, levels in models.items()}
    except (ValueError, TypeError):
        raise AppError(503, "MODELS_UNAVAILABLE", "프로젝트에서 확인한 모델·추론 수준 목록이 필요합니다.")


def transitions(models):
    try:
        pairs = json.loads(os.environ.get("VERIFIED_TRANSITIONS_JSON", "{}"))
        if not isinstance(pairs, dict) or any(
            source not in models or not isinstance(targets, list)
            or any(not isinstance(target, str) or target not in models for target in targets)
            for source, targets in pairs.items()
        ):
            raise ValueError
        return pairs
    except (ValueError, TypeError):
        # A malformed optional cross-model configuration cannot disable same-model chat.
        return {}


def make_proof(secret: bytes, purpose: str, item: str, parent: str | None, model: str):
    # Separators cannot occur in the validated identifiers.
    data = f"espresso/v1:{purpose}:{item}:{parent or ''}:{model}".encode()
    return Proof(parent=parent, model=model, tag=hmac.new(secret, data, hashlib.sha256).hexdigest())


def check_proof(secret: bytes, purpose: str, item: str, proof: Proof | None):
    if proof and hmac.compare_digest(proof.tag, make_proof(secret, purpose, item, proof.parent, proof.model).tag):
        return
    raise AppError(403, "INVALID_REFERENCE", "대화 연결 또는 삭제 권한을 확인할 수 없습니다.")


def check_parent(secret: bytes, item: str | None, proof: Proof | None):
    if item is not None:
        check_proof(secret, "turn", item, proof)
    elif proof is not None:
        raise AppError(400, "VALIDATION_ERROR", "첫 질문에는 이전 대화 참조를 지정할 수 없습니다.")


def check_list(ids, proofs):
    if len(set(ids)) != len(ids) or len(ids) != len(proofs):
        raise AppError(400, "VALIDATION_ERROR", "Interaction 목록과 권한 정보가 일치해야 합니다.")
