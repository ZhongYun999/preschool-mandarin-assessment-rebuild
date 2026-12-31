"""Session-authorized recording, recovery and submission endpoints."""

import hashlib
import os
import re
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import select, text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.assessment_auth import (
    assessment_read_db,
    confirm_write_access,
    require_read_session_access,
    require_session_access,
)
from app.api.assessment_operations import conflict, task_row
from app.api.teacher_api import get_audio_store, get_db
from app.media.audio_inspection import AudioError, AudioTools, inspect_audio
from app.media.fixed_audio import AudioStore
from app.media.recording import Recording
from app.media.recording_store import RecordingStore
from app.sessions.assessment_session import AssessmentSession, Attempt
from app.task_types import dialogue_assessment, speaking, speaking_recovery
from app.task_types.dialogue_submission import submit_dialogue
from app.task_types.dispatch import RECORDINGS, recording_actions
from app.task_types.qa import submit_qa
from app.task_types.repetition import submit_repetition
from app.task_types.speaking_guidance import request_help

router = APIRouter(prefix="/assessment/sessions/{session_id}/tasks/{task_id}")
read_auth = Depends(require_read_session_access)
write_auth = Depends(require_session_access)
read_db = Depends(assessment_read_db)
write_db = Depends(get_db, use_cache=False)
attempt_header = Header(alias="X-Attempt-Id")


def get_recording_store():
    return RecordingStore()


recording_store = Depends(get_recording_store)
audio_store = Depends(get_audio_store)


class RecordingStart(BaseModel):
    turn_id: UUID | None = None
    model_config = ConfigDict(extra="forbid")
    attempt_id: UUID
    request_id: str = Field(min_length=1, pattern=r"\S")


class RecordingCancel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    attempt_id: UUID


class RecordingSubmit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    attempt_id: UUID
    recording_id: UUID
    submit_request_id: str = Field(min_length=1, pattern=r"\S")


class FinishRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    attempt_id: UUID
    finish_request_id: str = Field(min_length=1, pattern=r"\S")


class ASRRetry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    attempt_id: UUID
    request_id: str = Field(min_length=1, pattern=r"\S")
    expected_attempts: int = Field(ge=0)
    accept_unknown: StrictBool = False


class HelpInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    attempt_id: UUID
    request_id: str = Field(min_length=1, pattern=r"\S")


class HelpRetry(HelpInput):
    expected_attempts: int = Field(ge=0)
    accept_unknown: StrictBool = False


class HelpVoid(BaseModel):
    model_config = ConfigDict(extra="forbid")
    attempt_id: UUID
    accept_unknown: StrictBool = False


@router.post("/help-requests")
def create_help(
    session_id: UUID,
    task_id: UUID,
    body: HelpInput,
    _auth: UUID = write_auth,
    db: Session = write_db,
):
    with db.begin():
        db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
        confirm_write_access(db, session_id, _auth)
        task_row(db, session_id, task_id)
        try:
            row = request_help(
                db, session_id=session_id, session_task_id=task_id, **body.model_dump()
            )
            return {"help_request_id": row.help_request_id, "status": row.status}
        except ValueError as exc:
            conflict(exc)


@router.post("/help-requests/{help_id}/retry")
def retry_help(
    session_id: UUID,
    task_id: UUID,
    help_id: UUID,
    body: HelpRetry,
    _auth: UUID = write_auth,
    db: Session = write_db,
):
    with db.begin():
        db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
        confirm_write_access(db, session_id, _auth)
        task_row(db, session_id, task_id)
        try:
            row = speaking_recovery.retry_help(
                db, session_id, task_id, help_id, **body.model_dump()
            )
            return {"help_request_id": row.help_request_id, "status": row.status}
        except ValueError as exc:
            conflict(exc)


@router.post("/help-requests/{help_id}/void")
def void_help(
    session_id: UUID,
    task_id: UUID,
    help_id: UUID,
    body: HelpVoid,
    _auth: UUID = write_auth,
    db: Session = write_db,
    store: AudioStore = audio_store,
):
    with db.begin():
        db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
        confirm_write_access(db, session_id, _auth)
        task_row(db, session_id, task_id)
        try:
            row = speaking_recovery.void_help(
                db, session_id, task_id, help_id, **body.model_dump(), store=store
            )
            return {"help_request_id": row.help_request_id, "status": row.status}
        except ValueError as exc:
            conflict(exc)


