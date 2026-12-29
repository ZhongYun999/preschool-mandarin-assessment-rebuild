"""Read-only Speaking projection. No operation is started or retried here."""

from sqlalchemy import select

from app.sessions.submission import Playback, completed_replays
from app.task_types.speaking import can_interact, finish_qualification
from app.task_types.speaking_guidance import (
    GuidanceAudio,
    active_help,
    delivery_void_reason,
)
from app.task_types.speaking_playback import (
    guidance_matches,
    replay_frozen_resource,
    replay_target,
)
from app.task_types.speaking_recovery import retryable


def _phase(attempt, help_request, pending_asr, recording, replay, playback):
    if attempt.status == "SEALED":
        return "SEALED"
    if help_request:
        if help_request.status == "READY":
            return "DELIVERING_GUIDANCE"
        return "RECOVERABLE_ERROR" if retryable(help_request) else "GENERATING_GUIDANCE"
    if pending_asr:
        return (
            "RECOVERABLE_ERROR"
            if pending_asr[-1] and retryable(pending_asr[-1])
            else "ANALYZING_AUDIO"
        )
    if recording:
        return "RECEIVING_AUDIO"
    if replay:
        return "REPLAYING_PROMPT"
    return (
        "WAITING_INPUT"
        if playback.guide_complete and playback.initial_complete
        else "DELIVERING_INITIAL"
    )


