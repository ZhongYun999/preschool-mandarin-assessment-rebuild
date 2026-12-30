"""Dialogue facts and single-event transitions for one Attempt.

Bind a fresh handler to locked, authorized session facts for each command. Persist
the transition with public Playback/Recording outcomes (including FAILED and
CANCELLED) before dispatch. Execution is a projection, not a separate journal.
The caller owns request deduplication, locks, resource verification and sealing.
"""

import json
import math
import re
from dataclasses import dataclass, replace
from enum import StrEnum
from itertools import pairwise
from uuid import UUID, uuid4

from app.media.audio_inspection import AudioInfo


def _invalid_constant(value: str):
    raise ValueError("Non-JSON numeric constant")


@dataclass(frozen=True)
class FrozenPrompt:
    paper_entry_id: UUID
    task_revision_id: UUID
    prompt_text: str
    audio_id: UUID
    target_rounds: int
    ai_followup_scope: str | None
    guide_audio_id: UUID | None = None

    def __post_init__(self):
        if type(self.target_rounds) is not int or self.target_rounds <= 0:
            raise ValueError("Dialogue requires a positive target")
        if not self.prompt_text.strip() or not self.audio_id:
            raise ValueError("Missing published prompt")


UNKNOWN = "EXTERNAL_OUTCOME_UNKNOWN"


class Step(StrEnum):
    GUIDE = "PLAYING_GUIDE"
    PLAY = "PLAYING_QUESTION"
    REPLAY = "REPLAYING_QUESTION"
    RECORD = "RECORDING_ANSWER"
    SAVE = "SAVING_ANSWER"
    ASR = "PROCESSING_ASR"
    ADVANCE = "GENERATING_QUESTION"
    TTS = "PREPARING_AUDIO"


@dataclass(frozen=True)
class Execution:
    """Media uses Playback/Recording IDs. ASR/LLM/TTS use (attempt, turn, step)."""

    attempt_id: UUID
    turn_id: UUID
    step: Step
    media_id: UUID | None = None
    generation: int = 0
    retries_left: int = 0
    error: str | None = None

    def __post_init__(self):
        if type(self.generation) is not int or self.generation < 0:
            raise ValueError("Invalid operation identity")
        needs_media = self.step in (Step.GUIDE, Step.PLAY, Step.REPLAY, Step.RECORD, Step.SAVE)
        if needs_media != (self.media_id is not None) or (
            needs_media and not isinstance(self.media_id, UUID)
        ):
            raise ValueError("Inconsistent media identity")
        if self.step in (Step.RECORD, Step.REPLAY) and (
            self.error is not None or self.retries_left or self.generation
        ):
            raise ValueError("No retry chain for recording start or replay")
        if self.error is not None and (not self.error.strip() or self.retries_left):
            raise ValueError("Invalid stopped operation")
        if type(self.retries_left) is not int or self.retries_left < 0:
            raise ValueError("Invalid remaining retry count")

    @property
    def stopped(self):
        return self.error is not None


@dataclass(frozen=True)
class Recognition:
    """Verified provider mapping and reference to original evidence."""

    evidence_id: UUID
    semantic: str
    transcript: str | None
    reason: str | None = None

    def __post_init__(self):
        if not self.evidence_id:
            raise ValueError("Missing ASR evidence")
        if (
            self.semantic == "TRANSCRIBED"
            and isinstance(self.transcript, str)
            and self.transcript.strip()
        ):
            return
        if (
            self.semantic == "NO_RECOGNIZED_SPEECH"
            and self.transcript in (None, "")
            and self.reason
            and self.reason.strip()
        ):
            return
        raise ValueError("Unconfirmed ASR result")


@dataclass(frozen=True)
class Answer:
    recording_id: UUID
    audio: AudioInfo
    recognition: Recognition | None = None

    def __post_init__(self):
        audio = self.audio
        if (
            not audio.has_audio
            or audio.byte_length <= 0
            or not math.isfinite(audio.duration_seconds)
            or audio.duration_seconds <= 0
            or not re.fullmatch("[0-9a-f]{64}", audio.sha256)
        ):
            raise ValueError("Invalid inspected recording")


@dataclass(frozen=True)
class Advancement:
    previous_turn_id: UUID
    generation: int


@dataclass(frozen=True)
class Turn:
    turn_id: UUID
    question: str
    audio_id: UUID | None
    advance: Advancement | None = None
    initial: UUID | None = None
    replays: tuple[UUID, ...] = ()
    answer: Answer | None = None

    def delivered(self, step: Step, playback_id: UUID):
        return playback_id in self.replays if step == Step.REPLAY else playback_id == self.initial

    @property
    def source(self):
        return "PRESET" if self.advance is None else "LLM"

    @property
    def complete(self):
        return bool(self.audio_id and self.initial and self.answer and self.answer.recognition)


