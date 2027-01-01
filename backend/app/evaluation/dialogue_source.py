"""Resolve frozen Dialogue turns and verify their persisted answer evidence."""

import re
from hashlib import sha256

from sqlalchemy import and_, select
from sqlalchemy.orm import undefer

from app.evaluation import asr_contract
from app.evaluation.identity import InputIdentityConflict, canonical_json
from app.media.audio_inspection import AudioInfo
from app.media.audio_normalization import AudioSpec, matches, processing_identity
from app.media.recording import Recording
from app.papers.paper import PaperEntry
from app.sessions.assessment_session import Attempt, SessionTask
from app.task_types.dialogue import Recognition
from app.task_types.dialogue_models import DialogueTurn
from app.task_types.dialogue_store import recording_recognition


def _validate_asr_processing(result, recording):
    payload = result["payload"]
    provider, model = result["provider"], result["model"]
    if not all(isinstance(value, str) and value.strip() for value in (provider, model)):
        raise InputIdentityConflict("Dialogue ASR engine identity is missing")

    # Production Qwen stores the actual processing contract and normalized audio evidence.
    if provider == "dashscope" or model == asr_contract.MODEL:
        params = payload["parameters"]
        media = payload["audio_evidence"]
        if (
            (provider, model) != ("dashscope", asr_contract.MODEL)
            or payload["status"] != "TEXT"
            or not asr_contract.valid_parameters(params)
            or media["declared_media_type"] != recording.media_type
            or media["spec"] != params["audio_spec"]
            or media["tool_version"] != media["spec"]["ffmpeg_version"]
            or media["processing_id"] != processing_identity(recording.sha256, media["spec"])
            or media["original"]["sha256"] != recording.sha256
            or re.fullmatch(r"[0-9a-f]{64}", media["output"]["sha256"]) is None
            or type(media["reused_original"]) is not bool
            or (media["reused_original"] and media["output"] != media["original"])
            or not matches(AudioInfo(**media["output"]), AudioSpec(**media["spec"]))
        ):
            raise InputIdentityConflict("Dialogue Qwen ASR processing evidence is invalid")


def _turn_identity(frozen, row, recording, revision, position):
    evidence = row.asr_evidence
    if (
        not isinstance(frozen, dict)
        or type(frozen.get("position")) is not int
        or (frozen["position"], row.position) != (position, position)
        or frozen.get("turn_id") != str(row.turn_id)
        or frozen.get("question") != (revision.prompt_text if position == 1 else row.question)
        or frozen.get("source") != ("PRESET" if position == 1 else "LLM")
        or recording is None
        or not recording.media_type
        or frozen.get("recording_id") != str(recording.recording_id)
        or any(
            frozen.get(key) != getattr(recording, key)
            for key in ("storage_ref", "sha256", "media_type")
        )
        or not isinstance(recording.dialogue_inspection, dict)
        or any(
            frozen.get(key) != recording.dialogue_inspection.get(key)
            for key in ("byte_length", "duration_seconds")
        )
        or row.evidence_id is None
    ):
        raise InputIdentityConflict("Dialogue frozen turn or recording does not match")

    recognition = recording_recognition(
        row.evidence_id, evidence, recording.recording_id, recording.sha256
    )
    facts = frozen["asr"]
    if recognition != Recognition(
        row.evidence_id, row.semantic, row.transcript, row.reason
    ) or facts != {
        "evidence_id": str(row.evidence_id),
        "semantic": recognition.semantic,
        "transcript": recognition.transcript,
        "reason": recognition.reason,
    }:
        raise InputIdentityConflict("Dialogue frozen ASR facts do not match")
    _validate_asr_processing(evidence["result"], recording)
    return {
        "turn_id": frozen["turn_id"],
        "position": position,
        "recording_id": frozen["recording_id"],
        "sha256": frozen["sha256"],
        "media_type": frozen["media_type"],
        "asr_evidence_id": facts["evidence_id"],
        "asr_evidence_sha256": sha256(canonical_json(evidence).encode()).hexdigest(),
    }


def dialogue_source(session, submission, revision):
    """Return the original frozen turns and a text-free identity for each one."""
    task = session.get(SessionTask, submission.session_task_id)
    attempt = session.get(Attempt, submission.attempt_id)
    entry = session.get(PaperEntry, task.paper_entry_id) if task else None
    inputs = submission.inputs
    if (
        not isinstance(inputs, dict)
        or inputs.get("schema") != "dialogue-input-v1"
        or revision.task_type != "dialogue"
        or attempt is None
        or attempt.status != "SEALED"
        or attempt.session_task_id != submission.session_task_id
        or entry is None
        or entry.task_revision_id != revision.task_revision_id
        or inputs.get("paper_entry_id") != str(entry.paper_entry_id)
        or inputs.get("task_revision_id") != str(revision.task_revision_id)
    ):
        raise InputIdentityConflict("Invalid Dialogue submission identity")
    turns = inputs.get("turns")
    target = inputs.get("target_rounds")
    if (
        type(target) is not int
        or target <= 0
        or target != revision.target_rounds
        or not isinstance(turns, list)
        or len(turns) != target
    ):
        raise InputIdentityConflict("Invalid Dialogue target or frozen turn count")
    rows = session.execute(
        select(DialogueTurn, Recording)
        .options(undefer(DialogueTurn.asr_evidence))
        .outerjoin(
            Recording,
            and_(
                Recording.dialogue_turn_id == DialogueTurn.turn_id,
                Recording.attempt_id == DialogueTurn.attempt_id,
                Recording.status == "SAVED",
            ),
        )
        .where(DialogueTurn.attempt_id == submission.attempt_id)
        .order_by(DialogueTurn.position)
    ).all()
    if len(rows) != target:
        raise InputIdentityConflict("Persisted Dialogue turn count does not match")

    try:
        identities = [
            _turn_identity(frozen, row, recording, revision, position)
            for position, (frozen, (row, recording)) in enumerate(zip(turns, rows, strict=True), 1)
        ]
    except InputIdentityConflict:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise InputIdentityConflict("Invalid Dialogue recording or ASR evidence") from exc
    for key in ("turn_id", "recording_id", "asr_evidence_id"):
        if len({identity[key] for identity in identities}) != target:
            raise InputIdentityConflict("Duplicate Dialogue turn, recording or ASR identity")
    return turns, identities
