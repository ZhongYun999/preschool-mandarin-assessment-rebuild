"""Preserve sanitized ASR diagnostics in their owning execution records."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0029_asr_diagnostics"
down_revision = "0028_evaluation_diagnostics"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "speaking_asr_operations",
        sa.Column(
            "diagnostic_history", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
    )
    op.create_check_constraint(
        "ck_speaking_asr_diagnostic_history",
        "speaking_asr_operations",
        "jsonb_typeof(diagnostic_history) = 'array'",
    )
    op.add_column("speaking_formal_asr_attempts", sa.Column("diagnostic", JSONB(none_as_null=True)))
    op.create_check_constraint(
        "ck_formal_asr_attempt_diagnostic",
        "speaking_formal_asr_attempts",
        "diagnostic IS NULL OR jsonb_typeof(diagnostic) = 'object'",
    )


def downgrade():
    op.execute(
        "LOCK TABLE speaking_asr_operations, speaking_formal_asr_attempts IN ACCESS EXCLUSIVE MODE"
    )
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM speaking_asr_operations WHERE diagnostic_history <> '[]'::jsonb)
        OR EXISTS (SELECT 1 FROM speaking_formal_asr_attempts WHERE diagnostic IS NOT NULL)
        THEN RAISE EXCEPTION 'cannot discard ASR diagnostic history'; END IF;
    END $$""")
    op.drop_constraint(
        "ck_formal_asr_attempt_diagnostic", "speaking_formal_asr_attempts", type_="check"
    )
    op.drop_column("speaking_formal_asr_attempts", "diagnostic")
    op.drop_constraint(
        "ck_speaking_asr_diagnostic_history", "speaking_asr_operations", type_="check"
    )
    op.drop_column("speaking_asr_operations", "diagnostic_history")
