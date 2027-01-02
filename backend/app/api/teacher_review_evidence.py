"""Read protected materials from the frozen input selected for teacher review."""

import math
import re
from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.api.assessment_repetition import get_recording_store
from app.api.db import get_db
from app.api.teacher_auth import require_review_teacher
from app.api.teacher_scoring import ScoreView, score_view
from app.evaluation import (
    asr_contract,
    dialogue_acoustic_contract,
    dialogue_text_contract,
    iflytek_ise,
    qa_acoustic_contract,
    qa_formal_text_contract,
    speaking_acoustic_contract,
    speaking_qwen_contract,
    speaking_text_contract,
    speaking_text_execution_contract,
)
from app.evaluation.identity import InputIdentityConflict
from app.evaluation.models import EvaluationJob, RawEvaluation
from app.evaluation.source_identity import recording_input
from app.evaluation.speaking_asr_models import SpeakingFormalASROperation
from app.media.audio_inspection import AudioError
from app.media.recording import Recording
from app.media.recording_merge import merge_recordings
from app.media.recording_store import RecordingStore
from app.papers.paper import PaperEntry
from app.scoring.models import AutomaticTaskScore
from app.sessions.assessment_session import TEACHER_MANAGEMENT_SCOPE, AssessmentSession, SessionTask
from app.sessions.close_manifest import CloseManifestEntry
from app.sessions.submission import Playback, Submission
from app.task_types.speaking_asr import SpeakingASR
from app.task_types.speaking_guidance import GuidanceAudio, SpeakingHelpRequest
from app.taskbank.import_service import SLOT_COLUMNS
from app.taskbank.models import TaskIdentity, TaskRevision

router = APIRouter(
    prefix="/teacher/sessions/{session_id}/reviews/{task_id}/evidence",
    dependencies=[Depends(require_review_teacher)],
)
db_dependency = Depends(get_db)
store_dependency = Depends(get_recording_store)
_PRIVATE_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
_AUDIO_TYPE = re.compile(r"audio/[a-z0-9][a-z0-9!#$&^_.+\-]*")

Number = int | float
_ENERGY_FIELDS = (
    "audio_duration_seconds",
    "energy_active_duration_seconds",
    "energy_active_ratio",
    "mean_active_frame_rms_dbfs",
    "internal_long_low_energy_gap_count",
)
_SPEAKING_FIELDS = (
    "total_audio_duration_seconds",
    "total_energy_active_duration_seconds",
    "overall_energy_active_ratio",
    "mean_active_frame_rms_dbfs",
    "internal_long_low_energy_gap_count",
    "internal_long_low_energy_gap_density",
    "mean_active_rms_dbfs",
    "total_long_low_energy_gap_count",
)
_SPEAKING_ASR = (speaking_qwen_contract.SOURCE, speaking_qwen_contract.VERSION)
_MEASUREMENTS = {
    (iflytek_ise.SOURCE, iflytek_ise.VERSION): ("scores", iflytek_ise.SCORES),
    (qa_formal_text_contract.SOURCE, qa_formal_text_contract.VERSION): (
        "evaluation",
        qa_formal_text_contract.BANDS,
    ),
    (dialogue_text_contract.SOURCE, dialogue_text_contract.VERSION): (
        "evaluation",
        dialogue_text_contract.BANDS,
    ),
    (qa_acoustic_contract.SOURCE, qa_acoustic_contract.VERSION): ("metrics", _ENERGY_FIELDS),
    **{
        contract: ("aggregate", _SPEAKING_FIELDS)
        for contract in speaking_acoustic_contract.CONTRACTS
    },
    **{
        (source, speaking_text_execution_contract.VERSION): (
            "evaluation",
            speaking_text_contract.BANDS,
        )
        for source in (
            speaking_text_execution_contract.QWEN_SOURCE,
            speaking_text_execution_contract.DEEPSEEK_SOURCE,
        )
    },
}


class RecordingView(BaseModel):
    recording_id: UUID
    url: str


class TranscriptView(BaseModel):
    source: Literal["FORMAL_ASR", "PROCESS_ASR"]
    status: Literal["TEXT", "NO_TEXT"]
    text: str | None


