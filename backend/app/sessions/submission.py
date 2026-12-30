"""Playback facts and atomic acceptance of validated submissions.

Internal services require caller authorization and a caller-owned transaction.
"""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.database import Base
from app.media.fixed_audio import FixedAudio
from app.media.recording import recording_busy
from app.papers.paper import EvaluationPlan, PaperEntry
from app.sessions.assessment_session import Attempt, _identity, _lock_task
from app.taskbank.models import TaskRevision


class Playback(Base):
    __tablename__ = "playbacks"
    __table_args__ = (
        UniqueConstraint("attempt_id", "request_id", name="uq_playback_request"),
        CheckConstraint(
            "kind IN ('GUIDE','INITIAL_PROMPT','USER_REPLAY','TECHNICAL_RETRY','GUIDANCE')",
            name="ck_playback_kind",
        ),
        CheckConstraint("status IN ('STARTED','COMPLETED','FAILED')", name="ck_playback_status"),
        CheckConstraint(
            "num_nonnulls(audio_id,guidance_audio_id,dialogue_audio_id)=1",
            name="ck_playback_resource",
        ),
        ForeignKeyConstraint(
            ["attempt_id", "dialogue_turn_id"],
            ["dialogue_turns.attempt_id", "dialogue_turns.turn_id"],
            name="fk_playback_dialogue",
        ),
        ForeignKeyConstraint(
            ["dialogue_turn_id", "dialogue_audio_id"],
            ["dialogue_audio.turn_id", "dialogue_audio.audio_id"],
            name="fk_playback_dialogue_audio",
        ),
        UniqueConstraint("dialogue_turn_id", "dialogue_sequence", name="uq_dialogue_playback_seq"),
        CheckConstraint(
            """(dialogue_turn_id IS NULL AND dialogue_audio_id IS NULL AND dialogue_sequence IS NULL)
           OR (dialogue_turn_id IS NOT NULL AND guidance_audio_id IS NULL AND dialogue_sequence IS NOT NULL AND dialogue_sequence>0
           AND kind IN ('GUIDE','INITIAL_PROMPT','TECHNICAL_RETRY','USER_REPLAY'))""",
            name="ck_dialogue_playback",
        ),
    )
    dialogue_turn_id: Mapped[UUID | None]
    dialogue_audio_id: Mapped[UUID | None]
    dialogue_sequence: Mapped[int | None] = mapped_column(BigInteger)
    playback_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    attempt_id: Mapped[UUID] = mapped_column(ForeignKey("attempts.attempt_id"), nullable=False)
    audio_id: Mapped[UUID | None] = mapped_column(ForeignKey("fixed_audio_requests.audio_id"))
    guidance_audio_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("speaking_guidance_audio.audio_id")
    )
    request_id: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    retry_of_id: Mapped[UUID | None] = mapped_column(ForeignKey("playbacks.playback_id"))


class Submission(Base):
    __tablename__ = "submissions"
    __table_args__ = (
        UniqueConstraint("attempt_id", name="uq_submission_attempt"),
        UniqueConstraint("submission_id", "session_task_id", name="uq_submission_task"),
        UniqueConstraint("session_task_id", "submit_request_id", name="uq_submission_request"),
        ForeignKeyConstraint(
            ["attempt_id", "session_task_id"],
            ["attempts.attempt_id", "attempts.session_task_id"],
            name="fk_submission_attempt_task",
        ),
        CheckConstraint("jsonb_typeof(inputs) = 'object'", name="ck_submission_inputs"),
    )
    submission_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    attempt_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    session_task_id: Mapped[UUID] = mapped_column(
        ForeignKey("session_tasks.session_task_id"), nullable=False
    )
    submit_request_id: Mapped[str] = mapped_column(Text, nullable=False)
    inputs: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvaluationIntent(Base):
    __tablename__ = "evaluation_intents"
    __table_args__ = (
        UniqueConstraint("submission_id", "requirement_index", name="uq_intent_requirement"),
        UniqueConstraint(
            "intent_id",
            "submission_id",
            "paper_entry_id",
            "requirement_index",
            name="uq_intent_identity",
        ),
        Index(
            "ix_evaluation_intents_pending",
            "intent_id",
            postgresql_where=text("scheduled_at IS NULL"),
        ),
    )
    intent_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    submission_id: Mapped[UUID] = mapped_column(
        ForeignKey("submissions.submission_id"), nullable=False
    )
    paper_entry_id: Mapped[UUID] = mapped_column(
        ForeignKey("evaluation_plans.paper_entry_id"), nullable=False
    )
    requirement_index: Mapped[int] = mapped_column(nullable=False)
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


