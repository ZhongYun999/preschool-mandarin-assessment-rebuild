"""Batch read the selected submission evidence used by the result workbook."""

from collections import defaultdict
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.api.teacher_review_evidence import (
    frozen_recordings,
    qa_transcript_from_evidence,
    ready_evaluation_query,
    transcript_view,
)
from app.evaluation import (
    dialogue_text_contract,
    qa_formal_text_contract,
    speaking_qwen_contract,
    speaking_text_contract,
    speaking_text_execution_contract,
)
from app.evaluation.models import EvaluationJob
from app.evaluation.speaking_asr_models import SpeakingFormalASROperation
from app.media.recording import Recording
from app.papers.paper import PaperEntry
from app.sessions.assessment_session import TEACHER_MANAGEMENT_SCOPE, SessionTask
from app.sessions.close_manifest import CloseManifestEntry
from app.sessions.submission import Submission
from app.task_types.speaking_asr import SpeakingASR
from app.taskbank.models import TaskIdentity, TaskRevision

_FORMAL_SPEAKING = (speaking_qwen_contract.SOURCE, speaking_qwen_contract.VERSION)
_TEXT_DIMENSIONS = {
    (
        qa_formal_text_contract.SOURCE,
        qa_formal_text_contract.VERSION,
    ): qa_formal_text_contract.BANDS,
    (dialogue_text_contract.SOURCE, dialogue_text_contract.VERSION): dialogue_text_contract.BANDS,
    **{
        (source, speaking_text_execution_contract.VERSION): speaking_text_contract.BANDS
        for source in (
            speaking_text_execution_contract.QWEN_SOURCE,
            speaking_text_execution_contract.DEEPSEEK_SOURCE,
        )
    },
}
_REASON_LABELS = {
    "grammar": "语法",
    "semantic": "语义",
    "pragmatic": "语用",
    "completeness": "完整性",
    "participation_interaction": "参与互动",
    "vocabulary_grammar": "词汇语法",
    "relevance_pragmatics": "关联语用",
    "content_coherence": "内容连贯",
    "expression_naturalness": "表达自然度",
}


@dataclass(frozen=True)
class TaskEvidence:
    answer: str | None = None
    transcript: str | None = None
    has_recording: bool = False
    dimension_reasons: str | None = None
    review_recommended: bool | str | None = None
    review_reasons: str | None = None


def frozen_task_rows(db: Session, sessions):
    ids = {row.AssessmentSession.session_id for row in sessions}
    evidence_ids = {
        row.AssessmentSession.session_id
        for row in sessions
        if row.AssessmentSession.scope == TEACHER_MANAGEMENT_SCOPE
        and row.AssessmentSession.status in ("INPUT_CLOSED", "COMPLETED")
    }
    return db.execute(
        select(SessionTask, PaperEntry, TaskRevision, TaskIdentity, Submission)
        .select_from(SessionTask)
        .join(PaperEntry, PaperEntry.paper_entry_id == SessionTask.paper_entry_id)
        .join(TaskRevision, TaskRevision.task_revision_id == PaperEntry.task_revision_id)
        .join(TaskIdentity, TaskIdentity.task_id == TaskRevision.task_id)
        .outerjoin(
            CloseManifestEntry,
            and_(
                CloseManifestEntry.session_task_id == SessionTask.session_task_id,
                CloseManifestEntry.session_id == SessionTask.session_id,
                SessionTask.session_id.in_(evidence_ids),
            ),
        )
        .outerjoin(Submission, Submission.submission_id == CloseManifestEntry.submission_id)
        .where(SessionTask.session_id.in_(ids))
        .order_by(SessionTask.session_id, PaperEntry.position)
    ).all()


def _source(job):
    return job.requirement.get("source"), job.requirement.get("version")


def _nonblank(value):
    return value if isinstance(value, str) and value.strip() else None


def _reasons(evaluations):
    text_rows = [(job, raw) for job, raw in evaluations if _source(job) in _TEXT_DIMENSIONS]
    dimension_reasons, recommendations, review_reasons = [], [], []
    for job, raw in text_rows:
        source = job.requirement["source"]
        prefix = f"{source} / " if len(text_rows) > 1 else ""
        payload = raw.payload.get("evaluation")
        if not isinstance(payload, dict):
            continue
        dimensions = payload.get("dimension_reasons")
        if isinstance(dimensions, dict):
            for band in _TEXT_DIMENSIONS[_source(job)]:
                key = band.removesuffix("_score")
                if reason := _nonblank(dimensions.get(key)):
                    dimension_reasons.append(f"{prefix}{_REASON_LABELS[key]}：{reason}")
        recommended = payload.get("review_recommended")
        if type(recommended) is bool:
            recommendations.append((source, recommended))
        reasons = payload.get("review_reasons")
        if isinstance(reasons, list):
            review_reasons.extend(f"{prefix}{reason}" for reason in reasons if _nonblank(reason))
    recommendation = None
    if len(recommendations) == 1:
        recommendation = recommendations[0][1]
    elif recommendations:
        recommendation = "\n".join(
            f"{source}：{'是' if value else '否'}" for source, value in recommendations
        )
    return (
        "\n".join(dimension_reasons) or None,
        recommendation,
        "\n".join(review_reasons) or None,
    )


