"""Explicit recovery of Speaking operations under the caller's session transaction."""

from sqlalchemy import select

from app.sessions.submission import Playback, _busy
from app.task_types.speaking import SpeakingSegment, current
from app.task_types.speaking_asr import SpeakingASR
from app.task_types.speaking_guidance import (
    GuidanceAudio,
    SpeakingHelpRequest,
    delivery_void_reason,
)


def retryable(row):
    return row.status in ("FAILED", "UNKNOWN")


def _acknowledge(row, accept_unknown):
    if row.status == "UNKNOWN" and not accept_unknown:
        raise ValueError("Unknown external outcome requires explicit acknowledgment")


def _retry(row, message, *, request_id, expected_attempts, accept_unknown):
    if row.retry_request_id == request_id:
        if row.retry_expected_attempts != expected_attempts:
            raise ValueError("Retry request conflicts")
        return row
    if row.attempts != expected_attempts or not retryable(row):
        raise ValueError(message)
    _acknowledge(row, accept_unknown)
    row.status, row.error_code = "WAITING", None
    row.retry_request_id, row.retry_expected_attempts = request_id, expected_attempts
    return row


def _help(db, session_id, task_id, help_id, attempt_id):
    current(db, session_id, task_id, attempt_id)
    row = db.scalar(
        select(SpeakingHelpRequest)
        .where(
            SpeakingHelpRequest.help_request_id == help_id,
            SpeakingHelpRequest.attempt_id == attempt_id,
        )
        .with_for_update()
    )
    if row is None:
        raise ValueError("Help request not found")
    return row


def _audio(db, row):
    audio = db.scalar(
        select(GuidanceAudio)
        .where(GuidanceAudio.help_request_id == row.help_request_id)
        .with_for_update()
    )
    if row.status != "READY" or audio is None or audio.attempt_id != row.attempt_id:
        raise ValueError("Guidance audio not available")
    return audio


def retry_help(db, session_id, task_id, help_id, *, attempt_id, **retry):
    row = _help(db, session_id, task_id, help_id, attempt_id)
    return _retry(row, "Help request cannot be retried", **retry)


def retry_guidance_audio(db, session_id, task_id, help_id, *, attempt_id, **retry):
    row = _help(db, session_id, task_id, help_id, attempt_id)
    return _retry(_audio(db, row), "Guidance audio cannot be retried", **retry)


def retry_asr(db, session_id, task_id, segment_id, *, attempt_id, **retry):
    current(db, session_id, task_id, attempt_id)
    job = db.scalar(
        select(SpeakingASR)
        .join(SpeakingSegment)
        .where(SpeakingSegment.segment_id == segment_id, SpeakingSegment.attempt_id == attempt_id)
        .with_for_update()
    )
    if job is None:
        raise ValueError("Recognition operation not found")
    return _retry(job, "Recognition is not available for retry", **retry)


def void_help(db, session_id, task_id, help_id, *, attempt_id, accept_unknown, store):
    row = _help(db, session_id, task_id, help_id, attempt_id)
    if row.status == "VOIDED":
        return row
    if row.status == "READY":
        audio = _audio(db, row)
        if _busy(db, attempt_id):
            raise ValueError("Playback in progress")
        _acknowledge(audio, accept_unknown)
        failed = db.scalar(
            select(Playback.playback_id)
            .where(Playback.guidance_audio_id == audio.audio_id, Playback.status == "FAILED")
            .limit(1)
        )
        reason = delivery_void_reason(audio, store, playback_failed=failed is not None)
        if reason is None:
            raise ValueError("Guidance delivery cannot be voided")
        row.error_code = reason
        row.execution_history = [
            *row.execution_history,
            {"status": reason, "audio_id": str(audio.audio_id)},
        ]
    elif not retryable(row):
        raise ValueError("Help request cannot be voided")
    _acknowledge(row, accept_unknown)
    row.status = "VOIDED"
    return row