@router.post("/help-requests/{help_id}/audio/retry")
def retry_guidance_audio(
    session_id: UUID,
    task_id: UUID,
    help_id: UUID,
    body: HelpRetry,
    _auth: UUID = write_auth,
    db: Session = write_db,
):
    with db.begin():
        db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
        confirm_write_access(db, session_id, _auth)
        try:
            row = speaking_recovery.retry_guidance_audio(
                db, session_id, task_id, help_id, **body.model_dump()
            )
            return {"audio_id": row.audio_id, "status": row.status}
        except ValueError as exc:
            conflict(exc)


@router.post("/segments/{segment_id}/asr/retry")
def retry_asr(
    session_id: UUID,
    task_id: UUID,
    segment_id: UUID,
    body: ASRRetry,
    _auth: UUID = write_auth,
    db: Session = write_db,
):
    with db.begin():
        db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
        confirm_write_access(db, session_id, _auth)
        task_row(db, session_id, task_id)
        try:
            row = speaking_recovery.retry_asr(
                db, session_id, task_id, segment_id, **body.model_dump()
            )
            return {"operation_id": row.operation_id, "status": row.status}
        except ValueError as exc:
            conflict(exc)


def view(row, session_id, task_id):
    return {
        **({"turn_id": row.dialogue_turn_id} if row.dialogue_turn_id else {}),
        "recording_id": row.recording_id,
        "attempt_id": row.attempt_id,
        "request_id": row.request_id,
        "status": row.status,
        "media_type": row.media_type,
        "content_url": f"/assessment/sessions/{session_id}/tasks/{task_id}/recordings/{row.recording_id}/content"
        if row.status == "SAVED"
        else None,
    }


@router.post("/recordings")
def begin_recording(
    session_id: UUID,
    task_id: UUID,
    body: RecordingStart,
    _auth: UUID = write_auth,
    db: Session = write_db,
):
    with db.begin():
        db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
        confirm_write_access(db, session_id, _auth)
        _, _, revision = task_row(db, session_id, task_id)
        try:
            action = recording_actions(revision.task_type).start
            if body.turn_id and revision.task_type != "dialogue":
                raise ValueError("Unexpected turn")
            params = body.model_dump(
                exclude={"turn_id"} if revision.task_type != "dialogue" else set()
            )
            row = action(db, session_id=session_id, session_task_id=task_id, **params)
            return view(row, session_id, task_id)
        except ValueError as exc:
            conflict(exc)


@router.post("/recordings/{recording_id}/cancel")
def cancel(
    session_id: UUID,
    task_id: UUID,
    recording_id: UUID,
    body: RecordingCancel,
    _auth: UUID = write_auth,
    db: Session = write_db,
):
    with db.begin():
        db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
        confirm_write_access(db, session_id, _auth)
        _, _, revision = task_row(db, session_id, task_id)
        try:
            action = recording_actions(revision.task_type).cancel
            row = action(
                db,
                session_id=session_id,
                session_task_id=task_id,
                recording_id=recording_id,
                attempt_id=body.attempt_id,
            )
            return view(row, session_id, task_id)
        except ValueError as exc:
            conflict(exc)


def _preflight_upload(db, session_id, task_id, attempt_id, recording_id):
    with db.begin():
        task, _, revision = task_row(db, session_id, task_id)
        attempt = db.get(Attempt, attempt_id)
        row = db.get(Recording, recording_id)
        owner = db.get(AssessmentSession, session_id)
        if (
            owner.status != "IN_PROGRESS"
            or revision.task_type not in RECORDINGS
            or task.current_attempt_id != attempt_id
            or attempt is None
            or attempt.status != "OPEN"
            or row is None
            or row.attempt_id != attempt_id
            or row.status not in ("STARTED", "SAVED")
        ):
            raise HTTPException(409, "Recording is not available for upload")
        expected = None
        if revision.task_type == "dialogue" and row.status == "STARTED":
            repo = dialogue_assessment.repository(db, session_id, task_id, attempt_id)
            try:
                expected = repo.operation()
            except ValueError as exc:
                conflict(exc)
            if not expected or expected.media_id != recording_id or expected.stopped:
                raise HTTPException(409, "Stale upload")
        return RECORDINGS[revision.task_type].inspect_audio, row.sha256, expected


