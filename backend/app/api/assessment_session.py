"""Assessment session identity and current input facts, without mutations."""

from uuid import UUID

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.assessment_auth import assessment_read_db, require_read_session_access
from app.api.assessment_repetition import get_recording_store
from app.api.teacher_api import get_audio_store
from app.media.fixed_audio import AudioStore
from app.media.recording import Recording
from app.media.recording_store import RecordingStore
from app.papers.paper import PaperEntry
from app.scoring.models import FinalScoreResult
from app.sessions.assessment_session import AssessmentSession, Attempt, SessionTask
from app.sessions.submission import Submission, playback_facts
from app.task_types import dialogue_assessment, speaking_state
from app.task_types.dispatch import RECORDINGS, SUPPORTED, simple_actions
from app.taskbank.models import TaskRevision

router = APIRouter(prefix="/assessment")
authorized_dependency = Depends(require_read_session_access)
read_db_dependency = Depends(assessment_read_db)
audio_store_dependency = Depends(get_audio_store)
recording_store_dependency = Depends(get_recording_store)


class TaskState(BaseModel):
    session_task_id: UUID
    paper_entry_id: UUID
    position: int
    task_type: str
    attempt_id: UUID | None
    attempt_status: str | None
    submission_exists: bool
    guide_complete: bool
    initial_prompt_complete: bool
    playback_in_progress: bool
    recording_in_progress: bool
    saved_recording_ids: list[UUID]
    allowed_actions: list[str]
    speaking: dict | None = None
    dialogue: dict | None = None


class SessionState(BaseModel):
    session_id: UUID
    paper_id: UUID
    status: str
    input_closed: bool
    final_result_available: bool
    allowed_actions: list[str]
    tasks: list[TaskState]


@router.get("/sessions/{session_id}", response_model=SessionState)
def session_state(
    session_id: UUID,
    response: Response,
    authorized: UUID = authorized_dependency,
    db: Session = read_db_dependency,
    store: AudioStore = audio_store_dependency,
    recording_store: RecordingStore = recording_store_dependency,
):
    owner = db.get(AssessmentSession, authorized)
    rows = db.execute(
        select(SessionTask, PaperEntry.position, TaskRevision.task_type, TaskRevision.guide_text)
        .join(PaperEntry, PaperEntry.paper_entry_id == SessionTask.paper_entry_id)
        .join(TaskRevision, TaskRevision.task_revision_id == PaperEntry.task_revision_id)
        .where(SessionTask.session_id == session_id)
        .order_by(PaperEntry.position, PaperEntry.paper_entry_id)
    ).all()
    tasks = []
    for task, position, task_type, guide_text in rows:
        attempt = db.get(Attempt, task.current_attempt_id) if task.current_attempt_id else None
        submission_id = (
            attempt
            and db.scalar(
                select(Submission.submission_id).where(
                    Submission.attempt_id == attempt.attempt_id,
                    Submission.session_task_id == task.session_task_id,
                )
            )
        ) or None
        submission = submission_id is not None
        recordings = (
            list(db.scalars(select(Recording).where(Recording.attempt_id == attempt.attempt_id)))
            if attempt and task_type in RECORDINGS and task_type != "dialogue"
            else []
        )
        recording_in_progress = any(r.status == "STARTED" for r in recordings)
        saved_recording_ids = [r.recording_id for r in recordings if r.status == "SAVED"]
        playback = (
            playback_facts(db, attempt.attempt_id, guide_text)
            if attempt and task_type != "dialogue"
            else None
        )
        guide_complete = bool(playback and playback.guide_complete)
        initial_complete = bool(playback and playback.initial_complete)
        playback_in_progress = bool(playback and playback.busy)
        actions = []
        speaking = None
        in_progress = owner.status == "IN_PROGRESS"
        dialogue = None
        if attempt and task_type == "dialogue":
            repo = dialogue_assessment.repository(
                db, session_id, task.session_task_id, attempt.attempt_id
            )
            actions, dialogue = dialogue_assessment.project(
                repo, task, attempt, owner.status, store, recording_store, submission_id
            )
            guide_complete = dialogue.pop("guide_complete", False)
            initial_complete = bool(dialogue.get("initial_playback_id"))
            playback_in_progress = dialogue.pop("playback_in_progress", False)
            recording_in_progress = dialogue.pop("recording_in_progress", False)
            saved_recording_ids = dialogue.pop("saved_recording_ids", [])
            audio_id = dialogue.get("audio_id")
            base = f"/assessment/sessions/{session_id}/tasks/{task.session_task_id}"
            if dialogue.get("source") == "LLM":
                base += f"/attempts/{attempt.attempt_id}/turns/{dialogue['turn_id']}"
            dialogue["audio_url"] = f"{base}/audio/{audio_id}" if audio_id else None
        elif attempt and task_type == "speaking":
            actions, speaking = speaking_state.project(
                db,
                task,
                attempt,
                playback,
                recordings,
                submission_id,
                store,
                recording_store,
                in_progress,
            )
            audio = speaking["guidance_audio"]
            if audio:
                audio["audio_url"] = (
                    f"/assessment/sessions/{session_id}/tasks/{task.session_task_id}/guidance-audio/{audio['audio_id']}"
                    if audio.pop("available")
                    else None
                )
        elif in_progress and task_type in SUPPORTED:
            if attempt is None:
                actions = ["START_ATTEMPT"]
            elif attempt.status == "OPEN":
                actions = simple_actions(
                    db,
                    task_type,
                    task.paper_entry_id,
                    playback,
                    recording_in_progress,
                    saved_recording_ids,
                )
            else:
                actions = ["REDO_ATTEMPT"]
        tasks.append(
            TaskState(
                session_task_id=task.session_task_id,
                paper_entry_id=task.paper_entry_id,
                position=position,
                task_type=task_type,
                attempt_id=attempt.attempt_id if attempt else None,
                attempt_status=attempt.status if attempt else None,
                submission_exists=submission,
                guide_complete=guide_complete,
                initial_prompt_complete=initial_complete,
                playback_in_progress=playback_in_progress,
                recording_in_progress=recording_in_progress,
                saved_recording_ids=saved_recording_ids,
                allowed_actions=actions,
                speaking=speaking,
                dialogue=dialogue,
            )
        )
    expected_entries = set(
        db.scalars(select(PaperEntry.paper_entry_id).where(PaperEntry.paper_id == owner.paper_id))
    )
    can_close = (
        owner.status == "IN_PROGRESS"
        and expected_entries == {t.paper_entry_id for t in tasks}
        and all(t.attempt_status == "SEALED" and t.submission_exists for t in tasks)
    )
    final_exists = bool(
        db.scalar(
            select(FinalScoreResult.result_id).where(
                FinalScoreResult.session_id == owner.session_id
            )
        )
    )
    response.headers["Cache-Control"] = "no-store"
    return SessionState(
        session_id=owner.session_id,
        paper_id=owner.paper_id,
        status=owner.status,
        input_closed=owner.status in ("INPUT_CLOSED", "COMPLETED"),
        final_result_available=final_exists,
        allowed_actions=["CLOSE_SESSION"] if can_close else [],
        tasks=tasks,
    )