@dataclass(frozen=True)
class Dialogue:
    attempt_id: UUID
    prompt: FrozenPrompt
    turns: tuple[Turn, ...]
    operation: Execution | None = None
    guide_playback_id: UUID | None = None

    @property
    def guide_complete(self):
        return self.prompt.guide_audio_id is None or self.guide_playback_id is not None

    @property
    def delivery_audio_id(self):
        return self.current.audio_id if self.guide_complete else self.prompt.guide_audio_id

    def __post_init__(self):
        if not self.turns or len(self.turns) > self.prompt.target_rounds:
            raise ValueError("Invalid dialogue length")
        first = self.turns[0]
        if (
            first.advance is not None
            or first.question != self.prompt.prompt_text
            or first.audio_id != self.prompt.audio_id
        ):
            raise ValueError("Wrong published question")
        if len({t.turn_id for t in self.turns}) != len(self.turns):
            raise ValueError("Duplicate turn")
        recordings = [t.answer.recording_id for t in self.turns if t.answer]
        if len(set(recordings)) != len(recordings):
            raise ValueError("Recording reused across turns")
        delivered = [d for t in self.turns for d in (t.initial, *t.replays) if d]
        if self.guide_playback_id is not None:
            if not self.prompt.guide_audio_id or not isinstance(self.guide_playback_id, UUID):
                raise ValueError("Unexpected guide receipt")
            delivered.append(self.guide_playback_id)
        if not self.guide_complete and (first.initial or len(self.turns) > 1):
            raise ValueError("Missing guide delivery")
        if len(set(delivered)) != len(delivered):
            raise ValueError("Duplicate playback receipt")
        for turn in self.turns:
            if any(not isinstance(r, UUID) for r in turn.replays) or (
                turn.initial is not None and not isinstance(turn.initial, UUID)
            ):
                raise ValueError("Invalid playback receipt")
            if turn.initial is None and turn.replays:
                raise ValueError("Replay without initial delivery")
        for previous, following in pairwise(self.turns):
            edge = following.advance
            if (
                not previous.complete
                or not edge
                or edge.previous_turn_id != previous.turn_id
                or type(edge.generation) is not int
                or edge.generation < 0
                or not following.question.strip()
            ):
                raise ValueError("Broken dialogue history")

        turn = self.current
        op = self.operation
        if op and (op.attempt_id != self.attempt_id or op.turn_id != turn.turn_id):
            raise ValueError("Operation outside current turn")
        if op and op.step in (Step.GUIDE, Step.PLAY, Step.REPLAY) and op.media_id in delivered:
            raise ValueError("Playback already delivered")
        if op and op.step in (Step.RECORD, Step.SAVE) and op.media_id in recordings:
            raise ValueError("Recording already accepted")
        if not turn.audio_id:
            valid = not turn.initial and not turn.answer and op and op.step == Step.TTS
        elif not turn.initial:
            valid = not turn.answer and (
                not op or op.step == (Step.PLAY if self.guide_complete else Step.GUIDE)
            )
        elif not turn.answer:
            valid = not op or op.step in (Step.REPLAY, Step.RECORD, Step.SAVE)
        elif not turn.answer.recognition:
            valid = op and op.step == Step.ASR
        elif len(self.turns) < self.prompt.target_rounds:
            valid = op and op.step == Step.ADVANCE
        else:
            valid = op is None
        if not valid:
            raise ValueError("Operation inconsistent with confirmed facts")

    @classmethod
    def start(cls, attempt_id: UUID, prompt: FrozenPrompt):
        return cls(attempt_id, prompt, (Turn(uuid4(), prompt.prompt_text, prompt.audio_id),))

    @property
    def current(self):
        return self.turns[-1]

    @property
    def current_round(self):
        return len(self.turns)

    @property
    def completed_rounds(self):
        return sum(turn.complete for turn in self.turns)

    @property
    def replay_count(self):
        return sum(len(turn.replays) for turn in self.turns)

    @property
    def phase(self):
        if self.operation:
            return "RECOVERABLE_ERROR" if self.operation.stopped else self.operation.step.value
        if not self.current.initial:
            return "QUESTION_READY"
        if not self.current.answer:
            return "WAITING_ANSWER"
        return "READY_TO_FINISH"


@dataclass(frozen=True)
class Access:
    session_status: str
    current_attempt_id: UUID | None
    attempt_status: str