def _persist_upload(
    db,
    session_id,
    task_id,
    attempt_id,
    recording_id,
    credential_id,
    ref,
    sha,
    media_type,
    store,
    audio_info,
    expected_operation,
):
    with db.begin():
        db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
        confirm_write_access(db, session_id, credential_id)
        _, _, revision = task_row(db, session_id, task_id)
        try:
            handler = recording_actions(revision.task_type)
            extra = (
                {"duration_seconds": audio_info.duration_seconds} if handler.inspect_audio else {}
            )
            if revision.task_type == "dialogue":
                extra = {"audio_info": audio_info, "expected_operation": expected_operation}
            row = handler.save(
                db,
                session_id=session_id,
                session_task_id=task_id,
                attempt_id=attempt_id,
                recording_id=recording_id,
                storage_ref=ref,
                sha256=sha,
                media_type=media_type,
                store=store,
                **extra,
            )
            return view(row, session_id, task_id)
        except ValueError as exc:
            conflict(exc)


@router.post("/recordings/{recording_id}/content")
async def upload(
    session_id: UUID,
    task_id: UUID,
    recording_id: UUID,
    request: Request,
    attempt_id: UUID = attempt_header,
    _auth: UUID = write_auth,
    db: Session = write_db,
    store: RecordingStore = recording_store,
):
    # Authentication and a short preflight precede body consumption; the commit rechecks both.
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if not re.fullmatch(r"audio/[a-z0-9][a-z0-9!#$&^_.+\-]*", media_type):
        raise HTTPException(422, "An audio media type is required")
    needs_inspection, existing_digest, expected_operation = await run_in_threadpool(
        _preflight_upload, db, session_id, task_id, attempt_id, recording_id
    )
    digest = hashlib.sha256()
    file, path = await run_in_threadpool(store.staging_file)
    size = 0
    audio_tools = AudioTools() if needs_inspection else None
    try:
        with file:
            async for chunk in request.stream():
                if chunk:
                    size += len(chunk)
                    if audio_tools is not None and size > audio_tools.max_input_bytes:
                        raise HTTPException(413, detail={"code": "AUDIO_RESOURCE_LIMIT"})
                    await run_in_threadpool(file.write, chunk)
                    digest.update(chunk)
            if not size:
                if audio_tools is not None:
                    raise HTTPException(422, detail={"code": "AUDIO_UNRECOGNIZED"})
                raise HTTPException(422, "Recording is empty")
            await run_in_threadpool(file.flush)
            await run_in_threadpool(os.fsync, file.fileno())
        sha = digest.hexdigest()
        if needs_inspection and existing_digest is not None and sha != existing_digest:
            raise HTTPException(409, "Recording upload conflicts")
        audio_info = None
        if needs_inspection:
            try:
                audio_info = await run_in_threadpool(inspect_audio, path, audio_tools)
            except AudioError as exc:
                if exc.code in {
                    "AUDIO_UNRECOGNIZED",
                    "AUDIO_NO_STREAM",
                    "AUDIO_METADATA_INCOMPLETE",
                    "AUDIO_DECODE_FAILED",
                    "AUDIO_STREAM_CORRUPT",
                }:
                    status, code = 422, exc.code
                elif exc.code == "AUDIO_RESOURCE_LIMIT":
                    status, code = 413, exc.code
                elif exc.code == "AUDIO_TOOL_TIMEOUT":
                    status, code = 504, exc.code
                elif exc.code == "AUDIO_TOOL_UNAVAILABLE":
                    status, code = 503, exc.code
                else:
                    status = 500
                    code = (
                        "AUDIO_TOOL_FAILED"
                        if exc.code == "AUDIO_TOOL_FAILED"
                        else "AUDIO_INSPECTION_FAILED"
                    )
                raise HTTPException(status, detail={"code": code}) from exc
        try:
            ref = await run_in_threadpool(store.commit, path, sha)
        except ValueError as exc:
            raise HTTPException(409, "Recording storage integrity failure") from exc
        return await run_in_threadpool(
            _persist_upload,
            db,
            session_id,
            task_id,
            attempt_id,
            recording_id,
            _auth,
            ref,
            sha,
            media_type,
            store,
            audio_info,
            expected_operation,
        )
    finally:
        path.unlink(missing_ok=True)