def project(
    db, task, attempt, playback, recordings, submission_id, store, recording_store, in_progress
):
    recording_in_progress = any(r.status == "STARTED" for r in recordings)
    help_request = active_help(db, attempt.attempt_id)
    qualification = finish_qualification(
        db,
        task,
        attempt,
        recording_store,
        facts=playback,
        recordings=recordings,
        help_request=help_request,
    )
    segments = qualification["segment_rows"]
    recognition = qualification["recognition"]
    pending_asr = [
        recognition.get(segment.segment_id)
        for segment in segments
        if recognition.get(segment.segment_id) is None
        or recognition[segment.segment_id].status != "READY"
    ]
    audio = (
        db.scalar(
            select(GuidanceAudio).where(
                GuidanceAudio.help_request_id == help_request.help_request_id
            )
        )
        if help_request
        else None
    )
    guidance_playbacks = [
        p for p in playback.rows if audio and p.guidance_audio_id == audio.audio_id
    ]
    replay_source, replay_audio, replay_help, help_count = replay_target(
        db, task, attempt.attempt_id
    )
    checked = {}

    def usable(row):
        key = row.audio_id, row.guidance_audio_id
        if key not in checked:
            try:
                replay_frozen_resource(db, task, attempt.attempt_id, row, store)
                checked[key] = True
            except ValueError:
                checked[key] = False
        return checked[key]

    replay_available = False
    if replay_audio:
        replay_available = usable(
            Playback(
                audio_id=replay_audio.audio_id if replay_source == "INITIAL_PROMPT" else None,
                guidance_audio_id=replay_audio.audio_id if replay_source == "GUIDANCE" else None,
            )
        )
    roots = {p.playback_id: p for p in playback.rows if p.kind == "USER_REPLAY"}
    replay_rows = [
        p
        for p in playback.rows
        if p.kind == "USER_REPLAY" or (p.kind == "TECHNICAL_RETRY" and p.retry_of_id in roots)
    ]
    active_replay = next((p for p in replay_rows if p.status == "STARTED"), None)
    completed_ids = set(completed_replays(playback.rows))
    available = can_interact(playback, recording_in_progress, help_request, pending_asr)
    replay_retry_ids = []
    void_reason = None
    actions = ["REDO_ATTEMPT"] if in_progress else []
    if in_progress and attempt.status == "OPEN":
        if available:
            replay_retry_ids = [
                p.playback_id
                for p in roots.values()
                if p.status == "FAILED" and p.playback_id not in completed_ids and usable(p)
            ]
        actions = playback.fixed_actions(db, task.paper_entry_id, include_replay=False)
        if help_request is not None:
            actions = ["REDO_ATTEMPT"]
            if retryable(help_request):
                actions.extend(["RETRY_HELP", "VOID_HELP"])
            elif help_request.status == "READY" and audio:
                if any(p.status == "STARTED" for p in guidance_playbacks):
                    actions.append("FINISH_PLAYBACK")
                elif not playback.busy:
                    void_reason = delivery_void_reason(
                        audio,
                        store,
                        playback_failed=any(p.status == "FAILED" for p in guidance_playbacks),
                    )
                    if retryable(audio):
                        actions.append("RETRY_GUIDANCE_TTS")
                    elif (
                        guidance_matches(audio, help_request, attempt.attempt_id)
                        and void_reason != "GUIDANCE_AUDIO_UNAVAILABLE"
                    ):
                        actions.append(
                            "RETRY_GUIDANCE_PLAYBACK"
                            if guidance_playbacks
                            else "START_GUIDANCE_PLAYBACK"
                        )
                    if void_reason:
                        actions.append("VOID_HELP")
        elif recording_in_progress:
            actions = ["UPLOAD_RECORDING", "CANCEL_RECORDING", "REDO_ATTEMPT"]
        elif available:
            actions.append("START_RECORDING")
            actions.append("REQUEST_HELP")
            if replay_available:
                actions.append("START_USER_REPLAY")
            if replay_retry_ids:
                actions.append("RETRY_PLAYBACK")
            if qualification["eligible"]:
                actions.append("FINISH_SPEAKING")
        if pending_asr and pending_asr[-1] is not None and retryable(pending_asr[-1]):
            actions.append("RETRY_CURRENT_ASR")

    phase = _phase(
        attempt, help_request, pending_asr, recording_in_progress, active_replay, playback
    )
    details = {
        "phase": phase,
        "checkpoint_a": bool(segments),
        "minimum_duration_seconds": qualification["minimum"],
        "minimum_duration_met": qualification["minimum_met"],
        "finish_eligible": qualification["eligible"],
        "finish_unavailable_reason": qualification["reason"],
        "submission_id": submission_id,
        "submission_status": "ACCEPTED" if submission_id else None,
        "asr_status": recognition[segments[-1].segment_id].status
        if segments and segments[-1].segment_id in recognition
        else None,
        "checkpoint_b": bool(segments) and not pending_asr,
        "replay_count": len(completed_ids),
        "replay_target": {
            "source": replay_source,
            "audio_id": replay_audio.audio_id if replay_audio else None,
            "help_request_id": replay_help.help_request_id if replay_help else None,
            "available": replay_available,
        },
        "active_replay": {
            "playback_id": active_replay.playback_id,
            "kind": active_replay.kind,
            "status": active_replay.status,
            "retry_of_id": active_replay.retry_of_id,
        }
        if active_replay
        else None,
        "replay_playbacks": [
            {
                "playback_id": p.playback_id,
                "request_id": p.request_id,
                "kind": p.kind,
                "status": p.status,
                "retry_of_id": p.retry_of_id,
                "audio_id": p.audio_id,
                "guidance_audio_id": p.guidance_audio_id,
            }
            for p in replay_rows
        ],
        "replay_retry_ids": replay_retry_ids if "RETRY_PLAYBACK" in actions else [],
        "effective_help_count": help_count,
        "latest_delivered_help_request_id": replay_help.help_request_id if replay_help else None,
        "latest_delivered_guidance": {
            "help_request_id": replay_help.help_request_id,
            "checkpoint_c": True,
            "checkpoint_d": True,
            "audio_id": replay_audio.audio_id if replay_audio else None,
        }
        if replay_help
        else None,
        "checkpoint_d": bool(replay_help) and help_request is None,
        "guidance_audio": {
            "audio_id": audio.audio_id,
            "status": audio.status,
            "error_code": audio.error_code,
            "attempts": audio.attempts,
            "available": audio.status == "READY" and void_reason != "GUIDANCE_AUDIO_UNAVAILABLE",
            "playbacks": [
                {
                    "playback_id": p.playback_id,
                    "kind": p.kind,
                    "status": p.status,
                    "retry_of_id": p.retry_of_id,
                }
                for p in guidance_playbacks
            ],
        }
        if audio
        else None,
        "help_request": {
            "help_request_id": help_request.help_request_id,
            "status": help_request.status,
            "input_frontier": help_request.input_frontier,
            "checkpoint_c": help_request.status == "READY",
            "guidance_text": help_request.guidance_text,
            "error_code": help_request.error_code,
            "attempts": help_request.attempts,
        }
        if help_request is not None
        else None,
        "pending_recording_ids": [r.recording_id for r in recordings if r.status == "STARTED"],
        "total_duration_seconds": qualification["total"],
        "segments": [
            {
                "segment_id": s.segment_id,
                "recording_id": s.recording_id,
                "position": s.position,
                "duration_seconds": s.duration_seconds,
                "asr": {
                    "operation_id": recognition[s.segment_id].operation_id,
                    "status": recognition[s.segment_id].status,
                    "semantic": recognition[s.segment_id].semantic,
                    "text": recognition[s.segment_id].transcript,
                    "error_code": recognition[s.segment_id].error_code,
                    "attempts": recognition[s.segment_id].attempts,
                }
                if s.segment_id in recognition
                else None,
            }
            for s in segments
        ],
    }
    return actions, details
