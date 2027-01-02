"""Teacher participant management and assessment history."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.teacher_api import get_db
from app.api.teacher_auth import require_teacher
from app.api.teacher_scoring import SessionPage, readonly_snapshot, session_page
from app.participants.models import Participant

router = APIRouter(prefix="/teacher/participants", dependencies=[Depends(require_teacher)])
db_dependency = Depends(get_db)


def _nonblank(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("A nonblank value is required")
    return value


ProfileText = Annotated[str, Field(pattern=r"^[^\x00]*$")]
RequiredText = Annotated[ProfileText, AfterValidator(_nonblank)]


class ProfileFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    grade_level: ProfileText | None = None
    kindergarten: ProfileText | None = None
    class_name: ProfileText | None = None
    age: Annotated[int, Field(strict=True, ge=-(2**31), lt=2**31)] | None = None
    gender: ProfileText | None = None
    notes: ProfileText | None = None


class ParticipantCreate(ProfileFields):
    participant_code: RequiredText
    name: RequiredText


class ParticipantUpdate(ProfileFields):
    participant_code: RequiredText | None = None
    name: RequiredText | None = None

    @field_validator("participant_code", "name")
    @classmethod
    def reject_null(cls, value: str | None) -> str:
        if value is None:
            raise ValueError("A nonblank value is required")
        return value


class ParticipantView(ProfileFields):
    model_config = ConfigDict(from_attributes=True)

    participant_id: UUID
    participant_code: str
    name: str
    created_at: datetime
    updated_at: datetime


class ParticipantPage(BaseModel):
    items: list[ParticipantView]
    total: int
    limit: int
    offset: int


def _participant(db: Session, participant_id: UUID) -> Participant:
    row = db.get(Participant, participant_id)
    if row is None:
        raise HTTPException(404, "Participant not found")
    return row


def _save(db: Session, row: Participant) -> ParticipantView:
    try:
        db.flush()
    except IntegrityError as exc:
        if (
            getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
            == "uq_participant_code"
        ):
            raise HTTPException(409, "Participant code already exists") from exc
        raise
    return ParticipantView.model_validate(row)


@router.get("", response_model=ParticipantPage)
def participants(
    response: Response,
    db: Session = db_dependency,
    participant_code: Annotated[RequiredText | None, Query()] = None,
    name: Annotated[ProfileText | None, Query()] = None,
    grade_level: Annotated[ProfileText | None, Query()] = None,
    kindergarten: Annotated[ProfileText | None, Query()] = None,
    class_name: Annotated[ProfileText | None, Query()] = None,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    readonly_snapshot(db)
    filters = [
        column == value
        for column, value in (
            (Participant.participant_code, participant_code),
            (Participant.grade_level, grade_level),
            (Participant.kindergarten, kindergarten),
            (Participant.class_name, class_name),
        )
        if value is not None
    ]
    if name is not None:
        filters.append(Participant.name.contains(name, autoescape=True))
    rows = db.scalars(
        select(Participant)
        .where(*filters)
        .order_by(Participant.participant_code)
        .limit(limit)
        .offset(offset)
    )
    response.headers["Cache-Control"] = "no-store"
    return ParticipantPage(
        items=[ParticipantView.model_validate(row) for row in rows],
        total=db.scalar(select(func.count()).select_from(Participant).where(*filters)),
        limit=limit,
        offset=offset,
    )


@router.post("", response_model=ParticipantView, status_code=201)
def create_participant(body: ParticipantCreate, response: Response, db: Session = db_dependency):
    with db.begin():
        row = Participant(**body.model_dump())
        db.add(row)
        view = _save(db, row)
    response.headers["Cache-Control"] = "no-store"
    return view


@router.get("/{participant_id}", response_model=ParticipantView)
def participant_detail(participant_id: UUID, response: Response, db: Session = db_dependency):
    response.headers["Cache-Control"] = "no-store"
    return ParticipantView.model_validate(_participant(db, participant_id))


@router.patch("/{participant_id}", response_model=ParticipantView)
def update_participant(
    participant_id: UUID, body: ParticipantUpdate, response: Response, db: Session = db_dependency
):
    with db.begin():
        row = _participant(db, participant_id)
        for field, value in body.model_dump(exclude_unset=True).items():
            setattr(row, field, value)
        view = _save(db, row)
    response.headers["Cache-Control"] = "no-store"
    return view


@router.get("/{participant_id}/sessions", response_model=SessionPage)
def participant_sessions(
    participant_id: UUID,
    response: Response,
    db: Session = db_dependency,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    readonly_snapshot(db)
    _participant(db, participant_id)
    response.headers["Cache-Control"] = "no-store"
    return session_page(db, participant_id=participant_id, status=None, limit=limit, offset=offset)