@router.get("/recordings")
def list_recordings(
    session_id: UUID,
    task_id: UUID,
    response: Response,
    _auth: UUID = read_auth,
    db: Session = read_db,
):
    task, _, revision = task_row(db, session_id, task_id)
    if revision.task_type not in RECORDINGS:
        raise HTTPException(404, "Recordings not available")
    rows = (
        []
        if task.current_attempt_id is None
        else db.scalars(
            select(Recording)
            .where(Recording.attempt_id == task.current_attempt_id)
            .order_by(Recording.recording_id)
        ).all()
    )
    response.headers["Cache-Control"] = "no-store"
    return [view(row, session_id, task_id) for row in rows]


@router.get("/recordings/{recording_id}/content")
def recording_content(
    session_id: UUID,
    task_id: UUID,
    recording_id: UUID,
    _auth: UUID = read_auth,
    db: Session = read_db,
    store: RecordingStore = recording_store,
):
    task, _, revision = task_row(db, session_id, task_id)
    row = db.scalar(
        select(Recording)
        .join(Attempt, Attempt.attempt_id == Recording.attempt_id)
        .where(
            Recording.recording_id == recording_id,
            Attempt.session_task_id == task.session_task_id,
            Recording.status == "SAVED",
        )
    )
    if (
        revision.task_type not in RECORDINGS
        or row is None
        or (revision.task_type == "dialogue" and row.attempt_id != task.current_attempt_id)
    ):
        raise HTTPException(404, "Recording not found")
    try:
        data = store.read(row.storage_ref, row.sha256)
    except ValueError as exc:
        raise HTTPException(404, "Recording unavailable") from exc
    return Response(data, media_type=row.media_type, headers={"Cache-Control": "no-store"})


def _submit_recording(db, session_id, task_id, body, credential_id, store, handler):
    with db.begin():
        db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
        confirm_write_access(db, session_id, credential_id)
        task_row(db, session_id, task_id)
        try:
            row = handler(
                db, session_id=session_id, session_task_id=task_id, store=store, **body.model_dump()
            )
            return {
                "submission_id": row.submission_id,
                "attempt_id": row.attempt_id,
                "status": "ACCEPTED",
            }
        except ValueError as exc:
            conflict(exc)


@router.post("/submissions/repetition")
def submit(
    session_id: UUID,
    task_id: UUID,
    body: RecordingSubmit,
    _auth: UUID = write_auth,
    db: Session = write_db,
    store: RecordingStore = recording_store,
):
    return _submit_recording(db, session_id, task_id, body, _auth, store, submit_repetition)


@router.post("/submissions/qa")
def submit_qa_answer(
    session_id: UUID,
    task_id: UUID,
    body: RecordingSubmit,
    _auth: UUID = write_auth,
    db: Session = write_db,
    store: RecordingStore = recording_store,
):
    return _submit_recording(db, session_id, task_id, body, _auth, store, submit_qa)


@router.post("/submissions/dialogue")
def submit_dialogue_answer(
    session_id: UUID,
    task_id: UUID,
    body: FinishRequest,
    _auth: UUID = write_auth,
    db: Session = write_db,
    store: RecordingStore = recording_store,
):
    return _submit_recording(db, session_id, task_id, body, _auth, store, submit_dialogue)


@router.post("/submissions/speaking")
def submit_speaking_answer(
    session_id: UUID,
    task_id: UUID,
    body: FinishRequest,
    _auth: UUID = write_auth,
    db: Session = write_db,
    store: RecordingStore = recording_store,
):
    return _submit_recording(db, session_id, task_id, body, _auth, store, speaking.submit_speaking)
