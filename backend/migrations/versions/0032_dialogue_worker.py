"""Lease the current Dialogue operation and retain confirmed ASR evidence."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0032_dialogue_worker"
down_revision = "0031_dialogue_guide"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("dialogue_turns", sa.Column("asr_evidence", JSONB()))
    op.create_check_constraint(
        "ck_dialogue_evidence",
        "dialogue_turns",
        "asr_evidence IS NULL OR (evidence_id IS NOT NULL AND jsonb_typeof(asr_evidence)='object')",
    )
    op.add_column("dialogue_operations", sa.Column("claim_token", sa.Uuid()))
    op.add_column("dialogue_operations", sa.Column("lease_until", sa.DateTime(timezone=True)))
    op.add_column("dialogue_operations", sa.Column("dispatched_at", sa.DateTime(timezone=True)))
    op.create_check_constraint(
        "ck_dialogue_claim",
        "dialogue_operations",
        """(claim_token IS NULL AND lease_until IS NULL AND dispatched_at IS NULL)
            OR (claim_token IS NOT NULL AND lease_until IS NOT NULL AND error IS NULL
                AND step IN ('PROCESSING_ASR','GENERATING_QUESTION','PREPARING_AUDIO'))""",
    )


def downgrade():
    op.execute("LOCK TABLE dialogue_operations,dialogue_turns IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT FROM dialogue_operations WHERE claim_token IS NOT NULL OR error='EXTERNAL_OUTCOME_UNKNOWN')
          OR EXISTS (SELECT FROM dialogue_turns WHERE asr_evidence IS NOT NULL)
        THEN RAISE EXCEPTION 'cannot discard dialogue execution or evidence'; END IF;
    END $$""")
    op.drop_constraint("ck_dialogue_claim", "dialogue_operations")
    for name in ("dispatched_at", "lease_until", "claim_token"):
        op.drop_column("dialogue_operations", name)
    op.drop_constraint("ck_dialogue_evidence", "dialogue_turns")
    op.drop_column("dialogue_turns", "asr_evidence")