class Answer(BaseModel):
    replay_count: int


class InstructionAnswer(Answer):
    task_type: Literal["instruction"] = "instruction"
    selected_choice_id: str
    correct_choice_id: str | None


class RepetitionAnswer(Answer):
    task_type: Literal["repetition"] = "repetition"
    reference_text: str | None
    recording: RecordingView


class QAAnswer(Answer):
    task_type: Literal["qa"] = "qa"
    recording: RecordingView
    transcript: TranscriptView | None


class DialogueTurnView(BaseModel):
    turn_id: UUID
    position: int
    question: str
    source: Literal["PRESET", "LLM"]
    replay_count: int
    recording: RecordingView
    transcript: TranscriptView | None


class DialogueAnswer(Answer):
    task_type: Literal["dialogue"] = "dialogue"
    turns: list[DialogueTurnView]


class SpeakingSegmentView(BaseModel):
    segment_id: UUID
    position: int
    duration_seconds: float
    recording: RecordingView
    transcript: TranscriptView | None


class DeliveredHelp(BaseModel):
    help_request_id: UUID
    position: int
    text: str


class SpeakingAnswer(Answer):
    task_type: Literal["speaking"] = "speaking"
    segments: list[SpeakingSegmentView]
    delivered_help: list[DeliveredHelp]
    effective_help_count: int


class MeasurementView(BaseModel):
    evaluation_id: UUID
    source: str
    version: str
    values: dict[str, Number]
    turns: dict[int, dict[str, Number]] = Field(default_factory=dict)


class EvidenceView(BaseModel):
    session_id: UUID
    manifest_id: UUID
    session_task_id: UUID
    submission_id: UUID
    paper_entry_id: UUID
    task_revision_id: UUID
    revision_version: int
    prompt_text: str
    guide_text: str | None
    material_description: str | None
    images: dict[str, str]
    answer: Annotated[
        InstructionAnswer | RepetitionAnswer | QAAnswer | DialogueAnswer | SpeakingAnswer,
        Field(discriminator="task_type"),
    ]
    automatic_score: ScoreView | None
    evaluations: list[MeasurementView]


@dataclass(frozen=True)
class ClosedTask:
    selected: CloseManifestEntry
    entry: PaperEntry
    submission: Submission
    revision: TaskRevision
    bank_id: UUID


