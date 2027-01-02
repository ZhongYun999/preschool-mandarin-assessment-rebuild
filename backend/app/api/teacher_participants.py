"""Teacher participant management and assessment history."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import Text, any_, bindparam, func, select
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.teacher_api import get_db
from app.api.teacher_auth import require_teacher
from app.api.teacher_scoring import (
    SessionFilters,
    SessionPage,
    ValidityFilter,
    readonly_snapshot,
    session_page,
)
from app.participants.models import Participant
from app.participants.schemas import ParticipantCreate, ProfileFields, ProfileText, RequiredText
from app.participants.xlsx import Issue, read_xlsx, write_xlsx
from app.spreadsheets import XLSX_MEDIA_TYPE, UnrepresentableCell

router = APIRouter(prefix="/teacher/participants", dependencies=[Depends(require_teacher)])
db_dependency = Depends(get_db)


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


def participant_filters(
    participant_code: Annotated[RequiredText | None, Query()] = None,
    name: Annotated[ProfileText | None, Query()] = None,
    grade_level: Annotated[ProfileText | None, Query()] = None,
    kindergarten: Annotated[ProfileText | None, Query()] = None,
    class_name: Annotated[ProfileText | None, Query()] = None,
):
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
    return filters


filters_dependency = Depends(participant_filters)


@router.get("", response_model=ParticipantPage)
def participants(
    response: Response,
    db: Session = db_dependency,
    filters=filters_dependency,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    readonly_snapshot(db)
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


class ImportResult(BaseModel):
    created_count: int


def _xlsx_response(content: bytes, filename: str) -> Response:
    return Response(
        content,
        media_type=XLSX_MEDIA_TYPE,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


def _code_conflicts(codes, code_rows) -> list[Issue]:
    return [
        Issue(row, "participant_code", "already_exists", "儿童编号已存在")
        for code in codes
        for row in code_rows[code]
    ]


def _invalid_import(issues: list[Issue]) -> HTTPException:
    issues.sort(key=lambda issue: (issue.row or 0, issue.field or "", issue.code))
    return HTTPException(422, detail={"code": "invalid_excel", "issues": jsonable_encoder(issues)})


@router.post("/import.xlsx", response_model=ImportResult, status_code=201)
def import_participants(file: Annotated[UploadFile, File()], db: Session = db_dependency):
    parsed = read_xlsx(file.file)
    with db.begin():
        if parsed.code_rows:
            codes = bindparam("codes", list(parsed.code_rows), type_=ARRAY(Text))
            existing = db.scalars(
                select(Participant.participant_code).where(
                    Participant.participant_code == any_(codes)
                )
            )
            parsed.issues.extend(_code_conflicts(existing, parsed.code_rows))
        if parsed.issues:
            raise _invalid_import(parsed.issues)

        if not parsed.profiles:
            return ImportResult(created_count=0)

        # Take unique index entries in code order across competing imports.
        rows = sorted(parsed.profiles, key=lambda profile: profile.participant_code)
        statement = (
            insert(Participant)
            .on_conflict_do_nothing(index_elements=[Participant.participant_code])
            .returning(Participant.participant_code)
        )
        inserted = set(db.scalars(statement, [profile.model_dump() for profile in rows]))
        if missing := parsed.code_rows.keys() - inserted:
            # Another writer claimed a code after preflight. The exception rolls back this batch.
            raise _invalid_import(_code_conflicts(missing, parsed.code_rows))
    return ImportResult(created_count=len(inserted))


@router.get("/export.xlsx")
def export_participants(db: Session = db_dependency, filters=filters_dependency):
    profiles = db.scalars(
        select(Participant).where(*filters).order_by(Participant.participant_code)
    )
    try:
        content = write_xlsx(profiles)
    except UnrepresentableCell as exc:
        raise HTTPException(
            422,
            detail={
                "code": "invalid_excel",
                "issues": [
                    jsonable_encoder(Issue(exc.row, exc.field, "unrepresentable_cell", str(exc)))
                ],
            },
        ) from None
    return _xlsx_response(content, "participants.xlsx")


@router.get("/template.xlsx")
def participant_template():
    return _xlsx_response(write_xlsx(), "participants-template.xlsx")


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
    validity: ValidityFilter = "ALL",
):
    readonly_snapshot(db)
    _participant(db, participant_id)
    response.headers["Cache-Control"] = "no-store"
    return session_page(
        db,
        participant_id=participant_id,
        limit=limit,
        offset=offset,
        filters=SessionFilters(validity=validity).conditions(),
    )
