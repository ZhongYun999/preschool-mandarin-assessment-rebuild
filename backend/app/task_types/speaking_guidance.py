"""Speaking help requests and their frozen input frontier."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.media.recording import recording_busy
from app.sessions.assessment_session import _identity
from app.sessions.submission import playback_facts
from app.task_types.speaking_asr import SpeakingASR


class SpeakingHelpRequest(Base):
    __tablename__ = "speaking_help_requests"
    __table_args__ = (
        UniqueConstraint("attempt_id", "request_id", name="uq_speaking_help_request"),
        UniqueConstraint("attempt_id", "position", name="uq_speaking_help_position"),
        Index(
            "uq_speaking_help_active",
            "attempt_id",
            unique=True,
            postgresql_where=text("status NOT IN ('DELIVERED','VOIDED')"),
        ),
        CheckConstraint("source = 'child_requested'", name="ck_speaking_help_source"),
        CheckConstraint(
            "jsonb_typeof(execution_history) = 'array'", name="ck_speaking_help_history"
        ),
        CheckConstraint(
            "status IN ('WAITING','RUNNING','FAILED','UNKNOWN','READY','DELIVERED','VOIDED')",
            name="ck_speaking_help_status",
        ),
        CheckConstraint(
            "(status IN ('READY','DELIVERED') AND guidance_text IS NOT NULL AND length(trim(guidance_text)) > 0) OR "
            "(status = 'VOIDED' AND (guidance_text IS NULL OR length(trim(guidance_text)) > 0)) OR "
            "(status NOT IN ('READY','DELIVERED','VOIDED') AND guidance_text IS NULL)",
            name="ck_speaking_help_text",
        ),
        CheckConstraint("position > 0", name="ck_speaking_help_position"),
    )
    help_request_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    attempt_id: Mapped[UUID] = mapped_column(ForeignKey("attempts.attempt_id"), nullable=False)
    request_id: Mapped[str] = mapped_column(Text, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False, default="child_requested")
    input_frontier: Mapped[dict] = mapped_column(JSONB, nullable=False)
    execution_history: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="WAITING")
    guidance_text: Mapped[str | None] = mapped_column(Text)
    prompt_sha256: Mapped[str | None] = mapped_column(Text)
    contract: Mapped[dict | None] = mapped_column(JSONB)
    claim_token: Mapped[UUID | None]
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_code: Mapped[str | None] = mapped_column(Text)
    provider: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(Text)
    provider_request_id: Mapped[str | None] = mapped_column(Text)
    retry_request_id: Mapped[str | None] = mapped_column(Text)
    retry_expected_attempts: Mapped[int | None] = mapped_column(Integer)


class GuidanceAudio(Base):
    __tablename__ = "speaking_guidance_audio"
    __table_args__ = (
        UniqueConstraint("help_request_id", name="uq_guidance_audio_help"),
        CheckConstraint(
            "status IN ('WAITING','SENDING','SAVED','READY','FAILED','UNKNOWN')",
            name="ck_guidance_audio_status",
        ),
        CheckConstraint("text_sha256 ~ '^[0-9a-f]{64}$'", name="ck_guidance_audio_text_sha"),
        CheckConstraint("jsonb_typeof(history) = 'array'", name="ck_guidance_audio_history"),
        CheckConstraint(
            "(status IN ('SAVED','READY') AND storage_ref IS NOT NULL AND content_sha256 IS NOT NULL AND media_type IS NOT NULL AND content_sha256 ~ '^[0-9a-f]{64}$' AND media_type = 'audio/wav') OR (status NOT IN ('SAVED','READY') AND storage_ref IS NULL AND content_sha256 IS NULL AND media_type IS NULL)",
            name="ck_guidance_audio_result",
        ),
    )
    audio_id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    help_request_id: Mapped[UUID] = mapped_column(
        ForeignKey("speaking_help_requests.help_request_id"), nullable=False
    )
    attempt_id: Mapped[UUID] = mapped_column(ForeignKey("attempts.attempt_id"), nullable=False)
    text_sha256: Mapped[str] = mapped_column(Text, nullable=False)
    config: Mapped[dict | None] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="WAITING")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    execution_id: Mapped[UUID | None]
    storage_ref: Mapped[str | None] = mapped_column(Text)
    content_sha256: Mapped[str | None] = mapped_column(Text)
    media_type: Mapped[str | None] = mapped_column(Text)
    error_code: Mapped[str | None] = mapped_column(Text)
    history: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    retry_request_id: Mapped[str | None] = mapped_column(Text)
    retry_expected_attempts: Mapped[int | None] = mapped_column(Integer)


def delivery_void_reason(audio: GuidanceAudio, store, *, playback_failed: bool) -> str | None:
    """Check the current undelivered guidance after excluding active playback."""
    if audio.status in ("READY", "SAVED"):
        try:
            store.read(audio.storage_ref, audio.content_sha256)
        except (ValueError, OSError):
            return "GUIDANCE_AUDIO_UNAVAILABLE"
    if audio.status in ("FAILED", "UNKNOWN") or (audio.status == "READY" and playback_failed):
        return "DELIVERY_FAILED"
    return None


def active_help(db, attempt_id):
    return db.scalar(
        select(SpeakingHelpRequest)
        .where(
            SpeakingHelpRequest.attempt_id == attempt_id,
            SpeakingHelpRequest.status.not_in(("DELIVERED", "VOIDED")),
        )
        .order_by(SpeakingHelpRequest.help_request_id)
        .limit(1)
    )


def request_help(db, *, session_id, session_task_id, attempt_id, request_id):
    from app.task_types.speaking import SpeakingSegment, can_interact, current

    _identity(request_id)
    revision = current(db, session_id, session_task_id, attempt_id)
    previous = db.scalar(
        select(SpeakingHelpRequest).where(
            SpeakingHelpRequest.attempt_id == attempt_id,
            SpeakingHelpRequest.request_id == request_id,
        )
    )
    if previous is not None:
        return previous
    segments = list(
        db.scalars(
            select(SpeakingSegment)
            .where(SpeakingSegment.attempt_id == attempt_id)
            .order_by(SpeakingSegment.position)
        )
    )
    recognition = {
        r.segment_id: r
        for r in db.scalars(select(SpeakingASR).where(SpeakingASR.attempt_id == attempt_id))
    }
    pending = any(
        s.segment_id not in recognition or recognition[s.segment_id].status != "READY"
        for s in segments
    )
    if not can_interact(
        playback_facts(db, attempt_id, revision.guide_text),
        recording_busy(db, attempt_id),
        active_help(db, attempt_id),
        pending,
    ):
        raise ValueError(
            "Recognition is not complete" if pending else "Help is not allowed in this stage"
        )
    frontier = []
    for segment in segments:
        asr = recognition[segment.segment_id]
        frontier.append(
            {
                "segment_id": str(segment.segment_id),
                "asr_operation_id": str(asr.operation_id),
                "semantic": asr.semantic,
                "text": asr.transcript,
            }
        )
    history = list(
        db.scalars(
            select(SpeakingHelpRequest)
            .where(
                SpeakingHelpRequest.attempt_id == attempt_id,
                SpeakingHelpRequest.status == "DELIVERED",
            )
            .order_by(SpeakingHelpRequest.position)
        )
    )
    last_position = (
        db.scalar(
            select(func.max(SpeakingHelpRequest.position)).where(
                SpeakingHelpRequest.attempt_id == attempt_id
            )
        )
        or 0
    )
    row = SpeakingHelpRequest(
        help_request_id=uuid4(),
        attempt_id=attempt_id,
        request_id=request_id,
        position=last_position + 1,
        input_frontier={
            "task_revision_id": str(revision.task_revision_id),
            "segments": frontier,
            "delivered_guidance": [
                {"help_request_id": str(item.help_request_id), "text": item.guidance_text}
                for item in history
            ],
        },
        status="WAITING",
        source="child_requested",
        attempts=0,
        execution_history=[],
    )
    db.add(row)
    db.flush()
    return row
