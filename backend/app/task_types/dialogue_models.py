"""Durable Dialogue facts. Answer acceptance is the SAVED recording itself."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class DialogueTurn(Base):
    __tablename__ = "dialogue_turns"
    __table_args__ = (
        CheckConstraint(
            "asr_evidence IS NULL OR (evidence_id IS NOT NULL AND jsonb_typeof(asr_evidence)='object')",
            name="ck_dialogue_evidence",
        ),
        UniqueConstraint("attempt_id", "position", name="uq_dialogue_position"),
        UniqueConstraint("attempt_id", "turn_id", name="uq_dialogue_owner"),
        UniqueConstraint("previous_id", name="uq_dialogue_successor"),
        ForeignKeyConstraint(
            ["attempt_id", "previous_id"],
            ["dialogue_turns.attempt_id", "dialogue_turns.turn_id"],
            name="fk_dialogue_previous",
        ),
        CheckConstraint(
            """(position=1 AND previous_id IS NULL AND generation IS NULL AND question IS NULL)
            OR (position>1 AND previous_id IS NOT NULL AND previous_id<>turn_id AND generation IS NOT NULL AND generation>=0 AND question IS NOT NULL AND btrim(question)<>'')""",
            name="ck_dialogue_source",
        ),
        CheckConstraint(
            """(evidence_id IS NULL AND semantic IS NULL AND transcript IS NULL AND reason IS NULL)
           OR (evidence_id IS NOT NULL AND semantic IS NOT NULL AND
             ((semantic='TRANSCRIBED' AND transcript IS NOT NULL AND btrim(transcript)<>'')
              OR (semantic='NO_RECOGNIZED_SPEECH' AND coalesce(transcript,'')='' AND reason IS NOT NULL AND btrim(reason)<>'')))""",
            name="ck_dialogue_asr",
        ),
    )
    turn_id: Mapped[UUID] = mapped_column(primary_key=True)
    attempt_id: Mapped[UUID] = mapped_column(ForeignKey("attempts.attempt_id"))
    position: Mapped[int] = mapped_column(BigInteger)
    previous_id: Mapped[UUID | None]
    generation: Mapped[int | None] = mapped_column(BigInteger)
    question: Mapped[str | None] = mapped_column(Text)
    evidence_id: Mapped[UUID | None]
    asr_evidence: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), deferred=True)
    semantic: Mapped[str | None] = mapped_column(Text)
    transcript: Mapped[str | None] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)


class DialogueAudio(Base):
    __tablename__ = "dialogue_audio"
    __table_args__ = (
        UniqueConstraint("turn_id", name="uq_dialogue_audio_turn"),
        UniqueConstraint("turn_id", "audio_id", name="uq_dialogue_audio_owner"),
        CheckConstraint(
            "sha256 ~ '^[0-9a-f]{64}$' AND storage_ref<>'' AND media_type<>''",
            name="ck_dialogue_audio",
        ),
    )
    audio_id: Mapped[UUID] = mapped_column(primary_key=True)
    turn_id: Mapped[UUID] = mapped_column(ForeignKey("dialogue_turns.turn_id"))
    storage_ref: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(Text)
    media_type: Mapped[str] = mapped_column(Text)


class DialogueOperation(Base):
    __tablename__ = "dialogue_operations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["attempt_id", "turn_id"],
            ["dialogue_turns.attempt_id", "dialogue_turns.turn_id"],
            name="fk_dialogue_operation_owner",
        ),
        CheckConstraint(
            """(claim_token IS NULL AND lease_until IS NULL AND dispatched_at IS NULL)
            OR (claim_token IS NOT NULL AND lease_until IS NOT NULL AND error IS NULL
                AND step IN ('PROCESSING_ASR','GENERATING_QUESTION','PREPARING_AUDIO'))""",
            name="ck_dialogue_claim",
        ),
        CheckConstraint(
            "generation>=0 AND retries_left>=0 AND (error IS NULL OR retries_left=0)",
            name="ck_dialogue_retry",
        ),
    )
    attempt_id: Mapped[UUID] = mapped_column(primary_key=True)
    turn_id: Mapped[UUID]
    step: Mapped[str] = mapped_column(Text)
    media_id: Mapped[UUID | None]
    generation: Mapped[int] = mapped_column(BigInteger)
    retries_left: Mapped[int] = mapped_column(BigInteger)
    error: Mapped[str | None] = mapped_column(Text)
    claim_token: Mapped[UUID | None]
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
