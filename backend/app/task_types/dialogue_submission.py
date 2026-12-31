"""Validate the accepted Dialogue answers and freeze only their submission facts."""

from sqlalchemy import select

from app.media.recording import Recording
from app.sessions.assessment_session import AssessmentSession, _identity
from app.sessions.submission import Submission, _accept_submission, _locked
from app.task_types.dialogue_models import DialogueTurn
from app.task_types.dialogue_store import DialogueStore, confirmed_recognition


def _check_evidence(answer, evidence):
    try:
        result = evidence["result"]["payload"]
        recognition = answer.recognition
        # The real ASR adapter additionally records the input to normalization.
        if "audio_evidence" in result:
            media = result["audio_evidence"]
            if (
                media["recording_id"] != evidence["recording_id"]
                or media["original_sha256"] != evidence["sha256"]
            ):
                raise ValueError("Mismatched ASR source")
        if (
            evidence["recording_id"] == str(answer.recording_id)
            and evidence["sha256"] == answer.audio.sha256
            and confirmed_recognition(recognition.evidence_id, result) == recognition
        ):
            return
    except (KeyError, TypeError, ValueError):
        pass
    raise ValueError("DIALOGUE_EVIDENCE_UNAVAILABLE")


def verified_answers(db, state, store):
    """Called only for a finishable OPEN attempt. Check evidence before file I/O."""
    rows = db.execute(
        select(Recording, DialogueTurn.asr_evidence)
        .join(DialogueTurn, DialogueTurn.turn_id == Recording.dialogue_turn_id)
        .where(
            Recording.attempt_id == state.attempt_id,
            Recording.status == "SAVED",
            DialogueTurn.attempt_id == state.attempt_id,
        )
        .order_by(DialogueTurn.position)
        .execution_options(populate_existing=True)
    ).all()
    if len(rows) != len(state.turns):
        raise ValueError("RECORDING_UNAVAILABLE")
    seen = set()
    for turn, (recording, evidence) in zip(state.turns, rows, strict=True):
        answer = turn.answer
        if (
            recording.dialogue_turn_id != turn.turn_id
            or recording.recording_id != answer.recording_id
            or recording.sha256 != answer.audio.sha256
            or not recording.media_type
        ):
            raise ValueError("RECORDING_UNAVAILABLE")
        _check_evidence(answer, evidence)
        if answer.recognition.evidence_id in seen:
            raise ValueError("DIALOGUE_EVIDENCE_UNAVAILABLE")
        seen.add(answer.recognition.evidence_id)
    for turn, (recording, _) in zip(state.turns, rows, strict=True):
        try:
            store.verify(recording.storage_ref, recording.sha256)
            size = store.path(recording.storage_ref, recording.sha256).stat().st_size
        except (ValueError, OSError):
            raise ValueError("RECORDING_UNAVAILABLE") from None
        if size != turn.answer.audio.byte_length:
            raise ValueError("RECORDING_UNAVAILABLE")
    return [recording for recording, _ in rows]


def _manifest(state, recordings):
    turns = []
    for position, (turn, recording) in enumerate(zip(state.turns, recordings, strict=True), 1):
        answer = turn.answer
        asr = answer.recognition
        turns.append(
            {
                "turn_id": str(turn.turn_id),
                "position": position,
                "question": turn.question,
                "source": turn.source,
                "audio_id": str(turn.audio_id),
                "initial_playback_id": str(turn.initial),
                "replay_playback_ids": [str(pid) for pid in turn.replays],
                "replay_count": len(turn.replays),
                "recording_id": str(answer.recording_id),
                "storage_ref": recording.storage_ref,
                "sha256": answer.audio.sha256,
                "media_type": recording.media_type,
                "byte_length": answer.audio.byte_length,
                "duration_seconds": answer.audio.duration_seconds,
                "asr": {
                    "evidence_id": str(asr.evidence_id),
                    "semantic": asr.semantic,
                    "transcript": asr.transcript,
                    "reason": asr.reason,
                },
            }
        )
    return {
        "schema": "dialogue-input-v1",
        "paper_entry_id": str(state.prompt.paper_entry_id),
        "task_revision_id": str(state.prompt.task_revision_id),
        "target_rounds": state.prompt.target_rounds,
        "guide_audio_id": str(state.prompt.guide_audio_id) if state.prompt.guide_audio_id else None,
        "guide_playback_id": str(state.guide_playback_id) if state.guide_playback_id else None,
        "turns": turns,
        "replay_count": state.replay_count,
    }


def submit_dialogue(db, *, session_id, session_task_id, attempt_id, finish_request_id, store):
    _identity(finish_request_id)
    task, attempt = _locked(db, session_id, session_task_id, attempt_id, allow_closed=True)
    existing = db.scalar(
        select(Submission).where(
            Submission.session_task_id == session_task_id,
            Submission.submit_request_id == finish_request_id,
        )
    )
    if existing:
        if (
            existing.attempt_id != attempt_id
            or existing.inputs.get("schema") != "dialogue-input-v1"
        ):
            raise ValueError("Submission request conflicts")
        return existing
    repo = DialogueStore(
        db,
        session_id=session_id,
        session_task_id=session_task_id,
        attempt_id=attempt_id,
        automatic_retries=0,
    )
    handler = repo.read(task, attempt, db.get(AssessmentSession, session_id).status)
    state = handler.request_finish(attempt_id)
    recordings = verified_answers(db, state, store)
    return _accept_submission(
        db,
        task=task,
        attempt=attempt,
        request_id=finish_request_id,
        inputs=_manifest(state, recordings),
    )
