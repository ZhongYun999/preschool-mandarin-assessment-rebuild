"""Current interactive work in a caller-selected Session scope."""

from app.sessions.assessment_session import AssessmentSession, Attempt, SessionTask


def current_interaction(query, attempt_id, scope):
    return (
        query.join(Attempt, Attempt.attempt_id == attempt_id)
        .join(SessionTask, SessionTask.current_attempt_id == Attempt.attempt_id)
        .join(AssessmentSession, AssessmentSession.session_id == SessionTask.session_id)
        .where(
            AssessmentSession.scope == scope,
            AssessmentSession.status == "IN_PROGRESS",
            Attempt.status == "OPEN",
        )
    )
