"""Session-scoped access credentials; bearer secrets are never persisted."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    LargeBinary,
    UniqueConstraint,
    Uuid,
    func,
    update,
)
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.database import Base


class SessionCredential(Base):
    __tablename__ = "session_credentials"
    __table_args__ = (
        UniqueConstraint("token_digest", name="uq_session_credential_digest"),
        CheckConstraint("octet_length(token_digest) = 32", name="ck_session_credential_digest"),
    )
    credential_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    session_id: Mapped[UUID] = mapped_column(
        ForeignKey("assessment_sessions.session_id"), nullable=False, index=True
    )
    token_digest: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    issued_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


def revoke_all(db: Session, session_id: UUID, *, revoked_at: datetime | None = None) -> int:
    """Revoke active credentials after the caller locks the owning Session."""
    ids = db.scalars(
        update(SessionCredential)
        .where(SessionCredential.session_id == session_id, SessionCredential.revoked_at.is_(None))
        .values(revoked_at=revoked_at if revoked_at is not None else func.clock_timestamp())
        .returning(SessionCredential.credential_id)
    ).all()
    return len(ids)
