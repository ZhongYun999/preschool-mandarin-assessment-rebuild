"""Choice validation and frozen instruction submission inputs."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.sessions.assessment_session import AssessmentSession, _identity
from app.sessions.submission import (
    Submission,
    _accept_submission,
    _locked,
    _revision,
    effective_replay_ids,
    playback_facts,
)


def submit_instruction(
    session: Session,
    *,
    session_id: UUID,
    session_task_id: UUID,
    attempt_id: UUID,
    submit_request_id: str,
    selected_choice_id: str,
) -> Submission:
    _identity(submit_request_id)
    task, attempt = _locked(session, session_id, session_task_id, attempt_id, allow_closed=True)
    existing = session.scalar(
        select(Submission).where(
            Submission.session_task_id == session_task_id,
            Submission.submit_request_id == submit_request_id,
        )
    )
    if existing:
        if (
            existing.attempt_id != attempt_id
            or existing.inputs.get("selected_choice_id") != selected_choice_id
        ):
            raise ValueError("Submission request conflicts")
        return existing
    if session.get(AssessmentSession, session_id).status != "IN_PROGRESS":
        raise ValueError("Session is not in progress")
    revision = _revision(session, task)
    if revision.task_type != "instruction" or selected_choice_id not in ("A", "B", "C"):
        raise ValueError("Invalid instruction answer")
    if not playback_facts(session, attempt_id, revision.guide_text).answer_ready:
        raise ValueError("Input is not ready")
    replay_ids = effective_replay_ids(session, attempt_id)
    return _accept_submission(
        session,
        task=task,
        attempt=attempt,
        request_id=submit_request_id,
        inputs={
            "selected_choice_id": selected_choice_id,
            "replay_playback_ids": [str(p) for p in replay_ids],
        },
    )
