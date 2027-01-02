"""Read formal scores and frozen inputs by their persisted identities."""

from collections import defaultdict
from uuid import UUID

from sqlalchemy import and_, exists, select, tuple_
from sqlalchemy.orm import Session

from app.papers.paper import Paper, PaperEntry
from app.participants.models import Participant
from app.scoring.models import (
    AutomaticPaperScore,
    AutomaticTaskScore,
    FinalScoreResult,
    PendingReview,
    ReviewDecision,
    ReviewedPaperScore,
)
from app.sessions.assessment_session import AssessmentSession, SessionTask
from app.sessions.close_manifest import CloseManifest
from app.taskbank.models import TaskIdentity, TaskRevision


def session_result_query():
    """Shared session/score projection for list, detail, and future exports."""
    has_decision = exists(
        select(ReviewDecision.decision_id)
        .where(
            ReviewDecision.manifest_id == PendingReview.manifest_id,
            ReviewDecision.session_task_id == PendingReview.session_task_id,
        )
        .correlate(PendingReview)
    )
    waiting_review = exists(
        select(PendingReview.review_id)
        .join(CloseManifest, CloseManifest.manifest_id == PendingReview.manifest_id)
        .where(CloseManifest.session_id == AssessmentSession.session_id, ~has_decision)
    )
    return (
        select(
            AssessmentSession,
            Participant,
            Paper,
            FinalScoreResult,
            AutomaticPaperScore,
            ReviewedPaperScore,
            exists()
            .where(CloseManifest.session_id == AssessmentSession.session_id)
            .label("input_closed"),
            waiting_review.label("waiting_review"),
        )
        .select_from(AssessmentSession)
        .join(Paper, Paper.paper_id == AssessmentSession.paper_id)
        .outerjoin(Participant, Participant.participant_id == AssessmentSession.participant_id)
        .outerjoin(
            FinalScoreResult,
            and_(
                FinalScoreResult.session_id == AssessmentSession.session_id,
                AssessmentSession.status == "COMPLETED",
            ),
        )
        .outerjoin(
            AutomaticPaperScore, AutomaticPaperScore.score_id == FinalScoreResult.paper_score_id
        )
        .outerjoin(
            ReviewedPaperScore,
            ReviewedPaperScore.score_id == FinalScoreResult.reviewed_paper_score_id,
        )
    )


def session_result_batches(db: Session, filters):
    query = (
        session_result_query()
        .where(*filters)
        .order_by(AssessmentSession.created_at.desc(), AssessmentSession.session_id.desc())
        .limit(100)
    )
    rows = db.execute(query).all()
    key = tuple_(AssessmentSession.created_at, AssessmentSession.session_id)
    while rows:
        yield rows
        last = rows[-1].AssessmentSession
        rows = db.execute(query.where(key < (last.created_at, last.session_id))).all()


def paper_has_grade(grade_level: str):
    return exists(
        select(PaperEntry.paper_entry_id)
        .join(TaskRevision, TaskRevision.task_revision_id == PaperEntry.task_revision_id)
        .where(
            PaperEntry.paper_id == AssessmentSession.paper_id,
            TaskRevision.grade_level == grade_level,
        )
    )


def frozen_paper_grades(db: Session, paper_ids: set[UUID]) -> dict[UUID, list[str]]:
    if not paper_ids:
        return {}
    rows = db.execute(
        select(PaperEntry.paper_id, TaskRevision.grade_level)
        .join(TaskRevision, TaskRevision.task_revision_id == PaperEntry.task_revision_id)
        .where(PaperEntry.paper_id.in_(paper_ids))
        .distinct()
    )
    grades = defaultdict(list)
    for paper_id, grade in rows:
        grades[paper_id].append(grade)
    return {paper_id: sorted(values) for paper_id, values in grades.items()}


def formal_task_references(automatic: AutomaticPaperScore, reviewed: ReviewedPaperScore | None):
    return (
        {
            UUID(ref["task_score_id"]): UUID(ref["review_decision_id"])
            if ref["review_decision_id"]
            else None
            for ref in reviewed.inputs
        }
        if reviewed is not None
        else {UUID(score_id): None for score_id in automatic.task_score_ids}
    )


def formal_task_rows(
    db: Session, automatic: AutomaticPaperScore, reviewed: ReviewedPaperScore | None
):
    return referenced_task_rows(db, formal_task_references(automatic, reviewed))


def referenced_task_rows(db: Session, references: dict[UUID, UUID | None]):
    """Join the adopted task score IDs and load only their referenced decisions."""
    if not references:
        return
    decision_ids = {decision_id for decision_id in references.values() if decision_id is not None}
    decisions = (
        {
            decision.decision_id: decision
            for decision in db.scalars(
                select(ReviewDecision).where(ReviewDecision.decision_id.in_(decision_ids))
            )
        }
        if decision_ids
        else {}
    )
    rows = db.execute(
        select(AutomaticTaskScore, PaperEntry, TaskRevision, TaskIdentity)
        .select_from(AutomaticTaskScore)
        .join(SessionTask, SessionTask.session_task_id == AutomaticTaskScore.session_task_id)
        .join(PaperEntry, PaperEntry.paper_entry_id == SessionTask.paper_entry_id)
        .join(TaskRevision, TaskRevision.task_revision_id == PaperEntry.task_revision_id)
        .join(TaskIdentity, TaskIdentity.task_id == TaskRevision.task_id)
        .where(AutomaticTaskScore.score_id.in_(references))
        .order_by(PaperEntry.position)
    )
    for score, entry, revision, task in rows:
        decision_id = references[score.score_id]
        yield score, entry, revision, task, decisions[decision_id] if decision_id else None
