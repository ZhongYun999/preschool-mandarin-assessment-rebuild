"""Read-only projections of persisted teacher scoring facts."""

import math
import re
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session
from sqlalchemy.sql import ColumnElement

from app.api.teacher_api import get_db
from app.api.teacher_auth import require_scoring_access
from app.evaluation.models import EvaluationJob
from app.papers.paper import EvaluationPlan, Paper, PaperEntry
from app.participants.models import Participant
from app.scoring.models import (
    AutomaticPaperScore,
    AutomaticTaskScore,
    FinalScoreResult,
    PendingReview,
    ReviewDecision,
    ReviewedPaperScore,
)
from app.scoring.result_query import (
    formal_task_rows,
    frozen_paper_grades,
    paper_has_grade,
    session_result_query,
)
from app.scoring.review_policy import PolicyUndetermined, sample_task, validate_policy
from app.sessions.assessment_session import AssessmentSession, SessionTask
from app.sessions.close_manifest import CloseManifest, CloseManifestEntry
from app.sessions.submission import Submission
from app.taskbank.import_service import SLOT_COLUMNS
from app.taskbank.models import TaskRevision

router = APIRouter(prefix="/teacher", dependencies=[Depends(require_scoring_access)])
db_dependency = Depends(get_db)


class ParticipantIdentity(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    participant_id: UUID
    participant_code: str
    name: str


class ResultParticipant(ParticipantIdentity):
    grade_level: str | None
    age: int | None
    gender: str | None
    kindergarten: str | None
    class_name: str | None


class SessionValidity(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    valid: bool
    invalidated_at: datetime | None
    invalidated_by: UUID | None
    invalid_reason: str | None


class SessionSummary(SessionValidity):
    participant: ResultParticipant | None
    session_id: UUID
    paper_id: UUID
    paper_name: str
    assessment_grade_level: str | None
    assessment_grade_levels: list[str]
    status: str
    created_at: datetime
    progress: str
    plugin_id: str | None
    plugin_version: str | None
    ready: bool
    automatic_total_score: int | float | None
    final_total_score: int | float | None
    final_total_score_percent: int | float | None
    final_level: str | None
    task_type_scores: dict[str, int | float | None]


class SessionPage(BaseModel):
    items: list[SessionSummary]
    total: int
    limit: int
    offset: int


class SafeResult(BaseModel):
    value: Any | None
    redacted: bool


class ScoreView(BaseModel):
    score_id: UUID
    result: SafeResult


class SourceView(BaseModel):
    index: int
    source: str
    version: str
    status: str
    job_id: UUID | None
    error_code: str | None


class DecisionView(BaseModel):
    decision_id: UUID
    revision: int
    action: str
    override_value: SafeResult | None
    effective_result: SafeResult | None


class TaskView(BaseModel):
    session_task_id: UUID
    paper_entry_id: UUID
    position: int
    task_type: str
    submission_id: UUID | None
    evaluations: list[SourceView]
    automatic_score_status: str
    automatic_score: ScoreView | None
    review_id: UUID | None
    review_reason: str | None
    review_status: str | None
    review_qualification: str | None
    latest_decision: DecisionView | None
    effective_score: SafeResult | None
    history: list[DecisionView]


class PaperScoreView(BaseModel):
    score_id: UUID
    revision: int | None
    result: SafeResult


class ScoringView(SessionValidity):
    participant: ParticipantIdentity | None
    session_id: UUID
    status: str
    manifest_id: UUID | None
    plugin_id: str | None
    plugin_version: str | None
    progress: str
    blockers: list[str]
    diagnostics: list[str]
    tasks: list[TaskView]
    automatic_paper_score: PaperScoreView | None
    review_preview: PaperScoreView | None
    expected_review_revision: int


class ReviewsView(SessionValidity):
    session_id: UUID
    manifest_id: UUID | None
    tasks: list[TaskView]
    preview: PaperScoreView | None
    expected_review_revision: int
    blockers: list[str]
    diagnostics: list[str]


class ResultTaskContent(BaseModel):
    prompt_text: str
    guide_text: str | None
    material_description: str | None
    reference_text: str | None
    images: dict[str, str]


class ResultTask(BaseModel):
    session_task_id: UUID
    paper_entry_id: UUID
    task_code: str
    task_revision_id: UUID
    grade_level: str
    position: int
    task_type: str
    content: ResultTaskContent
    submission_id: UUID
    automatic_score: ScoreView
    automatic_dimensions: dict[str, int | float] | None
    effective_score: SafeResult
    adopted_score: int | float | None
    adoption: Literal["AUTO", "CONFIRM", "OVERRIDE"]
    review_decision_id: UUID | None
    review_revision: int | None
    review_decision: DecisionView | None


class ResultView(SessionSummary):
    result_id: UUID | None = None
    manifest_id: UUID | None = None
    paper_score: PaperScoreView | None = None
    tasks: list[ResultTask] = Field(default_factory=list)


# Only recognized score fields and specified categorical values are exposed.
_SAFE_FIELDS = frozenset(
    {
        "score",
        "total",
        "adjusted",
        "scores",
        "dimensions",
        "dimension_scores",
        "accuracy",
        "fluency",
        "completeness",
        "grammar",
        "semantic",
        "pragmatic",
        "weight",
        "weighted_score",
        "total_score",
        "total_score_percent",
        "task_type_summaries",
        "base_score",
        "ise_total_score",
        "replay_count",
        "excess_replay_count",
        "total_excess_replay_count",
        "replay_deduction",
        "turns",
        "position",
        "support",
        "effective_help_count",
        "applied_deduction",
        "base_expression_naturalness_score",
        "content_coherence_score",
        "speech_clarity_fluency_score",
        "vocabulary_grammar_score",
        "expression_naturalness_independence_score",
        "grammar_score",
        "semantic_score",
        "pragmatic_score",
        "completeness_score",
        "participation_interaction_score",
        "relevance_pragmatics_score",
    }
)
RESULT_LEVELS = ("优秀", "良好", "合格", "不合格")
RESULT_TASK_TYPES = ("instruction", "repetition", "qa", "speaking", "dialogue")
_SAFE_LABELS = {"level": RESULT_LEVELS, "task_type": RESULT_TASK_TYPES}
_SAFE_ERRORS = frozenset(
    {
        "SUPERSEDED",
        "EXTERNAL_OUTCOME_UNKNOWN",
        "INVALID_RESULT",
        "LEASE_EXPIRED_OUTCOME_UNKNOWN",
        "TEMPORARY_FAILURE",
        "INPUT_IDENTITY_CONFLICT",
        "ASR_NO_TEXT_NOT_ACCEPTED",
        "EVALUATION_CONTRACT_UNAVAILABLE",
    }
)
_IDENTITY = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")


def _project(value):
    if type(value) in (int, float) and (type(value) is int or math.isfinite(value)):
        return value, False
    if isinstance(value, list):
        parts = [_project(v) for v in value]
        return [v for v, _ in parts], any(redacted for _, redacted in parts)
    if isinstance(value, dict):
        output, redacted = {}, False
        for key, item in value.items():
            if key in _SAFE_LABELS:
                if isinstance(item, str) and item in _SAFE_LABELS[key]:
                    output[key] = item
                else:
                    redacted = True
                continue
            if key == "is_correct":
                if type(item) is bool:
                    output[key] = item
                else:
                    redacted = True
                continue
            if key not in _SAFE_FIELDS:
                redacted = True
                continue
            output[key], hidden = _project(item)
            redacted |= hidden
        return output, redacted
    return None, True


def safe(value):
    projected, redacted = _project(value)
    return SafeResult(value=projected, redacted=redacted)


def score_view(score):
    return None if score is None else ScoreView(score_id=score.score_id, result=safe(score.result))


def paper_view(score):
    return (
        None
        if score is None
        else PaperScoreView(
            score_id=score.score_id,
            revision=score.revision if isinstance(score, ReviewedPaperScore) else None,
            result=safe(score.result),
        )
    )


def decision_view(decision):
    return (
        None
        if decision is None
        else DecisionView(
            decision_id=decision.decision_id,
            revision=decision.revision,
            action=decision.action,
            override_value=safe(decision.override_value)
            if decision.override_value is not None
            else None,
            effective_result=safe(decision.effective_result)
            if decision.effective_result is not None
            else None,
        )
    )


def readonly_snapshot(db: Session) -> None:
    # Keep a coherent view across the projection queries and prevent writes.
    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))