class DialogueHandler:
    def __init__(self, state: Dialogue, access: Access, *, automatic_retries: int):
        if type(automatic_retries) is not int or automatic_retries < 0:
            raise ValueError("Invalid retry budget")
        self.state = state
        self.access = access
        self.automatic_retries = automatic_retries

    @property
    def _current(self):
        return (
            self.access.session_status == "IN_PROGRESS"
            and self.access.current_attempt_id == self.state.attempt_id
        )

    @property
    def allowed_actions(self) -> frozenset[str]:
        if not self._current:
            return frozenset()
        if self.access.attempt_status == "SEALED":
            return frozenset({"restart"})
        if self.access.attempt_status != "OPEN":
            return frozenset()
        normal = {
            "QUESTION_READY": {"play" if self.state.guide_complete else "guide"},
            "WAITING_ANSWER": {"replay", "record"},
            Step.RECORD: {"stop"},
            "RECOVERABLE_ERROR": {"retry"},
            "READY_TO_FINISH": {"finish"},
        }
        actions = {"restart", *normal.get(self.state.phase, ())}
        if self.state.operation and self.state.operation.step in (Step.RECORD, Step.SAVE):
            actions.add("release_lost_recording")
        return frozenset(actions)

    def _require(self, action: str, expected_attempt_id: UUID):
        if expected_attempt_id != self.state.attempt_id or action not in self.allowed_actions:
            raise ValueError("Stale or unavailable dialogue action")

    @property
    def pending_result(self) -> Execution | None:
        op = self.state.operation
        if self._current and self.access.attempt_status == "OPEN" and op and not op.stopped:
            return op
        return None

    def _pending(self, token: Execution, step: Step):
        if token is None or token != self.pending_result or token.step != step:
            raise ValueError("Stale or unexpected dialogue result")

    def _update(self, turn: Turn, step: Step | None = None, identity: UUID | None = None):
        operation = None
        if step:
            operation = Execution(
                self.state.attempt_id,
                turn.turn_id,
                step,
                identity,
                retries_left=0 if step in (Step.RECORD, Step.REPLAY) else self.automatic_retries,
            )
        turns = (
            self.state.turns
            if turn.turn_id != self.state.current.turn_id
            else self.state.turns[:-1]
        )
        return replace(self.state, turns=(*turns, turn), operation=operation)

    def play(
        self, turn_id: UUID, playback_id: UUID | None = None, *, replay: bool, guide: bool = False
    ):
        """A known Playback ID is a retransmission, never a new start."""
        if turn_id != self.state.current.turn_id:
            raise ValueError("Invalid playback turn")
        turn = self.state.current
        if guide and replay:
            raise ValueError("Guide cannot be replayed")
        step = Step.GUIDE if guide else Step.REPLAY if replay else Step.PLAY
        if playback_id is not None:
            op = self.state.operation
            if op and op.step == step and op.media_id == playback_id:
                return self.state
            if (
                (playback_id == self.state.guide_playback_id and self.state.current_round == 1)
                if guide
                else turn.delivered(step, playback_id)
            ):
                return self.state
            raise ValueError("Stale playback")
        self._require("guide" if guide else "replay" if replay else "play", self.state.attempt_id)
        return self._update(turn, step, uuid4())

    def delivered(self, token: Execution):
        """Consume only a verified complete receipt. Interruptions go through failed()."""
        if token.step == Step.GUIDE:
            if (
                token.attempt_id == self.state.attempt_id
                and token.turn_id == self.state.turns[0].turn_id
                and token.media_id == self.state.guide_playback_id
            ):
                return self.state
            self._pending(token, Step.GUIDE)
            return replace(self.state, guide_playback_id=token.media_id, operation=None)
        if token.step not in (Step.PLAY, Step.REPLAY):
            raise ValueError("Expected playback")
        turn = self.state.current
        receipt = token.media_id
        if (
            token.attempt_id == self.state.attempt_id
            and token.turn_id == turn.turn_id
            and turn.delivered(token.step, receipt)
        ):
            return self.state
        self._pending(token, token.step)
        if token.step == Step.REPLAY:
            return self._update(replace(turn, replays=(*turn.replays, receipt)))
        return self._update(replace(turn, initial=receipt))

    def record(self, turn_id: UUID):
        self._require("record", self.state.attempt_id)
        if turn_id != self.state.current.turn_id:
            raise ValueError("Invalid recording turn")
        return self._update(self.state.current, Step.RECORD, uuid4())

    def release_lost_recording(self, token: Execution):
        """Explicit loss declaration. Cancel this STARTED recording in the same transaction."""
        self._require("release_lost_recording", token.attempt_id)
        if token != self.state.operation:
            raise ValueError("Stale recording")
        return self._update(self.state.current)

    def stop(self, token: Execution):
        self._require("stop", token.attempt_id)
        self._pending(token, Step.RECORD)
        return self._update(self.state.current, Step.SAVE, token.media_id)

    def saved(self, token: Execution, recording_id: UUID, audio: AudioInfo):
        """AudioInfo comes from inspect_audio on the persisted recording."""
        if (
            token.step != Step.SAVE
            or token.attempt_id != self.state.attempt_id
            or recording_id != token.media_id
        ):
            raise ValueError("Wrong answer identity")
        for turn in self.state.turns:
            if turn.turn_id == token.turn_id and turn.answer:
                if (recording_id, audio) != (turn.answer.recording_id, turn.answer.audio):
                    raise ValueError("Conflicting saved answer")
                return self.state
        self._pending(token, Step.SAVE)
        return self._update(
            replace(self.state.current, answer=Answer(recording_id, audio)), Step.ASR
        )

    def recognized(self, token: Execution, recording_id: UUID, result: Recognition):
        self._pending(token, Step.ASR)
        turn = self.state.current
        if turn.answer.recording_id != recording_id or not isinstance(result, Recognition):
            raise ValueError("Invalid recognition for this answer")
        answer = replace(turn.answer, recognition=result)
        step = Step.ADVANCE if self.state.current_round < self.state.prompt.target_rounds else None
        return self._update(replace(turn, answer=answer), step)

    def followup_input(self, token: Execution, *, system_prompt: str):
        self._pending(token, Step.ADVANCE)
        history = []
        for turn in self.state.turns:
            asr = turn.answer.recognition
            history.append(
                {
                    "question": turn.question,
                    "asr_text": asr.transcript,
                    "no_recognized_speech": asr.semantic == "NO_RECOGNIZED_SPEECH",
                }
            )
        return {
            "system_prompt": system_prompt,
            "ai_followup_scope": self.state.prompt.ai_followup_scope,
            "history": history,
        }

    def generated(self, token: Execution, response: str):
        # The incoming edge on the next turn is also the previous turn's T fact.
        edge = Advancement(token.turn_id, token.generation)
        if (
            token.step == Step.ADVANCE
            and token.attempt_id == self.state.attempt_id
            and any(t.advance == edge for t in self.state.turns)
        ):
            return self.state
        self._pending(token, Step.ADVANCE)
        try:
            data = json.loads(response, parse_constant=_invalid_constant)
            question = data.get("next_question") if isinstance(data, dict) else None
            if not isinstance(question, str) or not question.strip() or "\x00" in question:
                raise ValueError("Missing or unusable question")
            question.encode("utf-8")
        except (ValueError, TypeError, RecursionError):
            return self.failed(token, "INVALID_QUESTION")
        return self._update(Turn(uuid4(), question, None, advance=edge), Step.TTS)

    def synthesized(self, token: Execution, audio_id: UUID):
        self._pending(token, Step.TTS)
        if not audio_id:
            raise ValueError("Missing question audio")
        return self._update(replace(self.state.current, audio_id=audio_id))

    def failed(self, token: Execution, code: str, *, retry_available: bool = True):
        self._pending(token, token.step)
        if not code.strip() or token.step == Step.RECORD:
            raise ValueError("Expected technical failure")
        if token.step == Step.REPLAY:
            return self._update(self.state.current)
        if token.retries_left and retry_available and code != UNKNOWN:
            return self._resume(token, token.retries_left - 1)
        return replace(self.state, operation=replace(token, error=code, retries_left=0))

    def retry(self, token: Execution, *, accept_unknown: bool = False):
        self._require("retry", token.attempt_id)
        if token != self.state.operation:
            raise ValueError("Stale retry")
        if token.error == UNKNOWN and not accept_unknown:
            raise ValueError("Unknown external outcome requires explicit acknowledgment")
        return self._resume(token, self.automatic_retries)

    def _resume(self, token: Execution, retries_left: int):
        # Each technical playback has its own Playback row. Upload keeps its Recording.
        resumed = replace(
            token,
            media_id=uuid4() if token.step in (Step.GUIDE, Step.PLAY) else token.media_id,
            generation=token.generation + 1,
            retries_left=retries_left,
            error=None,
        )
        return replace(self.state, operation=resumed)

    def request_finish(self, expected_attempt_id: UUID):
        """Ordered immutable manifest for the caller's explicit submission transaction."""
        self._require("finish", expected_attempt_id)
        return self.state

    def request_restart(self, expected_attempt_id: UUID):
        """Only qualify replacement. Session allocates the new Attempt and calls start."""
        self._require("restart", expected_attempt_id)
        return self.state.prompt
