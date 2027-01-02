"""Teacher diagnostics and explicit retry for post-submission evaluations."""

import logging
import re
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.api.db import get_db
from app.api.teacher_auth import Identity, require_teacher
from app.evaluation import speaking_qwen_contract, speaking_qwen_worker, worker
from app.evaluation.models import EvaluationJob
from app.evaluation.speaking_asr_models import SpeakingFormalASRAttempt, SpeakingFormalASROperation
from app.sessions.assessment_session import (
    TEACHER_MANAGEMENT_SCOPE,
    AssessmentSession,
    Attempt,
    SessionTask,
)
from app.sessions.close_manifest import CloseManifestEntry
from app.sessions.submission import Submission

router = APIRouter(prefix="/teacher/sessions/{session_id}/evaluation")
db_dependency = Depends(get_db)
teacher_dependency = Depends(require_teacher)
LOG = logging.getLogger(__name__)
_RETRYABLE = {"FAILED", "INVALID", "UNKNOWN"}
_ACTIVE_SESSION = {"IN_PROGRESS", "INPUT_CLOSED"}
_IDENTITY = re.compile(r"[A-Za-z0-9_.-]{1,80}")
_SAFE_ERRORS = frozenset(
    [
        "SUPERSEDED",
        "TEMPORARY_FAILURE",
        "EXTERNAL_OUTCOME_UNKNOWN",
        "LEASE_EXPIRED_OUTCOME_UNKNOWN",
        "INVALID_RESULT",
        "INPUT_IDENTITY_CONFLICT",
        "INPUT_RESOLUTION_FAILED",
        "EVALUATION_PREPARATION_FAILED",
        "EVALUATION_CONTRACT_UNAVAILABLE",
        "EVALUATION_ADAPTER_UNAVAILABLE",
        "EVALUATION_REQUIRES_SEGMENT_COORDINATOR",
        "ASR_NO_TEXT_NOT_ACCEPTED",
        "ASR_UNCONFIRMED_RESULT",
        "ASR_INVALID_RESPONSE",
        "ASR_CREDENTIALS_MISSING",
        "ASR_AUTHENTICATION",
        "ASR_PERMISSION",
        "ASR_QUOTA",
        "ASR_RATE_LIMIT",
        "ASR_MODEL_UNAVAILABLE",
        "ASR_REQUEST_REJECTED",
        "ASR_AUDIO_INCOMPATIBLE",
        "ISE_INVALID_CONTRACT",
        "ISE_CREDENTIALS_MISSING",
        "ISE_AUDIO_INCOMPATIBLE",
        "ISE_PROVIDER_ERROR",
        "ISE_REJECTED",
        "LLM_ASR_INPUT_INVALID",
        "LLM_INSUFFICIENT_EVIDENCE",
        "LLM_PROVIDER_UNAVAILABLE",
        "LLM_CONTRACT_UNAVAILABLE",
        "LLM_CREDENTIALS_MISSING",
        "LLM_AUTHENTICATION",
        "LLM_PERMISSION",
        "LLM_QUOTA",
        "LLM_RATE_LIMIT",
        "LLM_MODEL_UNAVAILABLE",
        "LLM_REQUEST_REJECTED",
        "AUDIO_UNAVAILABLE",
        "AUDIO_MISSING",
        "AUDIO_DIGEST_MISMATCH",
        "AUDIO_TOOL_VERSION_MISMATCH",
        "AUDIO_TOOL_UNAVAILABLE",
        "AUDIO_TOOL_TIMEOUT",
        "AUDIO_TOOL_FAILED",
        "AUDIO_RESOURCE_LIMIT",
        "AUDIO_UNRECOGNIZED",
        "AUDIO_NO_STREAM",
        "AUDIO_METADATA_INCOMPLETE",
        "AUDIO_DECODE_FAILED",
        "AUDIO_STREAM_CORRUPT",
        "AUDIO_STORAGE_INVALID",
        "AUDIO_OUTPUT_MISMATCH",
        "AUDIO_CONVERSION_FAILED",
        "ACOUSTIC_AUDIO_INVALID",
        "ACOUSTIC_AUDIO_UNAVAILABLE",
        "ACOUSTIC_CONTRACT_UNAVAILABLE",
    ]
)


class RetryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_attempts: int = Field(strict=True, ge=1)
    accept_unknown: StrictBool = False


class OperationView(BaseModel):
    status: str
    error_code: str | None
    attempts: int
    allowed_actions: list[Literal["RETRY"]]
    retry_requires_accept_unknown: bool


class SegmentView(OperationView):
    operation_id: UUID
    segment_id: UUID
    position: int


class JobView(OperationView):
    session_task_id: UUID
    paper_entry_id: UUID
    submission_id: UUID
    job_id: UUID
    requirement_index: int
    source: str
    version: str
    segments: list[SegmentView]


class EvaluationView(BaseModel):
    session_id: UUID
    status: str
    jobs: list[JobView]


class RetryAccepted(BaseModel):
    job_id: UUID
    operation_id: UUID | None
    status: Literal["WAITING"] = "WAITING"


def _owner(db, session_id, *, lock=False):
    query = select(AssessmentSession).where(
        AssessmentSession.session_id == session_id,
        AssessmentSession.scope == TEACHER_MANAGEMENT_SCOPE,
    )
    owner = db.scalar(query.with_for_update() if lock else query)
    if owner is None:
        raise HTTPException(404, "Session not found")
    return owner


def _job_rows(session_id):
    return (
        select(EvaluationJob, Submission.session_task_id)
        .join(Submission, Submission.submission_id == EvaluationJob.submission_id)
        .join(SessionTask, SessionTask.session_task_id == Submission.session_task_id)
        .where(SessionTask.session_id == session_id)
    )


def _segment_rows():
    op = SpeakingFormalASROperation
    attempts = (
        select(func.count())
        .where(SpeakingFormalASRAttempt.operation_id == op.operation_id)
        .correlate(op)
        .scalar_subquery()
    )
    return select(op, attempts)


def _is_segment_asr(job):
    return (job.requirement.get("source"), job.requirement.get("version")) == (
        speaking_qwen_contract.SOURCE,
        speaking_qwen_contract.VERSION,
    )


def _can_retry(status, attempts, eligible):
    return eligible and attempts > 0 and status in _RETRYABLE


def _segment_eligible(job):
    return _is_segment_asr(job) and job.status in (_RETRYABLE | {"WAITING"})


def _operation_view(row, attempts, eligible):
    retry = _can_retry(row.status, attempts, eligible)
    return {
        "status": row.status,
        "error_code": (
            row.error_code
            if row.error_code in _SAFE_ERRORS or row.error_code is None
            else "UNCLASSIFIED_ERROR"
        ),
        "attempts": attempts,
        "allowed_actions": ["RETRY"] if retry else [],
        "retry_requires_accept_unknown": retry and row.status == "UNKNOWN",
    }


def _public_identity(value):
    return value if isinstance(value, str) and _IDENTITY.fullmatch(value) else "UNAVAILABLE"


