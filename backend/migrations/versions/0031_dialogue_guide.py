"""Allow the independent fixed guide before Dialogue turn one's prompt."""

from alembic import op

revision = "0031_dialogue_guide"
down_revision = "0030_dialogue"
branch_labels = None
depends_on = None


def _install(kinds, playback_guard):
    op.drop_constraint("ck_dialogue_playback", "playbacks")
    op.create_check_constraint(
        "ck_dialogue_playback",
        "playbacks",
        f"""(dialogue_turn_id IS NULL AND dialogue_audio_id IS NULL AND dialogue_sequence IS NULL)
           OR (dialogue_turn_id IS NOT NULL AND guidance_audio_id IS NULL AND dialogue_sequence IS NOT NULL AND dialogue_sequence>0
           AND kind IN ({kinds}))""",
    )
    op.execute(f"""CREATE OR REPLACE FUNCTION guard_dialogue_media() RETURNS trigger LANGUAGE plpgsql AS $$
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
{playback_guard}
      END IF;
      RETURN NEW;
    END $$""")


def upgrade():
    _install(
        "'GUIDE','INITIAL_PROMPT','TECHNICAL_RETRY','USER_REPLAY'",
        """
        IF (NEW.kind='TECHNICAL_RETRY') IS DISTINCT FROM (NEW.retry_of_id IS NOT NULL)
           OR (NEW.retry_of_id IS NOT NULL AND NOT EXISTS (
             SELECT FROM playbacks p WHERE p.playback_id=NEW.retry_of_id
               AND p.dialogue_turn_id=NEW.dialogue_turn_id AND p.attempt_id=NEW.attempt_id
               AND p.status='FAILED' AND p.kind IN ('GUIDE','INITIAL_PROMPT')
               AND (p.audio_id,p.dialogue_audio_id) IS NOT DISTINCT FROM (NEW.audio_id,NEW.dialogue_audio_id)
           )) THEN RAISE EXCEPTION 'invalid dialogue retry'; END IF;
        IF NOT EXISTS (
          SELECT FROM dialogue_turns t JOIN attempts a USING(attempt_id)
          JOIN session_tasks st USING(session_task_id)
          JOIN paper_entries e USING(paper_entry_id) JOIN task_revisions r USING(task_revision_id)
          LEFT JOIN fixed_audio_requests f ON f.audio_id=NEW.audio_id AND f.paper_entry_id=st.paper_entry_id
             AND f.task_revision_id=r.task_revision_id AND f.status='READY'
          LEFT JOIN playbacks root ON root.playback_id=NEW.retry_of_id
          WHERE t.turn_id=NEW.dialogue_turn_id AND t.attempt_id=NEW.attempt_id
            AND CASE WHEN coalesce(root.kind,NEW.kind)='GUIDE' THEN
              t.position=1 AND coalesce(r.guide_text,'')<>'' AND f.role='guide'
              AND NOT EXISTS (SELECT FROM playbacks prior WHERE prior.dialogue_turn_id=t.turn_id
                AND prior.playback_id<>NEW.playback_id AND
                  (NEW.kind='GUIDE' OR prior.status<>'FAILED' OR prior.audio_id IS DISTINCT FROM NEW.audio_id))
            ELSE
              (coalesce(r.guide_text,'')='' OR EXISTS (
                SELECT FROM playbacks g JOIN fixed_audio_requests ga USING(audio_id)
                WHERE g.attempt_id=NEW.attempt_id AND g.status='COMPLETED'
                  AND ga.paper_entry_id=st.paper_entry_id AND ga.role='guide'
                  AND (t.position>1 OR g.dialogue_sequence<NEW.dialogue_sequence)))
              AND ((t.position=1 AND f.role='prompt') OR (t.position>1 AND NEW.dialogue_audio_id IS NOT NULL))
            END
        ) THEN RAISE EXCEPTION 'wrong dialogue playback resource or missing guide'; END IF;
      ELSIF TG_OP='INSERT' AND NOT EXISTS (
        SELECT FROM playbacks p
        LEFT JOIN playbacks root ON root.playback_id=p.retry_of_id
        WHERE p.dialogue_turn_id=NEW.dialogue_turn_id AND p.attempt_id=NEW.attempt_id
          AND p.status='COMPLETED' AND coalesce(root.kind,p.kind)='INITIAL_PROMPT'
      ) THEN
        RAISE EXCEPTION 'dialogue recording requires completed question';
""",
    )


def downgrade():
    op.execute("LOCK TABLE playbacks IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT FROM playbacks WHERE dialogue_turn_id IS NOT NULL AND kind='GUIDE')
      THEN RAISE EXCEPTION 'cannot discard dialogue guide history'; END IF;
    END $$""")
    _install(
        "'INITIAL_PROMPT','TECHNICAL_RETRY','USER_REPLAY'",
        """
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
""",
    )
