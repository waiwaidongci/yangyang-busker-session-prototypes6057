from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel, ConfigDict, Field

from src.cache import write_allowed
from src.domain.inquiry import FIELDS
from src.enums import Role
from src.errors import Problem
from src.security import current_user, require, require_any
from src.services import inquiry

FIELD_PATTERN = "^(" + "|".join(FIELDS) + ")$"


class SessionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: UUID
    question_limit: int = Field(5, ge=0, le=5)
    card_ids: list[str] | None = Field(None, min_length=1, max_length=5000)


class CardItem(BaseModel):
    card_id: str
    position: int
    state: str
    profile: str | None
    answers: dict[str, str]
    stopped_answers: dict[str, str]
    spent_questions: int
    remaining_questions: int


class SessionDetail(BaseModel):
    id: UUID
    run_id: UUID
    question_limit: int
    order: list[str]
    plan: dict
    stopped_fields: list[str]
    decided: int
    open: int
    cards: list[CardItem]
    created_at: datetime


class AnswersInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answers: dict[str, str]

    def validated(self) -> dict[str, str]:
        illegal = sorted(field for field in self.answers if field not in FIELDS)
        if illegal:
            raise Problem(422, "unknown_field", "Unknown card fields: " + ", ".join(illegal))
        if not self.answers:
            raise Problem(422, "no_answers", "Provide at least one field answer.")
        return dict(self.answers)


class StopInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: str = Field(pattern=FIELD_PATTERN)


class LedgerItem(BaseModel):
    id: int
    event_type: str
    card_id: str | None
    request_key: str | None
    payload: dict
    outcome: dict
    actor: str | None
    created_at: datetime


router = APIRouter(prefix="/inquiries", tags=["Patrol inquiry"])


@router.post("", response_model=SessionDetail, status_code=201)
def open_inquiry(
    data: SessionInput,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=Depends(require(Role.ANALYST)),
):
    if not write_allowed(f"inquiry-open:{user['id']}", 20):
        raise Problem(429, "inquiry_limited", "Inquiry quota reached.")
    return inquiry.open_session(data.run_id, data.question_limit, data.card_ids, user["id"], key)


@router.get("/{session_id}", response_model=SessionDetail)
def read(session_id: UUID, _user=Depends(current_user)):
    return inquiry.detail(session_id)


@router.post("/{session_id}/cards/{card_id}/answers", response_model=SessionDetail)
def record_answers(
    session_id: UUID,
    card_id: str,
    data: AnswersInput,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=Depends(require(Role.ANALYST)),
):
    if not write_allowed(f"inquiry-write:{user['id']}", 240):
        raise Problem(429, "inquiry_limited", "Inquiry write quota reached.")
    return inquiry.record_answers(session_id, card_id, data.validated(), user["id"], key)


@router.post("/{session_id}/stops", response_model=SessionDetail)
def stop_field(
    session_id: UUID,
    data: StopInput,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=Depends(require_any(Role.ANALYST, Role.REVIEWER)),
):
    if not write_allowed(f"inquiry-write:{user['id']}", 240):
        raise Problem(429, "inquiry_limited", "Inquiry write quota reached.")
    return inquiry.stop_field(session_id, data.field, user["id"], key)


@router.get("/{session_id}/events", response_model=list[LedgerItem])
def events(
    session_id: UUID,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return inquiry.ledger(session_id, limit, offset)
