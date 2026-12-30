"""Explicit capabilities for task types with an implemented assessment flow."""

from collections.abc import Callable
from dataclasses import dataclass

from app.task_types import dialogue_assessment, simple_recording, speaking, speaking_playback


@dataclass(frozen=True)
class RecordingActions:
    start: Callable
    cancel: Callable
    save: Callable
    inspect_audio: bool


_simple = RecordingActions(
    simple_recording.start_recording,
    simple_recording.cancel_recording,
    simple_recording.save_recording,
    False,
)
RECORDINGS = {
    "dialogue": RecordingActions(
        dialogue_assessment.start, dialogue_assessment.cancel, dialogue_assessment.save, True
    ),
    "qa": _simple,
    "repetition": _simple,
    "speaking": RecordingActions(speaking.start, speaking.cancel, speaking.save, True),
}
SPECIAL_PLAYBACK = {"speaking": speaking_playback}
_SIMPLE_SUBMIT = {
    "instruction": "SUBMIT_INSTRUCTION",
    "qa": "SUBMIT_QA",
    "repetition": "SUBMIT_REPETITION",
}
STANDARD_PLAYBACK = {*_SIMPLE_SUBMIT, "speaking"}
SUPPORTED = STANDARD_PLAYBACK | {"dialogue"}


def recording_actions(task_type):
    if task_type not in RECORDINGS:
        raise ValueError("Unsupported task type")
    return RECORDINGS[task_type]


def simple_actions(db, task_type, entry_id, playback, recording_in_progress, saved_recording_ids):
    if recording_in_progress:
        return ["UPLOAD_RECORDING", "CANCEL_RECORDING", "REDO_ATTEMPT"]
    actions = playback.fixed_actions(db, entry_id, include_replay=True)
    if playback.answer_ready:
        if task_type in RECORDINGS:
            actions.append("START_RECORDING")
        if task_type not in RECORDINGS or saved_recording_ids:
            actions.append(_SIMPLE_SUBMIT[task_type])
    return actions