def owner_or_404(db, sid):
    owner = db.get(AssessmentSession, sid)
    if owner is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return owner


FilterText = Annotated[str, Field(pattern=r"^[^\x00]*$")]


ValidityFilter = Literal["ALL", "VALID", "INVALID"]


class SessionFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["IN_PROGRESS", "INPUT_CLOSED", "COMPLETED", "TERMINATED"] | None = None
    participant_id: UUID | None = None
    participant_code: FilterText | None = None
    name: FilterText | None = None
    kindergarten: FilterText | None = None
    class_name: FilterText | None = None
    grade_level: FilterText | None = None
    assessment_grade_level: FilterText | None = None
    paper_id: UUID | None = None
    created_from: AwareDatetime | None = None
    created_to: AwareDatetime | None = None
    validity: ValidityFilter = "ALL"

    def conditions(self) -> list[ColumnElement[bool]]:
        if (
            self.created_from is not None
            and self.created_to is not None
            and self.created_from > self.created_to
        ):
            raise HTTPException(422, "Invalid session creation time range")
        filters = [
            column == value
            for column, value in (
                (
                    Participant.participant_code,
                    self.participant_code.strip() if self.participant_code is not None else None,
                ),
                (Participant.kindergarten, self.kindergarten),
                (Participant.class_name, self.class_name),
                (Participant.grade_level, self.grade_level),
                (AssessmentSession.paper_id, self.paper_id),
                (AssessmentSession.participant_id, self.participant_id),
                (AssessmentSession.status, self.status),
            )
            if value is not None
        ]
        if self.name is not None:
            filters.append(Participant.name.contains(self.name, autoescape=True))
        if self.assessment_grade_level is not None:
            filters.append(paper_has_grade(self.assessment_grade_level))
        if self.created_from is not None:
            filters.append(AssessmentSession.created_at >= self.created_from)
        if self.created_to is not None:
            filters.append(AssessmentSession.created_at < self.created_to)
        if self.validity == "VALID":
            filters.append(AssessmentSession.invalidated_at.is_(None))
        elif self.validity == "INVALID":
            filters.append(AssessmentSession.invalidated_at.is_not(None))
        return filters


