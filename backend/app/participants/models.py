"""Participant profiles shared by formal assessment sessions."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import DateTime, Integer, Text, UniqueConstraint, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class Participant(Base):
    __tablename__ = "participants"
    __table_args__ = (UniqueConstraint("participant_code", name="uq_participant_code"),)

    participant_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    participant_code: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    grade_level: Mapped[str | None] = mapped_column(Text)
    kindergarten: Mapped[str | None] = mapped_column(Text)
    class_name: Mapped[str | None] = mapped_column(Text)
    age: Mapped[int | None] = mapped_column(Integer)
    gender: Mapped[str | None] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.clock_timestamp()
    )