def _qa_text(submission, recording, evaluations):
    if (
        recording is None
        or recording.status != "SAVED"
        or recording.attempt_id != submission.attempt_id
    ):
        return None
    transcript = qa_transcript_from_evidence(
        {
            "recording_id": str(recording.recording_id),
            "sha256": recording.sha256,
            "media_type": recording.media_type,
        },
        evaluations,
    )
    return transcript.text if transcript else None


def _speaking_text(submission, evaluations, pending, by_operation):
    candidates = [
        part
        for job, raw in evaluations
        if _source(job) == _FORMAL_SPEAKING and isinstance(raw.payload.get("segments"), list)
        for part in raw.payload["segments"]
    ]
    formal = {
        (part["segment_id"], part["recording_id"], part["position"]): part for part in candidates
    }
    transcripts = []
    for part in submission.inputs["segments"]:
        key = (part["segment_id"], part["recording_id"], part["position"])
        saved = formal.get(key) or pending.get(key)
        if saved is not None:
            transcript = transcript_view("FORMAL_ASR", saved.get("status"), saved.get("text"))
        else:
            process = by_operation.get(UUID(part["asr_operation_id"]))
            transcript = None
            if process is not None and (
                process.attempt_id,
                str(process.segment_id),
                str(process.recording_id),
                process.sha256,
            ) == (submission.attempt_id, *key[:2], part["sha256"]):
                transcript = transcript_view("PROCESS_ASR", process.semantic, process.transcript)
        if transcript is not None and transcript.text is not None:
            source = "正式 ASR" if transcript.source == "FORMAL_ASR" else "过程 ASR"
            transcripts.append(f"第 {part['position']} 段 [{source}]：{transcript.text}")
    return "\n".join(transcripts) or None


def load_task_evidence(db: Session, tasks, finalized, scores) -> dict[UUID, TaskEvidence]:
    selected = [row for row in tasks if row.Submission is not None]
    if not selected:
        return {}
    submission_ids = {row.Submission.submission_id for row in selected}
    evaluations = defaultdict(list)
    for job, raw in db.execute(
        ready_evaluation_query().where(EvaluationJob.submission_id.in_(submission_ids))
    ):
        evaluations[job.submission_id, job.paper_entry_id].append((job, raw))

    recording_ids, operation_ids, pending_ids = set(), set(), set()
    for row in selected:
        submission = row.Submission
        match row.TaskRevision.task_type:
            case "qa":
                recording_ids.add(UUID(submission.inputs["recording_id"]))
            case "speaking":
                operation_ids.update(
                    UUID(part["asr_operation_id"]) for part in submission.inputs["segments"]
                )
                if row.SessionTask.session_id not in finalized:
                    pending_ids.add(submission.submission_id)
    recordings = (
        {
            item.recording_id: item
            for item in db.scalars(
                select(Recording).where(Recording.recording_id.in_(recording_ids))
            )
        }
        if recording_ids
        else {}
    )
    by_operation = (
        {
            item.operation_id: item
            for item in db.scalars(
                select(SpeakingASR).where(
                    SpeakingASR.operation_id.in_(operation_ids), SpeakingASR.status == "READY"
                )
            )
        }
        if operation_ids
        else {}
    )
    pending = defaultdict(dict)
    if pending_ids:
        op = SpeakingFormalASROperation
        for item, entry_id in db.execute(
            select(op, EvaluationJob.paper_entry_id)
            .join(EvaluationJob, EvaluationJob.job_id == op.job_id)
            .where(
                op.submission_id.in_(pending_ids),
                op.status == "READY",
                EvaluationJob.requirement["source"].astext == _FORMAL_SPEAKING[0],
                EvaluationJob.requirement["version"].astext == _FORMAL_SPEAKING[1],
            )
            .order_by(EvaluationJob.requirement_index.desc())
        ):
            pending[item.submission_id, entry_id][
                str(item.segment_id), str(item.recording_id), item.audio_input["position"]
            ] = item.result

    evidence = {}
    for row in selected:
        task, submission, entry = row.SessionTask, row.Submission, row.PaperEntry
        task_type, inputs = row.TaskRevision.task_type, submission.inputs
        lookup = submission.submission_id, entry.paper_entry_id
        matched = evaluations[lookup]
        if task.session_id in finalized:
            score = scores.get(task.session_task_id)
            used_ids = (
                set(score.raw_evaluation_ids)
                if score and score.submission_id == submission.submission_id
                else set()
            )
            matched = [(job, raw) for job, raw in matched if str(raw.evaluation_id) in used_ids]

        answer = transcript = None
        match task_type:
            case "instruction":
                answer = inputs.get("selected_choice_id")
            case "qa":
                transcript = _qa_text(
                    submission, recordings.get(UUID(inputs["recording_id"])), matched
                )
            case "dialogue":
                answer = "\n".join(
                    f"第 {turn['position']} 轮：{turn['question']}" for turn in inputs["turns"]
                )
                transcript = (
                    "\n".join(
                        f"第 {turn['position']} 轮：{text}"
                        for turn in inputs["turns"]
                        if (
                            view := transcript_view(
                                "PROCESS_ASR", turn["asr"]["semantic"], turn["asr"]["transcript"]
                            )
                        )
                        and (text := view.text)
                    )
                    or None
                )
            case "speaking":
                transcript = _speaking_text(submission, matched, pending[lookup], by_operation)
        dimensions, recommendation, reasons = _reasons(matched)
        evidence[task.session_task_id] = TaskEvidence(
            answer,
            transcript,
            bool(frozen_recordings(task_type, inputs)),
            dimensions,
            recommendation,
            reasons,
        )
    return evidence