@router.get("", response_model=EvaluationView)
def evaluation_status(
    session_id: UUID,
    response: Response,
    db: Session = db_dependency,
    _: Identity = teacher_dependency,
):
    response.headers["Cache-Control"] = "no-store"
    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    owner = _owner(db, session_id)
    query = _job_rows(session_id)
    if owner.status in ("IN_PROGRESS", "TERMINATED"):
        query = query.join(Attempt, Attempt.attempt_id == Submission.attempt_id).where(
            SessionTask.current_attempt_id == Submission.attempt_id, Attempt.status == "SEALED"
        )
    else:
        query = query.join(
            CloseManifestEntry,
            CloseManifestEntry.submission_id == Submission.submission_id,
        ).where(CloseManifestEntry.session_id == session_id)
    rows = db.execute(
        query.order_by(Submission.session_task_id, EvaluationJob.requirement_index)
    ).all()
    segment_jobs = [job.job_id for job, _ in rows if _is_segment_asr(job)]
    segments = {}
    if segment_jobs:
        op = SpeakingFormalASROperation
        for segment, count in db.execute(
            _segment_rows().where(op.job_id.in_(segment_jobs)).order_by(op.position)
        ):
            segments.setdefault(segment.job_id, []).append((segment, count))

    active = owner.status in _ACTIVE_SESSION
    jobs = [
        JobView(
            **_operation_view(job, job.attempts, active and not _is_segment_asr(job)),
            session_task_id=task_id,
            paper_entry_id=job.paper_entry_id,
            submission_id=job.submission_id,
            job_id=job.job_id,
            requirement_index=job.requirement_index,
            source=_public_identity(job.requirement.get("source")),
            version=_public_identity(job.requirement.get("version")),
            segments=[
                SegmentView(
                    **_operation_view(op, count, active and _segment_eligible(job)),
                    operation_id=op.operation_id,
                    segment_id=op.segment_id,
                    position=op.position,
                )
                for op, count in segments.get(job.job_id, ())
            ],
        )
        for job, task_id in rows
    ]
    return EvaluationView(session_id=session_id, status=owner.status, jobs=jobs)


def _retry(db, session_id, job_id, body, actor, operation_id=None):
    with db.begin():
        owner = _owner(db, session_id, lock=True)
        if db.execute(_job_rows(session_id).where(EvaluationJob.job_id == job_id)).first() is None:
            raise HTTPException(404, "Evaluation job not found")
        if (
            operation_id is not None
            and db.scalar(
                select(SpeakingFormalASROperation.operation_id).where(
                    SpeakingFormalASROperation.operation_id == operation_id,
                    SpeakingFormalASROperation.job_id == job_id,
                )
            )
            is None
        ):
            raise HTTPException(404, "Evaluation operation not found")
        context = worker._lock_job_context(db, job_id)
        if context is None or not context[2] or owner.status not in _ACTIVE_SESSION:
            raise HTTPException(409, "Evaluation target is no longer eligible")
        job = context[0]
        if operation_id is None:
            if _is_segment_asr(job):
                raise HTTPException(409, "Speaking ASR requires a segment operation")
            target, attempts = job, job.attempts
        else:
            if not _segment_eligible(job):
                raise HTTPException(409, "Evaluation operation is no longer eligible")
            op = SpeakingFormalASROperation
            target, attempts = db.execute(
                _segment_rows().where(op.operation_id == operation_id).with_for_update(of=op)
            ).one()
        if attempts != body.expected_attempts or not _can_retry(target.status, attempts, True):
            raise HTTPException(409, "Evaluation state changed; refresh diagnostics")
        if target.status == "UNKNOWN" and not body.accept_unknown:
            raise HTTPException(409, "Unknown external outcome requires explicit acknowledgment")
        if operation_id is None:
            worker.authorize_retry(db, job_id, accept_unknown=body.accept_unknown)
        else:
            speaking_qwen_worker.authorize_retry(
                db, operation_id, accept_unknown=body.accept_unknown
            )
    LOG.info(
        "Evaluation retry authorized teacher=%s session=%s job=%s operation=%s attempts=%s",
        actor.user_id,
        session_id,
        job_id,
        operation_id,
        attempts,
    )
    return RetryAccepted(job_id=job_id, operation_id=operation_id)


@router.post("/jobs/{job_id}/retry", response_model=RetryAccepted, status_code=202)
def retry_job(
    session_id: UUID,
    job_id: UUID,
    body: RetryRequest,
    db: Session = db_dependency,
    actor: Identity = teacher_dependency,
):
    return _retry(db, session_id, job_id, body, actor)


@router.post(
    "/jobs/{job_id}/segments/{operation_id}/retry", response_model=RetryAccepted, status_code=202
)
def retry_segment(
    session_id: UUID,
    job_id: UUID,
    operation_id: UUID,
    body: RetryRequest,
    db: Session = db_dependency,
    actor: Identity = teacher_dependency,
):
    return _retry(db, session_id, job_id, body, actor, operation_id)
