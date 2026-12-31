"""Assessment commands on locked Dialogue facts and a read-only child-facing projection."""

import os

from app.media.recording import Recording
from app.sessions.submission import Playback
from app.task_types.dialogue import UNKNOWN, Step
from app.task_types.dialogue_store import DialogueStore, Resource
from app.task_types.dialogue_submission import verified_answers


def processing_retries():
    value = int(os.environ.get("DIALOGUE_AUTOMATIC_RETRIES", "0"))
    if value < 0:
        raise ValueError("Invalid Dialogue retry budget")
    return value


def repository(db, session_id, session_task_id, attempt_id, *, processing_step=None):
    return DialogueStore(
        db,
        session_id=session_id,
        session_task_id=session_task_id,
        attempt_id=attempt_id,
        automatic_retries=processing_retries()
        if processing_step in (Step.ASR, Step.ADVANCE, Step.TTS)
        else 0,
    )


def _current_media(handler, media_id):
    op = handler.state.operation
    if not op or op.media_id != media_id:
        raise ValueError("Stale dialogue media")
    return op


def start_playback(repo, *, turn_id, request_id, kind, retry_of_id, help_request_id, store):
    if (
        not turn_id
        or help_request_id
        or kind not in ("GUIDE", "INITIAL_PROMPT", "USER_REPLAY", "TECHNICAL_RETRY")
    ):
        raise ValueError("Invalid dialogue playback")
    if kind == "TECHNICAL_RETRY":
        handler = repo.load()
        existing = repo.requested_media(Playback, request_id, turn_id)
        previous = repo.db.get(Playback, retry_of_id) if retry_of_id else None
        if (
            not previous
            or previous.attempt_id != repo.attempt_id
            or previous.dialogue_turn_id != turn_id
        ):
            raise ValueError("Wrong playback retry target")
        if existing:
            # Public retry_of_id points to the chain root. The immediately preceding
            # receipt identifies the particular failed delivery being retried.
            if (
                existing.kind != kind
                or existing.dialogue_sequence != previous.dialogue_sequence + 1
            ):
                raise ValueError("Playback retry conflicts")
            return existing
        op = _current_media(handler, retry_of_id)
        if op.step not in (Step.GUIDE, Step.PLAY):
            raise ValueError("Not a required delivery")
        repo.retry(op, store=store, request_id=request_id)
    else:
        if retry_of_id:
            raise ValueError("Unexpected retry target")
        repo.play(
            turn_id, request_id, replay=kind == "USER_REPLAY", guide=kind == "GUIDE", store=store
        )
    return repo.requested_media(Playback, request_id, turn_id)


def finish_playback(repo, playback_id, completed, store):
    handler = repo.load()
    row = repo.db.get(Playback, playback_id)
    if not row or row.attempt_id != repo.attempt_id:
        raise ValueError("Unknown playback")
    if row.status == "STARTED":
        token = _current_media(handler, playback_id)
        if completed:
            repo.delivered(token, store)
        else:
            repo.failed(token, "PLAYBACK_FAILED", store=store)
    elif row.status != ("COMPLETED" if completed else "FAILED"):
        raise ValueError("Playback result conflicts")
    return row


def start(db, *, session_id, session_task_id, attempt_id, turn_id, request_id):
    if not turn_id:
        raise ValueError("Dialogue turn required")
    repo = repository(db, session_id, session_task_id, attempt_id)
    repo.record(turn_id, request_id)
    return repo.requested_media(Recording, request_id, turn_id)


def cancel(db, *, session_id, session_task_id, attempt_id, recording_id):
    repo = repository(db, session_id, session_task_id, attempt_id)
    handler = repo.load()
    row = repo.db.get(Recording, recording_id)
    if not row or row.attempt_id != repo.attempt_id or not row.dialogue_turn_id:
        raise ValueError("Unknown recording")
    if row.status != "CANCELLED":
        repo.release_lost_recording(_current_media(handler, recording_id))
    return row


def save(
    db,
    *,
    session_id,
    session_task_id,
    attempt_id,
    recording_id,
    storage_ref,
    sha256,
    media_type,
    store,
    audio_info,
    expected_operation,
):
    repo = repository(db, session_id, session_task_id, attempt_id, processing_step=Step.ASR)
    return repo.upload(
        recording_id,
        expected_operation,
        audio_info,
        Resource(storage_ref, sha256, media_type),
        store,
    )