class SessionQueryFilters(SessionFilters):
    model_config = ConfigDict(extra="ignore")


class SessionListFilters(SessionQueryFilters):
    limit: int = Field(default=50, ge=1, le=100)
    offset: int = Field(default=0, ge=0)


@router.get("/sessions", response_model=SessionPage)
def sessions(
    response: Response,
    filters: Annotated[SessionListFilters, Query()],
    db: Session = db_dependency,
):
    conditions = filters.conditions()
    readonly_snapshot(db)
    response.headers["Cache-Control"] = "no-store"
    return session_page(db, filters=conditions, limit=filters.limit, offset=filters.offset)


def _number(value):
    return value if type(value) is int or (type(value) is float and math.isfinite(value)) else None


def _paper_total(result: dict) -> int | float | None:
    return _number(result.get("total_score", result.get("total")))


def session_summary(row, grades: list[str]) -> SessionSummary:
    owner, paper = row.AssessmentSession, row.Paper
    ready = row.FinalScoreResult is not None
    automatic = row.AutomaticPaperScore
    adopted = row.ReviewedPaperScore or automatic
    payload = adopted.result if adopted is not None else {}
    score_items = payload.get("task_type_summaries")
    scores = {}
    if isinstance(score_items, list):
        scores = {
            item["task_type"]: _number(item.get("score"))
            for item in score_items
            if isinstance(item, dict) and item.get("task_type") in _SAFE_LABELS["task_type"]
        }
    level = payload.get("level")
    return SessionSummary(
        **SessionValidity.model_validate(owner).model_dump(),
        participant=row.Participant,
        session_id=owner.session_id,
        paper_id=owner.paper_id,
        paper_name=paper.name,
        assessment_grade_level=grades[0] if len(grades) == 1 else None,
        assessment_grade_levels=grades,
        status=owner.status,
        created_at=owner.created_at,
        progress="COMPLETED"
        if ready
        else "TERMINATED"
        if owner.status == "TERMINATED"
        else "WAITING_REVIEW"
        if row.waiting_review
        else "PROCESSING"
        if row.input_closed
        else "IN_PROGRESS",
        plugin_id=adopted.plugin_id if adopted is not None else paper.scoring_plugin_id,
        plugin_version=adopted.plugin_version
        if adopted is not None
        else paper.scoring_plugin_version,
        ready=ready,
        automatic_total_score=_paper_total(automatic.result) if automatic is not None else None,
        final_total_score=_paper_total(payload),
        final_total_score_percent=_number(payload.get("total_score_percent")),
        final_level=level if level in _SAFE_LABELS["level"] else None,
        task_type_scores={
            task_type: scores.get(task_type) for task_type in _SAFE_LABELS["task_type"]
        },
    )