def _closed_task(db, session_id, task_id):
    row = db.execute(
        select(CloseManifestEntry, PaperEntry, Submission, TaskRevision, TaskIdentity.bank_id)
        .select_from(CloseManifestEntry)
        .join(AssessmentSession, AssessmentSession.session_id == CloseManifestEntry.session_id)
        .join(SessionTask, SessionTask.session_task_id == CloseManifestEntry.session_task_id)
        .join(Submission, Submission.submission_id == CloseManifestEntry.submission_id)
        .join(PaperEntry, PaperEntry.paper_entry_id == SessionTask.paper_entry_id)
        .join(TaskRevision, TaskRevision.task_revision_id == PaperEntry.task_revision_id)
        .join(TaskIdentity, TaskIdentity.task_id == TaskRevision.task_id)
        .where(
            CloseManifestEntry.session_id == session_id,
            CloseManifestEntry.session_task_id == task_id,
            AssessmentSession.status.in_(("INPUT_CLOSED", "COMPLETED")),
            AssessmentSession.scope == TEACHER_MANAGEMENT_SCOPE,
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(404, "Review evidence not found")
    return ClosedTask(*row)


def _recording_view(base, recording_id):
    return RecordingView(recording_id=recording_id, url=f"{base}/recordings/{recording_id}")


def transcript_view(source, status, value):
    if status in ("TEXT", "TRANSCRIBED") and isinstance(value, str) and value.strip():
        return TranscriptView(source=source, status="TEXT", text=value)
    if status in ("NO_TEXT", "NO_RECOGNIZED_SPEECH") and value is None:
        return TranscriptView(source=source, status="NO_TEXT", text=None)
    return None


def ready_evaluation_query():
    return (
        select(EvaluationJob, RawEvaluation)
        .join(RawEvaluation, RawEvaluation.job_id == EvaluationJob.job_id)
        .where(
            EvaluationJob.status == "READY",
            RawEvaluation.status == "READY",
            RawEvaluation.input_fingerprint == EvaluationJob.input_fingerprint,
            RawEvaluation.input_refs == EvaluationJob.input_refs,
        )
        .order_by(EvaluationJob.requirement_index)
    )


def _ready_evaluations(db, task):
    return db.execute(
        ready_evaluation_query().where(
            EvaluationJob.submission_id == task.submission.submission_id,
            EvaluationJob.paper_entry_id == task.entry.paper_entry_id,
        )
    ).all()


def _numbers(data, fields):
    return {
        key: value
        for key in fields
        if type(value := data.get(key)) in (int, float) and math.isfinite(value)
    }


def _measurements(rows):
    output = []
    for job, raw in rows:
        identity = (job.requirement["source"], job.requirement["version"])
        if identity in _MEASUREMENTS:
            key, fields = _MEASUREMENTS[identity]
            values = _numbers(raw.payload[key], fields)
            turns = {}
        elif identity == (dialogue_acoustic_contract.SOURCE, dialogue_acoustic_contract.VERSION):
            values = {}
            turns = {
                turn["position"]: _numbers(turn["metrics"], _ENERGY_FIELDS)
                for turn in raw.payload["turns"]
            }
        else:
            continue
        output.append(
            MeasurementView(
                evaluation_id=raw.evaluation_id,
                source=identity[0],
                version=identity[1],
                values=values,
                turns=turns,
            )
        )
    return output


def _qa_transcript(db, submission, rows):
    try:
        identity = recording_input(db, submission)
    except InputIdentityConflict:
        return None
    return qa_transcript_from_evidence(identity, rows)


def qa_transcript_from_evidence(identity, rows):
    for job, raw in rows:
        if (job.requirement["source"], job.requirement["version"]) != (
            asr_contract.SOURCE,
            asr_contract.VERSION,
        ):
            continue
        refs = raw.input_refs.get("dependencies", {})
        if all(refs.get(k) == identity[k] for k in ("recording_id", "sha256", "media_type")):
            return transcript_view("FORMAL_ASR", raw.payload.get("status"), raw.payload.get("text"))
    return None


def _speaking_transcripts(db, task):
    op = SpeakingFormalASROperation
    source, version = _SPEAKING_ASR
    formal = {
        item.segment_id: item
        for item in db.scalars(
            select(op)
            .join(EvaluationJob, EvaluationJob.job_id == op.job_id)
            .where(
                op.submission_id == task.submission.submission_id,
                op.status == "READY",
                EvaluationJob.paper_entry_id == task.entry.paper_entry_id,
                EvaluationJob.requirement["source"].astext == source,
                EvaluationJob.requirement["version"].astext == version,
            )
            .order_by(EvaluationJob.requirement_index.desc())
        )
    }
    process = {
        item.operation_id: item
        for item in db.scalars(
            select(SpeakingASR).where(
                SpeakingASR.attempt_id == task.submission.attempt_id,
                SpeakingASR.status == "READY",
            )
        )
    }
    transcripts = {}
    for item in task.submission.inputs["segments"]:
        segment_id, recording_id = UUID(item["segment_id"]), UUID(item["recording_id"])
        result = formal.get(segment_id)
        if (
            result
            and result.recording_id == recording_id
            and result.audio_input["position"] == item["position"]
        ):
            transcript = transcript_view(
                "FORMAL_ASR", result.result.get("status"), result.result.get("text")
            )
        else:
            attempt = process.get(UUID(item["asr_operation_id"]))
            transcript = (
                transcript_view("PROCESS_ASR", attempt.semantic, attempt.transcript)
                if attempt
                and (attempt.segment_id, attempt.recording_id, attempt.sha256)
                == (segment_id, recording_id, item["sha256"])
                else None
            )
        transcripts[segment_id] = transcript
    return transcripts


def _delivered_help(db, submission):
    return [
        DeliveredHelp(
            help_request_id=row.help_request_id, position=row.position, text=row.guidance_text
        )
        for fact in submission.inputs["delivered_help"]
        if (
            row := db.scalar(
                select(SpeakingHelpRequest)
                .join(
                    GuidanceAudio,
                    GuidanceAudio.help_request_id == SpeakingHelpRequest.help_request_id,
                )
                .join(Playback, Playback.guidance_audio_id == GuidanceAudio.audio_id)
                .where(
                    SpeakingHelpRequest.help_request_id == UUID(fact["help_request_id"]),
                    SpeakingHelpRequest.attempt_id == submission.attempt_id,
                    SpeakingHelpRequest.status == "DELIVERED",
                    GuidanceAudio.audio_id == UUID(fact["guidance_audio_id"]),
                    Playback.playback_id == UUID(fact["delivery_playback_id"]),
                    Playback.attempt_id == submission.attempt_id,
                    Playback.status == "COMPLETED",
                )
            )
        )
        is not None
    ]


def _answer(db, task, rows, base):
    revision, submission = task.revision, task.submission
    inputs = submission.inputs
    match revision.task_type:
        case "instruction":
            return InstructionAnswer(
                selected_choice_id=inputs["selected_choice_id"],
                correct_choice_id=revision.reference_answer,
                replay_count=len(inputs["replay_playback_ids"]),
            )
        case "repetition":
            return RepetitionAnswer(
                reference_text=revision.reference_answer,
                recording=_recording_view(base, inputs["recording_id"]),
                replay_count=len(inputs["replay_playback_ids"]),
            )
        case "qa":
            return QAAnswer(
                recording=_recording_view(base, inputs["recording_id"]),
                transcript=_qa_transcript(db, submission, rows),
                replay_count=len(inputs["replay_playback_ids"]),
            )
        case "dialogue":
            return DialogueAnswer(
                replay_count=inputs["replay_count"],
                turns=[
                    DialogueTurnView(
                        turn_id=turn["turn_id"],
                        position=turn["position"],
                        question=turn["question"],
                        source=turn["source"],
                        replay_count=turn["replay_count"],
                        recording=_recording_view(base, turn["recording_id"]),
                        transcript=transcript_view(
                            "PROCESS_ASR", turn["asr"]["semantic"], turn["asr"]["transcript"]
                        ),
                    )
                    for turn in inputs["turns"]
                ],
            )
        case "speaking":
            transcripts = _speaking_transcripts(db, task)
            return SpeakingAnswer(
                replay_count=inputs["replay_count"],
                effective_help_count=inputs["effective_help_count"],
                delivered_help=_delivered_help(db, submission),
                segments=[
                    SpeakingSegmentView(
                        segment_id=item["segment_id"],
                        position=item["position"],
                        duration_seconds=item["duration_seconds"],
                        recording=_recording_view(base, item["recording_id"]),
                        transcript=transcripts[UUID(item["segment_id"])],
                    )
                    for item in inputs["segments"]
                ],
            )
        case _:
            raise HTTPException(409, "Unsupported review evidence type")


@router.get("", response_model=EvidenceView)
def review_evidence(
    session_id: UUID, task_id: UUID, response: Response, db: Session = db_dependency
):
    response.headers.update(_PRIVATE_HEADERS)
    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    task = _closed_task(db, session_id, task_id)
    rev = task.revision
    evaluations = _ready_evaluations(db, task)
    score = db.scalar(
        select(AutomaticTaskScore).where(
            AutomaticTaskScore.manifest_id == task.selected.manifest_id,
            AutomaticTaskScore.session_task_id == task_id,
            AutomaticTaskScore.submission_id == task.submission.submission_id,
        )
    )
    base = f"/teacher/sessions/{session_id}/reviews/{task_id}/evidence"
    images = (
        f"/teacher/banks/{task.bank_id}/tasks/{rev.task_id}/revisions/{rev.task_revision_id}/images"
    )
    return EvidenceView(
        session_id=session_id,
        manifest_id=task.selected.manifest_id,
        session_task_id=task_id,
        submission_id=task.submission.submission_id,
        paper_entry_id=task.entry.paper_entry_id,
        task_revision_id=rev.task_revision_id,
        revision_version=rev.version,
        prompt_text=rev.prompt_text,
        guide_text=rev.guide_text,
        material_description=rev.material_description,
        images={
            slot: f"{images}/{slot}"
            for slot, column in SLOT_COLUMNS.items()
            if getattr(rev, column) is not None
        },
        answer=_answer(db, task, evaluations, base),
        automatic_score=score_view(score),
        evaluations=_measurements(evaluations),
    )


def frozen_recordings(task_type: str, inputs: dict):
    match task_type:
        case "repetition" | "qa":
            return (inputs,)
        case "dialogue":
            return inputs["turns"]
        case "speaking":
            return inputs["segments"]
        case _:
            return ()


def _checked_recording(task: ClosedTask, frozen: dict, row: Recording | None):
    if (
        row is None
        or row.status != "SAVED"
        or row.attempt_id != task.submission.attempt_id
        or (str(row.dialogue_turn_id) if row.dialogue_turn_id else None) != frozen.get("turn_id")
        or any(
            getattr(row, key) != frozen[key]
            for key in ("sha256", "media_type", "storage_ref")
            if key in frozen
        )
        or not row.media_type
        or not _AUDIO_TYPE.fullmatch(row.media_type)
    ):
        raise HTTPException(404, "Recording unavailable")
    return row.storage_ref, row.sha256, row.media_type


def _original_recording(store, source):
    ref, digest, media_type = source
    try:
        data = store.read(ref, digest)
    except (ValueError, OSError):
        raise HTTPException(404, "Recording unavailable") from None
    return Response(data, media_type=media_type, headers=_PRIVATE_HEADERS)


@router.get("/recordings/{recording_id}")
def review_recording(
    session_id: UUID,
    task_id: UUID,
    recording_id: UUID,
    db: Session = db_dependency,
    store: RecordingStore = store_dependency,
):
    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    task = _closed_task(db, session_id, task_id)
    frozen = next(
        (
            item
            for item in frozen_recordings(task.revision.task_type, task.submission.inputs)
            if item["recording_id"] == str(recording_id)
        ),
        None,
    )
    if frozen is None:
        raise HTTPException(404, "Recording not selected for review")
    source = _checked_recording(task, frozen, db.get(Recording, recording_id))
    db.rollback()
    return _original_recording(store, source)


@router.get("/recording", name="complete_review_recording")
def complete_review_recording(
    session_id: UUID,
    task_id: UUID,
    db: Session = db_dependency,
    store: RecordingStore = store_dependency,
):
    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    task = _closed_task(db, session_id, task_id)
    task_type = task.revision.task_type
    frozen = frozen_recordings(task_type, task.submission.inputs)
    if not frozen:
        raise HTTPException(404, "Recording not selected for review")
    ids = [UUID(item["recording_id"]) for item in frozen]
    recordings = {
        row.recording_id: row
        for row in db.scalars(select(Recording).where(Recording.recording_id.in_(ids)))
    }
    sources = [
        _checked_recording(task, item, recordings.get(recording_id))
        for item, recording_id in zip(frozen, ids, strict=True)
    ]
    db.rollback()
    if task_type in ("repetition", "qa"):
        return _original_recording(store, sources[0])
    try:
        audio = merge_recordings(store, ((ref, digest) for ref, digest, _ in sources))
    except AudioError as exc:
        if exc.code in ("AUDIO_MISSING", "AUDIO_DIGEST_MISMATCH"):
            raise HTTPException(404, "Recording unavailable") from None
        if exc.code == "AUDIO_RESOURCE_LIMIT":
            raise HTTPException(503, detail={"code": exc.code}) from None
        raise HTTPException(503, "Recording conversion unavailable") from None
    except OSError:
        raise HTTPException(404, "Recording unavailable") from None
    return Response(audio, media_type="audio/wav", headers=_PRIVATE_HEADERS)
