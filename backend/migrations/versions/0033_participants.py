"""Add participant profiles and preserve unknown historical session identities."""

import sqlalchemy as sa
from alembic import op

revision = "0033_participants"
down_revision = "0032_dialogue_worker"
branch_labels = None
depends_on = None


def _guard_session_identity(participant_column=""):
    op.execute(f"""CREATE OR REPLACE FUNCTION guard_session_identity() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
      IF (NEW.session_id, NEW.paper_id, NEW.scope, NEW.create_request_id, NEW.review_policy,
          NEW.created_at{participant_column.format(row="NEW")})
         IS DISTINCT FROM
         (OLD.session_id, OLD.paper_id, OLD.scope, OLD.create_request_id, OLD.review_policy,
          OLD.created_at{participant_column.format(row="OLD")}) THEN
        RAISE EXCEPTION 'session identity and review policy are immutable';
      END IF;
      RETURN NEW;
    END $$""")


def upgrade():
    op.create_table(
        "participants",
        sa.Column("participant_id", sa.Uuid(), primary_key=True),
        sa.Column("participant_code", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("grade_level", sa.Text()),
        sa.Column("kindergarten", sa.Text()),
        sa.Column("class_name", sa.Text()),
        sa.Column("age", sa.Integer()),
        sa.Column("gender", sa.Text()),
        sa.Column("notes", sa.Text()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("participant_code", name="uq_participant_code"),
    )
    op.add_column("assessment_sessions", sa.Column("participant_id", sa.Uuid()))
    op.create_foreign_key(
        "fk_session_participant",
        "assessment_sessions",
        "participants",
        ["participant_id"],
        ["participant_id"],
    )
    op.create_index(
        "ix_assessment_sessions_participant_id", "assessment_sessions", ["participant_id"]
    )

    _guard_session_identity(", {row}.participant_id")


def downgrade():
    op.execute("LOCK TABLE assessment_sessions, participants IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM participants)
        THEN RAISE EXCEPTION 'participant profiles and session associations must be preserved'; END IF;
    END $$""")
    _guard_session_identity()
    op.drop_index("ix_assessment_sessions_participant_id", table_name="assessment_sessions")
    op.drop_constraint("fk_session_participant", "assessment_sessions", type_="foreignkey")
    op.drop_column("assessment_sessions", "participant_id")
    op.drop_table("participants")