def session_page(
    db: Session,
    *,
    participant_id: UUID | None = None,
    limit: int,
    offset: int,
    filters: tuple[ColumnElement[bool], ...] | list[ColumnElement[bool]] = (),
) -> SessionPage:
    conditions = list(filters)
    if participant_id is not None:
        conditions.append(AssessmentSession.participant_id == participant_id)
    count = (
        select(func.count())
        .select_from(AssessmentSession)
        .outerjoin(Participant, Participant.participant_id == AssessmentSession.participant_id)
        .where(*conditions)
    )
    rows = db.execute(
        session_result_query()
        .where(*conditions)
        .order_by(AssessmentSession.created_at.desc(), AssessmentSession.session_id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    grades = frozen_paper_grades(db, {row.Paper.paper_id for row in rows})
    return SessionPage(
        items=[session_summary(row, grades.get(row.Paper.paper_id, [])) for row in rows],
        total=db.scalar(count),
        limit=limit,
        offset=offset,
    )


def _policy_status(policy, entries, types):
    # The persisted plan does not declare every registered plugin task type.
    # Validate syntax and known paper entries; do not claim unknown type keys
    # have been verified against an unavailable production registry.
    extra_types = (
        set(policy.get("task_type_ratios", {}))
        if isinstance(policy, dict) and isinstance(policy.get("task_type_ratios", {}), dict)
        else set()
    )
    try:
        validate_policy(
            policy,
            task_types=types | extra_types,
            paper_entry_ids={str(e.paper_entry_id) for e in entries},
        )
    except (PolicyUndetermined, TypeError):
        return "UNINTERPRETABLE"
    return "UNVERIFIED_TYPES" if extra_types - types else "VALID"


def _snapshot(db, sid):
    owner = owner_or_404(db, sid)
    paper = db.get(Paper, owner.paper_id)
    manifest = db.scalar(select(CloseManifest).where(CloseManifest.session_id == sid))
    rows = db.execute(
        select(SessionTask, PaperEntry, TaskRevision, EvaluationPlan)
        .join(PaperEntry, PaperEntry.paper_entry_id == SessionTask.paper_entry_id)
        .join(TaskRevision, TaskRevision.task_revision_id == PaperEntry.task_revision_id)
        .outerjoin(EvaluationPlan, EvaluationPlan.paper_entry_id == PaperEntry.paper_entry_id)
        .where(SessionTask.session_id == sid)
        .order_by(PaperEntry.position, PaperEntry.paper_entry_id)
    ).all()
    mid = manifest.manifest_id if manifest else None
    frozen = (
        {
            x.session_task_id: x
            for x in db.scalars(
                select(CloseManifestEntry).where(CloseManifestEntry.manifest_id == mid)
            )
        }
        if mid
        else {}
    )
    scores = (
        {
            x.session_task_id: x
            for x in db.scalars(
                select(AutomaticTaskScore).where(AutomaticTaskScore.manifest_id == mid)
            )
        }
        if mid
        else {}
    )
    pending = (
        {
            x.session_task_id: x
            for x in db.scalars(select(PendingReview).where(PendingReview.manifest_id == mid))
        }
        if mid
        else {}
    )
    decisions = (
        list(
            db.scalars(
                select(ReviewDecision)
                .where(ReviewDecision.manifest_id == mid)
                .order_by(ReviewDecision.revision)
            )
        )
        if mid
        else []
    )
    histories = {}
    for decision in decisions:
        histories.setdefault(decision.session_task_id, []).append(decision)
    previews = (
        list(
            db.scalars(
                select(ReviewedPaperScore)
                .where(ReviewedPaperScore.manifest_id == mid)
                .order_by(ReviewedPaperScore.revision.desc())
            )
        )
        if mid
        else []
    )
    automatic_paper = (
        db.scalar(select(AutomaticPaperScore).where(AutomaticPaperScore.manifest_id == mid))
        if mid
        else None
    )
    policy_status = _policy_status(
        owner.review_policy, [r[1] for r in rows], {r[2].task_type for r in rows}
    )
    blockers, diagnostics = set(), set()
    if not manifest:
        blockers.add("INPUT_NOT_CLOSED")
    if policy_status == "UNINTERPRETABLE":
        blockers.add("REVIEW_POLICY_UNINTERPRETABLE")
    elif policy_status == "UNVERIFIED_TYPES":
        diagnostics.add("REVIEW_POLICY_UNVERIFIED")
    tasks = []
    for task, entry, revision, plan in rows:
        manifest_entry = frozen.get(task.session_task_id)
        submission_id = manifest_entry.submission_id if manifest_entry else None
        if not manifest and task.current_attempt_id:
            submission_id = db.scalar(
                select(Submission.submission_id).where(
                    Submission.attempt_id == task.current_attempt_id,
                    Submission.session_task_id == task.session_task_id,
                )
            )
        jobs = (
            list(
                db.scalars(
                    select(EvaluationJob).where(
                        EvaluationJob.submission_id == submission_id,
                        EvaluationJob.paper_entry_id == entry.paper_entry_id,
                    )
                )
            )
            if submission_id
            else []
        )
        job_by_index = {j.requirement_index: j for j in jobs}
        sources = []
        if manifest and plan is None:
            blockers.add("EVALUATION_PLAN_MISSING")
        for index, requirement in enumerate(plan.requirements if plan else []):
            job = job_by_index.get(index)
            source = requirement.get("source")
            version = requirement.get("version")
            source = (
                source if isinstance(source, str) and _IDENTITY.fullmatch(source) else "UNAVAILABLE"
            )
            version = (
                version
                if isinstance(version, str) and _IDENTITY.fullmatch(version)
                else "UNAVAILABLE"
            )
            state = (
                "CONTRACT_MISMATCH"
                if job and job.requirement != requirement
                else job.status
                if job
                else "MISSING"
            )
            if manifest and state != "READY":
                blockers.add("EVALUATION_" + state)
            sources.append(
                SourceView(
                    index=index,
                    source=source,
                    version=version,
                    status=state,
                    job_id=job.job_id if job else None,
                    error_code=job.error_code if job and job.error_code in _SAFE_ERRORS else None,
                )
            )
        score = scores.get(task.session_task_id)
        if manifest and score is None:
            blockers.add("AUTOMATIC_TASK_SCORE_PENDING")
        selected = pending.get(task.session_task_id)
        history = histories.get(task.session_task_id, [])
        latest = history[-1] if history else None
        qualification = None
        if selected:
            qualification = (
                "INCONSISTENT_REASON"
                if selected.reason
                not in ("SAMPLED", "MODEL_RECOMMENDED", "SAMPLED+MODEL_RECOMMENDED")
                else "UNVERIFIED_SOURCE"
                if "MODEL_RECOMMENDED" in selected.reason
                else "UNVERIFIED"
            )
            if (
                "MODEL_RECOMMENDED" in selected.reason
                and plan is not None
                and not plan.requirements
            ):
                qualification = "INCONSISTENT_SOURCE"
            if (
                selected.reason in ("SAMPLED", "SAMPLED+MODEL_RECOMMENDED")
                and policy_status == "VALID"
            ):
                try:
                    sampled = sample_task(
                        owner.review_policy,
                        session_id=sid,
                        session_task_id=task.session_task_id,
                        paper_entry_id=entry.paper_entry_id,
                        task_type=revision.task_type,
                        task_types={r[2].task_type for r in rows},
                        paper_entry_ids={str(r[1].paper_entry_id) for r in rows},
                    ).sampled
                    if not sampled:
                        qualification = "INCONSISTENT_SAMPLING"
                    elif (
                        selected.reason == "SAMPLED" and plan is not None and not plan.requirements
                    ):
                        qualification = "VERIFIED_SAMPLING"
                except PolicyUndetermined:
                    qualification = "UNVERIFIED"
            if qualification in (
                "INCONSISTENT_SAMPLING",
                "INCONSISTENT_REASON",
                "INCONSISTENT_SOURCE",
            ):
                blockers.add("REVIEW_QUALIFICATION_INCONSISTENT")
            elif qualification != "VERIFIED_SAMPLING":
                diagnostics.add("REVIEW_QUALIFICATION_UNVERIFIED")
            if latest is None:
                blockers.add("REVIEW_PENDING")
        effective = (
            latest.effective_result
            if latest and latest.action == "OVERRIDE"
            else score.result
            if score
            else None
        )
        tasks.append(
            TaskView(
                session_task_id=task.session_task_id,
                paper_entry_id=entry.paper_entry_id,
                position=entry.position,
                task_type=revision.task_type,
                submission_id=submission_id,
                evaluations=sources,
                automatic_score_status="READY" if score else "NOT_READY",
                automatic_score=score_view(score),
                review_id=selected.review_id if selected else None,
                review_reason=(
                    selected.reason
                    if selected.reason
                    in ("SAMPLED", "MODEL_RECOMMENDED", "SAMPLED+MODEL_RECOMMENDED")
                    else "UNRECOGNIZED"
                )
                if selected
                else None,
                review_status=("REVIEWED" if latest else "PENDING") if selected else None,
                review_qualification=qualification,
                latest_decision=decision_view(latest),
                effective_score=safe(effective) if effective is not None else None,
                history=[decision_view(d) for d in history],
            )
        )
    if manifest and automatic_paper is None:
        blockers.add("AUTOMATIC_PAPER_SCORE_PENDING")
    final = db.scalar(select(FinalScoreResult).where(FinalScoreResult.session_id == sid))
    if owner.status == "COMPLETED" and final is None:
        blockers.add("FINAL_RESULT_MISSING")
    if final and owner.status == "COMPLETED":
        blockers.clear()
    progress = (
        "COMPLETED"
        if final and owner.status == "COMPLETED"
        else "TERMINATED"
        if owner.status == "TERMINATED"
        else "IN_PROGRESS"
        if not manifest
        else "WAITING_REVIEW"
        if "REVIEW_PENDING" in blockers
        else "PROCESSING"
    )
    return (
        owner,
        paper,
        manifest,
        tasks,
        automatic_paper,
        previews,
        decisions,
        sorted(blockers),
        sorted(diagnostics),
        progress,
        final,
    )


@router.get("/sessions/{session_id}/scoring", response_model=ScoringView)
def scoring(session_id: UUID, response: Response, db: Session = db_dependency):
    readonly_snapshot(db)
    (
        owner,
        paper,
        manifest,
        tasks,
        automatic,
        previews,
        decisions,
        blockers,
        diagnostics,
        progress,
        _,
    ) = _snapshot(db, session_id)
    participant = (
        db.get(Participant, owner.participant_id) if owner.participant_id is not None else None
    )
    response.headers["Cache-Control"] = "no-store"
    return ScoringView(
        **SessionValidity.model_validate(owner).model_dump(),
        participant=participant,
        session_id=session_id,
        status=owner.status,
        manifest_id=manifest.manifest_id if manifest else None,
        plugin_id=paper.scoring_plugin_id,
        plugin_version=paper.scoring_plugin_version,
        progress=progress,
        blockers=blockers,
        diagnostics=diagnostics,
        tasks=tasks,
        automatic_paper_score=paper_view(automatic),
        review_preview=paper_view(previews[0]) if previews else None,
        expected_review_revision=decisions[-1].revision if decisions else 0,
    )


@router.get("/sessions/{session_id}/reviews", response_model=ReviewsView)
def reviews(session_id: UUID, response: Response, db: Session = db_dependency):
    readonly_snapshot(db)
    owner, _, manifest, tasks, _, previews, decisions, blockers, diagnostics, _, _ = _snapshot(
        db, session_id
    )
    response.headers["Cache-Control"] = "no-store"
    return ReviewsView(
        **SessionValidity.model_validate(owner).model_dump(),
        session_id=session_id,
        manifest_id=manifest.manifest_id if manifest else None,
        tasks=[t for t in tasks if t.review_reason is not None],
        preview=paper_view(previews[0]) if previews else None,
        expected_review_revision=decisions[-1].revision if decisions else 0,
        blockers=blockers,
        diagnostics=diagnostics,
    )


def result_task(score, entry, revision, task, decision) -> ResultTask:
    automatic = score_view(score)
    automatic_payload = automatic.result.value
    dimensions = (
        automatic_payload.get("dimensions", automatic_payload.get("dimension_scores"))
        if isinstance(automatic_payload, dict)
        else None
    )
    effective = (
        decision.effective_result if decision and decision.action == "OVERRIDE" else score.result
    )
    images = f"/teacher/banks/{task.bank_id}/tasks/{task.task_id}/revisions/{revision.task_revision_id}/images"
    return ResultTask(
        session_task_id=score.session_task_id,
        paper_entry_id=entry.paper_entry_id,
        task_code=task.task_code,
        task_revision_id=revision.task_revision_id,
        grade_level=revision.grade_level,
        position=entry.position,
        task_type=revision.task_type,
        content=ResultTaskContent(
            prompt_text=revision.prompt_text,
            guide_text=revision.guide_text,
            material_description=revision.material_description,
            reference_text=revision.reference_answer
            if revision.task_type == "repetition"
            else None,
            images={
                slot: f"{images}/{slot}"
                for slot, column in SLOT_COLUMNS.items()
                if getattr(revision, column) is not None
            },
        ),
        submission_id=score.submission_id,
        automatic_score=automatic,
        automatic_dimensions={
            key: value for key, raw in dimensions.items() if (value := _number(raw)) is not None
        }
        if isinstance(dimensions, dict)
        else None,
        effective_score=safe(effective),
        adopted_score=_number(effective.get("score") if isinstance(effective, dict) else effective),
        adoption=decision.action if decision else "AUTO",
        review_decision_id=decision.decision_id if decision else None,
        review_revision=decision.revision if decision else None,
        review_decision=decision_view(decision),
    )


@router.get("/sessions/{session_id}/result", response_model=ResultView)
def result(session_id: UUID, response: Response, db: Session = db_dependency):
    readonly_snapshot(db)
    row = db.execute(
        session_result_query().where(AssessmentSession.session_id == session_id)
    ).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Session not found")
    response.headers["Cache-Control"] = "no-store"
    grades = frozen_paper_grades(db, {row.Paper.paper_id})
    summary = session_summary(row, grades.get(row.Paper.paper_id, [])).model_dump()
    final = row.FinalScoreResult
    if final is None:
        return ResultView(**summary)

    automatic, reviewed = row.AutomaticPaperScore, row.ReviewedPaperScore
    return ResultView(
        **summary,
        result_id=final.result_id,
        manifest_id=final.manifest_id,
        paper_score=paper_view(reviewed or automatic),
        tasks=[result_task(*task_row) for task_row in formal_task_rows(db, automatic, reviewed)],
    )
