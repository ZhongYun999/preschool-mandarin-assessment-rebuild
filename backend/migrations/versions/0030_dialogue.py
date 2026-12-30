"""dialogue

Revision ID: 0030_dialogue
Revises: 0029_asr_diagnostics
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0030_dialogue"
down_revision: str | None = "0029_asr_diagnostics"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "dialogue_turns",
        sa.Column("turn_id", sa.Uuid(), nullable=False),
        sa.Column("attempt_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.BigInteger(), nullable=False),
        sa.Column("previous_id", sa.Uuid(), nullable=True),
        sa.Column("generation", sa.BigInteger(), nullable=True),
        sa.Column("question", sa.Text(), nullable=True),
        sa.Column("evidence_id", sa.Uuid(), nullable=True),
        sa.Column("semantic", sa.Text(), nullable=True),
        sa.Column("transcript", sa.Text(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "(evidence_id IS NULL AND semantic IS NULL AND transcript IS NULL AND reason IS NULL)\n           OR (evidence_id IS NOT NULL AND semantic IS NOT NULL AND\n             ((semantic='TRANSCRIBED' AND transcript IS NOT NULL AND btrim(transcript)<>'')\n              OR (semantic='NO_RECOGNIZED_SPEECH' AND coalesce(transcript,'')='' AND reason IS NOT NULL AND btrim(reason)<>'')))",
            name="ck_dialogue_asr",
        ),
        sa.CheckConstraint(
            "(position=1 AND previous_id IS NULL AND generation IS NULL AND question IS NULL)\n            OR (position>1 AND previous_id IS NOT NULL AND previous_id<>turn_id AND generation IS NOT NULL AND generation>=0 AND question IS NOT NULL AND btrim(question)<>'')",
            name="ck_dialogue_source",
        ),
        sa.ForeignKeyConstraint(
            ["attempt_id", "previous_id"],
            ["dialogue_turns.attempt_id", "dialogue_turns.turn_id"],
            name="fk_dialogue_previous",
        ),
        sa.ForeignKeyConstraint(
            ["attempt_id"],
            ["attempts.attempt_id"],
        ),
        sa.PrimaryKeyConstraint("turn_id"),
        sa.UniqueConstraint("attempt_id", "position", name="uq_dialogue_position"),
        sa.UniqueConstraint("attempt_id", "turn_id", name="uq_dialogue_owner"),
        sa.UniqueConstraint("previous_id", name="uq_dialogue_successor"),
    )
    op.create_table(
        "dialogue_audio",
        sa.Column("audio_id", sa.Uuid(), nullable=False),
        sa.Column("turn_id", sa.Uuid(), nullable=False),
        sa.Column("storage_ref", sa.Text(), nullable=False),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column("media_type", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "sha256 ~ '^[0-9a-f]{64}$' AND storage_ref<>'' AND media_type<>''",
            name="ck_dialogue_audio",
        ),
        sa.ForeignKeyConstraint(
            ["turn_id"],
            ["dialogue_turns.turn_id"],
        ),
        sa.PrimaryKeyConstraint("audio_id"),
        sa.UniqueConstraint("turn_id", "audio_id", name="uq_dialogue_audio_owner"),
        sa.UniqueConstraint("turn_id", name="uq_dialogue_audio_turn"),
    )
    op.create_table(
        "dialogue_operations",
        sa.Column("attempt_id", sa.Uuid(), nullable=False),
        sa.Column("turn_id", sa.Uuid(), nullable=False),
        sa.Column("step", sa.Text(), nullable=False),
        sa.Column("media_id", sa.Uuid(), nullable=True),
        sa.Column("generation", sa.BigInteger(), nullable=False),
        sa.Column("retries_left", sa.BigInteger(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "generation>=0 AND retries_left>=0 AND (error IS NULL OR retries_left=0)",
            name="ck_dialogue_retry",
        ),
        sa.ForeignKeyConstraint(
            ["attempt_id", "turn_id"],
            ["dialogue_turns.attempt_id", "dialogue_turns.turn_id"],
            name="fk_dialogue_operation_owner",
        ),
        sa.PrimaryKeyConstraint("attempt_id"),
    )
    op.add_column("playbacks", sa.Column("dialogue_turn_id", sa.Uuid(), nullable=True))
    op.add_column("playbacks", sa.Column("dialogue_audio_id", sa.Uuid(), nullable=True))
    op.add_column("playbacks", sa.Column("dialogue_sequence", sa.BigInteger(), nullable=True))
    op.create_unique_constraint(
        "uq_dialogue_playback_seq", "playbacks", ["dialogue_turn_id", "dialogue_sequence"]
    )
    op.create_foreign_key(
        "fk_playback_dialogue",
        "playbacks",
        "dialogue_turns",
        ["attempt_id", "dialogue_turn_id"],
        ["attempt_id", "turn_id"],
    )
    op.create_foreign_key(
        "fk_playback_dialogue_audio",
        "playbacks",
        "dialogue_audio",
        ["dialogue_turn_id", "dialogue_audio_id"],
        ["turn_id", "audio_id"],
    )
    op.add_column("recordings", sa.Column("dialogue_turn_id", sa.Uuid(), nullable=True))
    op.add_column(
        "recordings",
        sa.Column(
            "dialogue_inspection",
            postgresql.JSONB(none_as_null=True, astext_type=sa.Text()),
            nullable=True,
        ),
    )
    op.create_index(
        "uq_dialogue_answer",
        "recordings",
        ["dialogue_turn_id"],
        unique=True,
        postgresql_where=sa.text("dialogue_turn_id IS NOT NULL AND status='SAVED'"),
    )
    op.create_foreign_key(
        "fk_recording_dialogue",
        "recordings",
        "dialogue_turns",
        ["attempt_id", "dialogue_turn_id"],
        ["attempt_id", "turn_id"],
    )
    op.drop_constraint("ck_playback_resource", "playbacks")
    op.create_check_constraint(
        "ck_playback_resource",
        "playbacks",
        "num_nonnulls(audio_id,guidance_audio_id,dialogue_audio_id)=1",
    )
    op.create_check_constraint(
        "ck_dialogue_playback",
        "playbacks",
        """(dialogue_turn_id IS NULL AND dialogue_audio_id IS NULL AND dialogue_sequence IS NULL)
           OR (dialogue_turn_id IS NOT NULL AND guidance_audio_id IS NULL AND dialogue_sequence IS NOT NULL AND dialogue_sequence>0
           AND kind IN ('INITIAL_PROMPT','TECHNICAL_RETRY','USER_REPLAY'))""",
    )
    op.create_check_constraint(
        "ck_dialogue_inspection",
        "recordings",
        "(dialogue_turn_id IS NOT NULL AND status='SAVED') = (dialogue_inspection IS NOT NULL)",
    )
    op.execute("""CREATE FUNCTION guard_dialogue_media() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP='UPDATE' AND OLD.dialogue_turn_id IS DISTINCT FROM NEW.dialogue_turn_id THEN
        RAISE EXCEPTION 'dialogue ownership is immutable';
      END IF;
      IF NEW.dialogue_turn_id IS NULL THEN
        IF TG_OP='INSERT' AND EXISTS (SELECT FROM dialogue_turns WHERE attempt_id=NEW.attempt_id)
          THEN RAISE EXCEPTION 'missing dialogue turn'; END IF;
        RETURN NEW;
      END IF;
      IF TG_TABLE_NAME='playbacks' THEN
        IF TG_OP='UPDATE' AND (NEW.dialogue_audio_id,NEW.dialogue_sequence)
           IS DISTINCT FROM (OLD.dialogue_audio_id,OLD.dialogue_sequence) THEN
          RAISE EXCEPTION 'dialogue playback is immutable';
        END IF;
        IF NOT EXISTS (
          SELECT 1 FROM dialogue_turns t JOIN attempts a USING(attempt_id)
          JOIN session_tasks st USING(session_task_id)
          WHERE t.turn_id=NEW.dialogue_turn_id AND t.attempt_id=NEW.attempt_id AND
          ((t.position>1 AND NEW.dialogue_audio_id IS NOT NULL) OR
           (t.position=1 AND EXISTS (SELECT FROM fixed_audio_requests f
             WHERE f.audio_id=NEW.audio_id AND f.paper_entry_id=st.paper_entry_id
               AND f.role='prompt' AND f.status='READY')))
        ) THEN RAISE EXCEPTION 'wrong dialogue playback resource'; END IF;
        IF (NEW.kind='TECHNICAL_RETRY') IS DISTINCT FROM (NEW.retry_of_id IS NOT NULL)
           OR (NEW.retry_of_id IS NOT NULL AND NOT EXISTS (
             SELECT FROM playbacks p WHERE p.playback_id=NEW.retry_of_id
             AND p.dialogue_turn_id=NEW.dialogue_turn_id AND p.status='FAILED'
             AND p.kind='INITIAL_PROMPT'
           )) THEN RAISE EXCEPTION 'invalid dialogue retry'; END IF;
      END IF;
      RETURN NEW;
    END $$""")
    for table in ("playbacks", "recordings"):
        op.execute(
            f"CREATE TRIGGER guard_dialogue_media BEFORE INSERT OR UPDATE ON {table} FOR EACH ROW EXECUTE FUNCTION guard_dialogue_media()"
        )
    op.execute("""CREATE FUNCTION guard_dialogue_turn() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP='DELETE' THEN RAISE EXCEPTION 'preserve dialogue history'; END IF;
      IF NOT EXISTS (SELECT FROM attempts a JOIN session_tasks st USING(session_task_id)
         JOIN paper_entries e USING(paper_entry_id) JOIN task_revisions r USING(task_revision_id)
         WHERE a.attempt_id=NEW.attempt_id AND a.status='OPEN' AND st.current_attempt_id=a.attempt_id
           AND r.task_type='dialogue' AND NEW.position<=r.target_rounds)
         THEN RAISE EXCEPTION 'invalid dialogue attempt'; END IF;
      IF TG_OP='UPDATE' AND (OLD.evidence_id IS NOT NULL OR
        (NEW.turn_id,NEW.attempt_id,NEW.position,NEW.previous_id,NEW.generation,NEW.question)
        IS DISTINCT FROM (OLD.turn_id,OLD.attempt_id,OLD.position,OLD.previous_id,OLD.generation,OLD.question))
        THEN RAISE EXCEPTION 'immutable dialogue history'; END IF;
      IF NEW.previous_id IS NOT NULL AND NOT EXISTS (SELECT FROM dialogue_turns
          WHERE turn_id=NEW.previous_id AND position=NEW.position-1 AND evidence_id IS NOT NULL)
          THEN RAISE EXCEPTION 'missing predecessor'; END IF;
      IF NEW.evidence_id IS NOT NULL AND NOT EXISTS (SELECT FROM recordings
          WHERE dialogue_turn_id=NEW.turn_id AND status='SAVED')
          THEN RAISE EXCEPTION 'missing answer'; END IF;
      RETURN NEW;
    END $$""")
    op.execute(
        "CREATE TRIGGER guard_dialogue_turn BEFORE INSERT OR UPDATE OR DELETE ON dialogue_turns FOR EACH ROW EXECUTE FUNCTION guard_dialogue_turn()"
    )
    op.execute("""CREATE FUNCTION guard_dialogue_audio() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP<>'INSERT' OR NOT EXISTS (SELECT FROM dialogue_turns t JOIN attempts a USING(attempt_id)
        WHERE t.turn_id=NEW.turn_id AND t.position>1 AND a.status='OPEN')
        THEN RAISE EXCEPTION 'invalid dialogue audio mutation'; END IF;
      RETURN NEW;
    END $$""")
    op.execute(
        "CREATE TRIGGER guard_dialogue_audio BEFORE INSERT OR UPDATE OR DELETE ON dialogue_audio FOR EACH ROW EXECUTE FUNCTION guard_dialogue_audio()"
    )


def downgrade() -> None:
    op.execute("LOCK TABLE dialogue_turns,playbacks,recordings IN ACCESS EXCLUSIVE MODE")
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT FROM dialogue_turns) THEN RAISE EXCEPTION 'preserve dialogue history'; END IF; END $$"
    )
    for table in ("playbacks", "recordings"):
        op.execute(f"DROP TRIGGER guard_dialogue_media ON {table}")
    op.execute("DROP FUNCTION guard_dialogue_media()")
    op.drop_constraint("ck_dialogue_inspection", "recordings")
    op.drop_constraint("ck_dialogue_playback", "playbacks")
    op.drop_constraint("ck_playback_resource", "playbacks")
    op.create_check_constraint(
        "ck_playback_resource", "playbacks", "(audio_id IS NULL) <> (guidance_audio_id IS NULL)"
    )
    op.drop_constraint("fk_recording_dialogue", "recordings", type_="foreignkey")
    op.drop_index(
        "uq_dialogue_answer",
        table_name="recordings",
        postgresql_where=sa.text("dialogue_turn_id IS NOT NULL AND status='SAVED'"),
    )
    op.drop_column("recordings", "dialogue_inspection")
    op.drop_column("recordings", "dialogue_turn_id")
    op.drop_constraint("fk_playback_dialogue_audio", "playbacks", type_="foreignkey")
    op.drop_constraint("fk_playback_dialogue", "playbacks", type_="foreignkey")
    op.drop_constraint("uq_dialogue_playback_seq", "playbacks", type_="unique")
    op.drop_column("playbacks", "dialogue_sequence")
    op.drop_column("playbacks", "dialogue_audio_id")
    op.drop_column("playbacks", "dialogue_turn_id")
    op.drop_table("dialogue_operations")
    op.drop_table("dialogue_audio")
    op.drop_table("dialogue_turns")
    op.execute("DROP FUNCTION guard_dialogue_turn()")
    op.execute("DROP FUNCTION guard_dialogue_audio()")
