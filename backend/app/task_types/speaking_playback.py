"""Speaking resource selection and delivery inside the caller's playback transaction."""

import hashlib

from sqlalchemy import func, select

from app.media.fixed_audio import AudioStore, FixedAudio
from app.sessions.submission import Playback
from app.task_types.speaking import input_allowed
from app.task_types.speaking_guidance import GuidanceAudio, SpeakingHelpRequest, active_help

KINDS = {"USER_REPLAY", "GUIDANCE"}


def replay_target(db, task, attempt_id):
    """Derive the current replay target without falling back from a missing newer resource."""

    latest = db.execute(
        select(SpeakingHelpRequest, func.count().over())
        .where(
            SpeakingHelpRequest.attempt_id == attempt_id,
            SpeakingHelpRequest.status == "DELIVERED",
            SpeakingHelpRequest.source == "child_requested",
        )
        .order_by(SpeakingHelpRequest.position.desc())
        .limit(1)
    ).one_or_none()
    help_row, count = latest or (None, 0)
    if help_row is not None:
        audio = db.scalar(
            select(GuidanceAudio).where(
                GuidanceAudio.help_request_id == help_row.help_request_id,
                GuidanceAudio.attempt_id == attempt_id,
            )
        )
        return "GUIDANCE", audio, help_row, count
    audio = db.scalar(
        select(FixedAudio).where(
            FixedAudio.paper_entry_id == task.paper_entry_id, FixedAudio.role == "prompt"
        )
    )
    return "INITIAL_PROMPT", audio, None, 0


def replay_resource_available(audio, store):
    if audio is None or audio.status != "READY":
        return False
    try:
        store.read(audio.storage_ref, audio.content_sha256)
    except (ValueError, OSError):
        return False
    return True


def replay_frozen_resource(db, task, attempt_id, playback, store):
    if playback.audio_id is not None:
        audio = db.get(FixedAudio, playback.audio_id)
        if audio is None or audio.paper_entry_id != task.paper_entry_id or audio.role != "prompt":
            raise ValueError("Replay resource identity mismatch")
    else:
        audio = db.get(GuidanceAudio, playback.guidance_audio_id)
        help_row = db.get(SpeakingHelpRequest, audio.help_request_id) if audio else None
        if not guidance_matches(audio, help_row, attempt_id) or help_row.status != "DELIVERED":
            raise ValueError("Replay resource identity mismatch")
    if not replay_resource_available(audio, store):
        raise ValueError("Replay audio unavailable")
    return audio


def request_help_id(db, row):
    if row.guidance_audio_id is None:
        return None
    root = db.get(Playback, row.retry_of_id) if row.retry_of_id else row
    if root and root.kind == "GUIDANCE":
        return db.get(GuidanceAudio, row.guidance_audio_id).help_request_id
    return None


def guidance_matches(audio, help_row, attempt_id):
    return bool(
        audio
        and help_row
        and audio.status == "READY"
        and audio.attempt_id == help_row.attempt_id == attempt_id
        and audio.help_request_id == help_row.help_request_id
        and help_row.guidance_text
        and hashlib.sha256(help_row.guidance_text.encode("utf-8")).hexdigest() == audio.text_sha256
    )


def _verify_delivery(audio, help_row, attempt_id, store):
    if not guidance_matches(audio, help_row, attempt_id) or help_row.status != "READY":
        raise ValueError("Guidance delivery identity mismatch")
    if not replay_resource_available(audio, store):
        raise ValueError("Guidance audio unavailable")


def bind(db, task, row, original, facts, help_id, store):
    store = store or AudioStore()
    attempt_id = row.attempt_id
    if (original or row).kind == "USER_REPLAY":
        if help_id is not None or not input_allowed(db, attempt_id, facts):
            raise ValueError("Speaking replay is not allowed in this stage")
        if original:
            row.audio_id, row.guidance_audio_id = original.audio_id, original.guidance_audio_id
        else:
            _, audio, _, _ = replay_target(db, task, attempt_id)
            if audio is None:
                raise ValueError("Replay audio unavailable")
            if isinstance(audio, FixedAudio):
                row.audio_id = audio.audio_id
            else:
                row.guidance_audio_id = audio.audio_id
        replay_frozen_resource(db, task, attempt_id, row, store)
        return
    help_row = active_help(db, attempt_id)
    if not help_row or help_row.help_request_id != help_id:
        raise ValueError("Guidance audio is not available")
    audio = db.scalar(select(GuidanceAudio).where(GuidanceAudio.help_request_id == help_id))
    _verify_delivery(audio, help_row, attempt_id, store)
    if original:
        if original.guidance_audio_id != audio.audio_id:
            raise ValueError("Invalid guidance technical retry")
    elif any(p.guidance_audio_id == audio.audio_id for p in facts.rows):
        raise ValueError("Guidance delivery already started")
    row.guidance_audio_id = audio.audio_id


def validate_completion(db, task, row, store):
    """Validate before flushing the receipt. Apply D only after that flush, in the same transaction."""
    original = db.get(Playback, row.retry_of_id) if row.retry_of_id else None
    if (original or row).kind == "USER_REPLAY":
        if original and (
            original.attempt_id != row.attempt_id
            or original.status != "FAILED"
            or (row.audio_id, row.guidance_audio_id)
            != (original.audio_id, original.guidance_audio_id)
        ):
            raise ValueError("Replay retry identity mismatch")
        replay_frozen_resource(db, task, row.attempt_id, row, store or AudioStore())
        return None
    if row.guidance_audio_id is None:
        return None
    audio = db.get(GuidanceAudio, row.guidance_audio_id)
    if not audio or row.kind not in ("GUIDANCE", "TECHNICAL_RETRY"):
        raise ValueError("Guidance delivery identity mismatch")
    help_row = db.scalar(
        select(SpeakingHelpRequest)
        .where(SpeakingHelpRequest.help_request_id == audio.help_request_id)
        .with_for_update()
    )
    if row.kind == "TECHNICAL_RETRY" and (
        not original
        or original.kind != "GUIDANCE"
        or original.status != "FAILED"
        or original.guidance_audio_id != audio.audio_id
        or original.attempt_id != row.attempt_id
    ):
        raise ValueError("Guidance retry identity mismatch")
    _verify_delivery(audio, help_row, row.attempt_id, store or AudioStore())

    def delivered():
        help_row.status = "DELIVERED"

    return delivered