def _locked(
    session: Session, session_id: UUID, task_id: UUID, attempt_id: UUID, *, allow_closed=False
):
    task = _lock_task(session, session_id, task_id, allow_closed=allow_closed)
    attempt = session.scalar(
        select(Attempt)
        .where(Attempt.attempt_id == attempt_id, Attempt.session_task_id == task_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if attempt is None:
        raise ValueError("Attempt does not belong to task")
    return task, attempt


def _revision(session: Session, task):
    return session.scalar(
        select(TaskRevision)
        .join(PaperEntry, PaperEntry.task_revision_id == TaskRevision.task_revision_id)
        .where(PaperEntry.paper_entry_id == task.paper_entry_id)
    )


def _open(task, attempt):
    if task.current_attempt_id != attempt.attempt_id or attempt.status != "OPEN":
        raise ValueError("Attempt is not current and open")


@dataclass(frozen=True)
class PlaybackFacts:
    """One attempt's playback history, read afresh for each transaction."""

    rows: list[Playback]
    guide_complete: bool
    initial_complete: bool
    busy: bool
    recovered: set[UUID]

    @property
    def answer_ready(self):
        return self.guide_complete and self.initial_complete and not self.busy

    def fixed_role(self, kind):
        if self.busy:
            return None
        if kind == "GUIDE" and not self.guide_complete and not self.initial_complete:
            return "guide"
        if kind == "INITIAL_PROMPT" and self.guide_complete and not self.initial_complete:
            return "prompt"
        if kind == "USER_REPLAY" and self.answer_ready:
            return "prompt"
        return None

    def can_retry(self, original):
        return (
            original.kind in ("GUIDE", "INITIAL_PROMPT", "GUIDANCE")
            and original.status == "FAILED"
            and original.playback_id not in self.recovered
        )

    def fixed_actions(self, db, entry_id, *, include_replay):
        if self.busy:
            return ["FINISH_PLAYBACK", "REDO_ATTEMPT"]
        actions = ["REDO_ATTEMPT"]
        if self.answer_ready and not include_replay:
            return actions
        ready = set(
            db.scalars(
                select(FixedAudio.role).where(
                    FixedAudio.paper_entry_id == entry_id, FixedAudio.status == "READY"
                )
            )
        )
        kinds = (
            ("GUIDE", "INITIAL_PROMPT", "USER_REPLAY")
            if include_replay
            else ("GUIDE", "INITIAL_PROMPT")
        )
        for kind in kinds:
            if self.fixed_role(kind) in ready:
                actions.append(f"START_{kind}")
        if not self.answer_ready and any(
            self.can_retry(row) and self.fixed_role(row.kind) in ready for row in self.rows
        ):
            actions.append("RETRY_PLAYBACK")
        return actions


def playback_facts(db, attempt_id, guide_text):
    rows = list(
        db.scalars(
            select(Playback)
            .where(Playback.attempt_id == attempt_id)
            .execution_options(populate_existing=True)
        )
    )
    recovered = {
        p.retry_of_id for p in rows if p.kind == "TECHNICAL_RETRY" and p.status == "COMPLETED"
    }
    completed = {p.kind for p in rows if p.status == "COMPLETED" or p.playback_id in recovered}
    return PlaybackFacts(
        rows,
        not guide_text or "GUIDE" in completed,
        "INITIAL_PROMPT" in completed,
        any(p.status == "STARTED" for p in rows),
        recovered,
    )


def _busy(session, attempt_id):
    return (
        session.scalar(
            select(Playback.playback_id)
            .where(Playback.attempt_id == attempt_id, Playback.status == "STARTED")
            .limit(1)
        )
        is not None
    )


def effective_replay_ids(session, attempt_id):
    rows = session.scalars(select(Playback).where(Playback.attempt_id == attempt_id)).all()
    return completed_replays(rows)


def completed_replays(rows):
    """Count legacy successful retries under the original replay identity."""
    originals = {row.playback_id: row for row in rows if row.kind == "USER_REPLAY"}
    completed_retries = {
        row.retry_of_id
        for row in rows
        if row.kind == "TECHNICAL_RETRY"
        and row.status == "COMPLETED"
        and row.retry_of_id in originals
        and originals[row.retry_of_id].status == "FAILED"
        and row.dialogue_turn_id is None
        and originals[row.retry_of_id].dialogue_turn_id is None
        and (row.audio_id, row.guidance_audio_id)
        == (originals[row.retry_of_id].audio_id, originals[row.retry_of_id].guidance_audio_id)
    }
    return sorted(
        (
            row.playback_id
            for row in rows
            if row.kind == "USER_REPLAY"
            and (row.status == "COMPLETED" or row.playback_id in completed_retries)
        ),
        key=str,
    )


def start_playback(
    session: Session,
    *,
    session_id: UUID,
    session_task_id: UUID,
    attempt_id: UUID,
    request_id: str,
    kind: str,
    retry_of_id: UUID | None = None,
    help_request_id: UUID | None = None,
    store=None,
) -> Playback:
    from app.task_types.dispatch import RECORDINGS, SPECIAL_PLAYBACK, STANDARD_PLAYBACK

    _identity(request_id)
    task, attempt = _locked(session, session_id, session_task_id, attempt_id)
    _open(task, attempt)
    revision = _revision(session, task)
    if revision.task_type not in STANDARD_PLAYBACK:
        raise ValueError("Unsupported task type")
    handler = SPECIAL_PLAYBACK.get(revision.task_type)
    previous = session.scalar(
        select(Playback).where(Playback.attempt_id == attempt_id, Playback.request_id == request_id)
    )
    if previous:
        previous_help = handler.request_help_id(session, previous) if handler else None
        if (previous.kind, previous.retry_of_id, previous_help) != (
            kind,
            retry_of_id,
            help_request_id,
        ):
            raise ValueError("Playback request conflicts")
        return previous
    if revision.task_type in RECORDINGS and recording_busy(session, attempt_id):
        raise ValueError("Recording in progress")
    facts = playback_facts(session, attempt_id, revision.guide_text)
    if facts.busy:
        raise ValueError("Playback in progress")
    original = None
    if kind == "TECHNICAL_RETRY":
        original = next((p for p in facts.rows if p.playback_id == retry_of_id), None)
        if original is None or not facts.can_retry(original):
            raise ValueError("Invalid technical retry")
    elif retry_of_id is not None:
        raise ValueError("Unexpected retry identity")
    row = Playback(
        playback_id=uuid4(),
        attempt_id=attempt_id,
        request_id=request_id,
        kind=kind,
        status="STARTED",
        retry_of_id=retry_of_id,
    )
    source = original.kind if original else kind
    if handler and source in handler.KINDS:
        handler.bind(session, task, row, original, facts, help_request_id, store)
    else:
        if help_request_id is not None:
            raise ValueError("Unexpected help request identity")
        role = facts.fixed_role(source)
        if role is None:
            raise ValueError("Playback is not allowed in this stage")
        audio = session.scalar(
            select(FixedAudio).where(
                FixedAudio.paper_entry_id == task.paper_entry_id, FixedAudio.role == role
            )
        )
        if audio is None or audio.status != "READY":
            raise ValueError("Frozen audio unavailable")
        row.audio_id = audio.audio_id
    session.add(row)
    session.flush()
    return row


def finish_playback(
    session: Session,
    *,
    session_id: UUID,
    session_task_id: UUID,
    attempt_id: UUID,
    playback_id: UUID,
    completed: bool,
    store=None,
) -> Playback:
    task, attempt = _locked(session, session_id, session_task_id, attempt_id)
    _open(task, attempt)
    row = session.scalar(
        select(Playback)
        .where(Playback.playback_id == playback_id, Playback.attempt_id == attempt_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise ValueError("Playback does not belong to attempt")
    if row.dialogue_turn_id is not None:
        raise ValueError("Dialogue receipt requires a turn transaction")
    result = "COMPLETED" if completed else "FAILED"
    if row.status != "STARTED":
        if row.status != result:
            raise ValueError(f"Playback result conflicts: current status {row.status}")
        return row
    after_receipt = None
    if completed:
        from app.task_types.dispatch import SPECIAL_PLAYBACK

        handler = SPECIAL_PLAYBACK.get(_revision(session, task).task_type)
        if handler:
            after_receipt = handler.validate_completion(session, task, row, store)
    row.status = result
    session.flush()
    if after_receipt:
        after_receipt()
        session.flush()
    return row


def _accept_submission(session: Session, *, task, attempt: Attempt, request_id: str, inputs: dict):
    """Persist validated inputs, processing intent and sealing in the caller's locked transaction."""
    _open(task, attempt)
    plan = session.get(EvaluationPlan, task.paper_entry_id)
    if plan is None:
        raise ValueError("Frozen evaluation plan missing")
    submission = Submission(
        submission_id=uuid4(),
        attempt_id=attempt.attempt_id,
        session_task_id=task.session_task_id,
        submit_request_id=request_id,
        inputs=inputs,
    )
    session.add(submission)
    session.flush()
    session.add_all(
        [
            EvaluationIntent(
                intent_id=uuid4(),
                submission_id=submission.submission_id,
                paper_entry_id=task.paper_entry_id,
                requirement_index=i,
            )
            for i, _ in enumerate(plan.requirements)
        ]
    )
    attempt.status = "SEALED"
    session.flush()
    return submission