def retry_processing(repo, turn_id, step, generation, media_id, accept_unknown=False):
    handler = repo.load()
    op = handler.state.operation
    if (
        not op
        or step not in (Step.ASR, Step.ADVANCE, Step.TTS, Step.SAVE)
        or (op.turn_id, op.step, op.media_id) != (turn_id, step, media_id)
    ):
        raise ValueError("Wrong recovery target")
    if op.generation == generation + 1:
        return op
    if op.generation != generation:
        raise ValueError("Stale recovery")
    return repo.retry(op, accept_unknown=accept_unknown).operation


def _checkpoint(turn):
    if turn.answer:
        return "B" if turn.answer.recognition else "A"
    return "P" if turn.initial else "Q"


def project(repo, task, attempt, session_status, store, recording_store, submission_id):
    try:
        handler = repo.read(task, attempt, session_status)
    except ValueError:
        actions = (
            ["REDO_ATTEMPT"]
            if session_status == "IN_PROGRESS" and attempt.status in ("OPEN", "SEALED")
            else []
        )
        return actions, {"error": "DIALOGUE_FACTS_UNAVAILABLE"}
    state = handler.state
    turn = state.current
    op = state.operation
    available = handler.allowed_actions
    actions = []
    error = "STEP_FAILED" if op and op.stopped else None
    if op and op.error == UNKNOWN:
        error = UNKNOWN
    audio_id = state.delivery_audio_id
    if audio_id and not turn.answer and attempt.status == "OPEN":
        try:
            repo.question_audio(state, store)
        except (ValueError, OSError):
            error = "AUDIO_UNAVAILABLE"
            audio_id = None
    if "guide" in available and audio_id:
        actions.append("START_GUIDE")
    if "play" in available and audio_id:
        actions.append("START_INITIAL_PROMPT")
    if "replay" in available and audio_id:
        actions.append("START_USER_REPLAY")
    if "record" in available:
        actions.append("START_RECORDING")
    if handler.pending_result and op.step in (Step.RECORD, Step.SAVE):
        actions.append("UPLOAD_RECORDING")
    if "release_lost_recording" in available:
        actions.append("CANCEL_RECORDING")
    if "retry" in available:
        if op.step not in (Step.GUIDE, Step.PLAY):
            actions.append("RETRY_DIALOGUE_STEP")
        elif audio_id:
            actions.append("RETRY_PLAYBACK")
    if handler.pending_result and op.step in (Step.GUIDE, Step.PLAY, Step.REPLAY):
        actions.append("FINISH_PLAYBACK")
    if "finish" in available:
        try:
            verified_answers(repo.db, state, recording_store)
        except ValueError as exc:
            error = str(exc)
        else:
            actions.append("FINISH_DIALOGUE")
    if "restart" in available:
        actions.append("REDO_ATTEMPT")
    return actions, {
        "attempt_id": state.attempt_id,
        "turn_id": turn.turn_id,
        "current_round": state.current_round,
        "target_rounds": state.prompt.target_rounds,
        "completed_rounds": state.completed_rounds,
        "previous_turn_id": turn.advance.previous_turn_id if turn.advance else None,
        "phase": "SEALED" if attempt.status == "SEALED" else state.phase,
        "submission_id": submission_id,
        "submission_status": "ACCEPTED" if submission_id else None,
        "checkpoint": _checkpoint(turn),
        "question": turn.question,
        "source": turn.source,
        "audio_id": audio_id,
        "guide_complete": state.guide_complete,
        "initial_playback_id": turn.initial,
        "playback_in_progress": bool(
            op and op.step in (Step.GUIDE, Step.PLAY, Step.REPLAY) and not op.stopped
        ),
        "recording_in_progress": bool(op and op.step in (Step.RECORD, Step.SAVE)),
        "accepted_recording_id": turn.answer.recording_id if turn.answer else None,
        "replay_count": state.replay_count,
        "turn_replay_count": len(turn.replays),
        "error": error,
        "saved_recording_ids": [t.answer.recording_id for t in state.turns if t.answer],
        "operation": {
            "step": op.step,
            "generation": op.generation,
            "media_id": op.media_id,
            "stopped": op.stopped,
        }
        if op
        else None,
    }
