"""Add teacher termination and session invalidation facts."""

import sqlalchemy as sa
from alembic import op

revision = "0034_session_termination"
down_revision = "0033_participants"
branch_labels = None
depends_on = None

_OLD_STATUS = "status IN ('IN_PROGRESS', 'INPUT_CLOSED', 'COMPLETED')"
_NEW_STATUS = "status IN ('IN_PROGRESS', 'INPUT_CLOSED', 'COMPLETED', 'TERMINATED')"
_INVALIDATION = (
    "(invalidated_at IS NULL AND invalidated_by IS NULL AND invalid_reason IS NULL "
    "AND status <> 'TERMINATED') OR (invalidated_at IS NOT NULL AND invalidated_by IS NOT NULL)"
)


def _status_constraint(expression):
    op.drop_constraint("ck_session_status", "assessment_sessions", type_="check")
    op.create_check_constraint("ck_session_status", "assessment_sessions", expression)


def _manifest_guard(*, lock_owner):
    lock = " FOR UPDATE" if lock_owner else ""
    op.execute(f"""CREATE OR REPLACE FUNCTION guard_manifest_fact() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP <> 'INSERT' THEN RAISE EXCEPTION 'close manifest is immutable'; END IF;
      PERFORM 1 FROM assessment_sessions WHERE session_id=NEW.session_id AND status='IN_PROGRESS'{lock};
      IF NOT FOUND THEN RAISE EXCEPTION 'session input is closed'; END IF;
      RETURN NEW;
    END $$""")


def upgrade():
    op.add_column("assessment_sessions", sa.Column("invalidated_at", sa.DateTime(timezone=True)))
    op.add_column("assessment_sessions", sa.Column("invalidated_by", sa.Uuid()))
    op.add_column("assessment_sessions", sa.Column("invalid_reason", sa.Text()))
    op.create_foreign_key(
        "fk_session_invalidated_by",
        "assessment_sessions",
        "auth_users",
        ["invalidated_by"],
        ["user_id"],
    )
    _status_constraint(_NEW_STATUS)
    op.create_check_constraint("ck_session_invalidation", "assessment_sessions", _INVALIDATION)
    _manifest_guard(lock_owner=True)
    op.execute("""CREATE OR REPLACE FUNCTION guard_closed_session() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF (OLD.status='INPUT_CLOSED' AND NEW.status NOT IN ('INPUT_CLOSED','COMPLETED')) OR
         (OLD.status='COMPLETED' AND NEW.status <> 'COMPLETED') THEN
        RAISE EXCEPTION 'closed session cannot be reopened or terminated'; END IF;
      IF OLD.status='TERMINATED' AND
         (NEW.status, NEW.invalidated_at, NEW.invalidated_by, NEW.invalid_reason) IS DISTINCT FROM
         (OLD.status, OLD.invalidated_at, OLD.invalidated_by, OLD.invalid_reason) THEN
        RAISE EXCEPTION 'terminated session is immutable'; END IF;
      IF NEW.status='TERMINATED' AND OLD.status <> 'TERMINATED' AND
         EXISTS (SELECT 1 FROM close_manifests WHERE session_id=NEW.session_id) THEN
        RAISE EXCEPTION 'closed session cannot be reopened or terminated'; END IF;
      RETURN NEW;
    END $$""")


def downgrade():
    op.execute("LOCK TABLE assessment_sessions IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM assessment_sessions WHERE invalidated_at IS NOT NULL) THEN
        RAISE EXCEPTION 'session termination and invalidation must be preserved';
      END IF;
    END $$""")
    op.execute("""CREATE OR REPLACE FUNCTION guard_closed_session() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF (OLD.status='INPUT_CLOSED' AND NEW.status='IN_PROGRESS') OR
         (OLD.status='COMPLETED' AND NEW.status <> 'COMPLETED') THEN
        RAISE EXCEPTION 'closed session cannot be reopened'; END IF;
      RETURN NEW;
    END $$""")
    _manifest_guard(lock_owner=False)
    _status_constraint(_OLD_STATUS)
    op.drop_constraint("ck_session_invalidation", "assessment_sessions", type_="check")
    op.drop_constraint("fk_session_invalidated_by", "assessment_sessions", type_="foreignkey")
    for column in ("invalid_reason", "invalidated_by", "invalidated_at"):
        op.drop_column("assessment_sessions", column)
