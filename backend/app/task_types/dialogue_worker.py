"""Dialogue 作答过程的单步消费及离线试运行入口。"""

import argparse
import json
import logging
import os
from dataclasses import asdict, dataclass
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol
from uuid import UUID, uuid4

from sqlalchemy import create_engine, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.evaluation.worker import AdapterResult, KnownFailure
from app.media.audio_inspection import AudioError, AudioTools, inspect_audio
from app.media.fixed_audio import AudioData, AudioStore, Synthesizer, validate_config
from app.media.recording import Recording
from app.media.recording_store import RecordingStore
from app.sessions.assessment_session import AssessmentSession, Attempt, SessionTask
from app.sessions.submission import _locked
from app.task_types.dialogue import UNKNOWN, Execution, Recognition, Step
from app.task_types.dialogue_assessment import processing_retries
from app.task_types.dialogue_models import DialogueOperation
from app.task_types.dialogue_store import DialogueStore, Resource


class Recognizer(Protocol):
    def recognize(self, recording: dict) -> AdapterResult: ...


class Followup(Protocol):
    def generate(self, context: dict) -> str: ...


@dataclass(frozen=True)
class Claim:
    session_id: UUID
    task_id: UUID
    operation: Execution
    token: UUID


def _repo(db, session_id, task_id, attempt_id):
    return DialogueStore(
        db,
        session_id=session_id,
        session_task_id=task_id,
        attempt_id=attempt_id,
        automatic_retries=processing_retries(),
    )


def _release(row):
    row.claim_token = row.lease_until = row.dispatched_at = None


def claim(engine, attempt_id=None, *, lease=timedelta(minutes=5)):
    """一次仅占用一个当前操作。已发送的过期租约不再自动派发。"""
    if lease <= timedelta(0):
        raise ValueError("Invalid lease")
    op = DialogueOperation
    query = (
        select(AssessmentSession.session_id, SessionTask.session_task_id, Attempt.attempt_id)
        .select_from(AssessmentSession)
        .join(SessionTask, SessionTask.session_id == AssessmentSession.session_id)
        .join(Attempt, Attempt.attempt_id == SessionTask.current_attempt_id)
        .join(op, op.attempt_id == Attempt.attempt_id)
        .where(
            AssessmentSession.status == "IN_PROGRESS",
            Attempt.status == "OPEN",
            op.step.in_((Step.ASR, Step.ADVANCE, Step.TTS)),
            op.error.is_(None),
            (op.claim_token.is_(None)) | (op.lease_until <= func.clock_timestamp()),
        )
        .order_by(Attempt.attempt_id)
        .limit(1)
        .with_for_update(of=AssessmentSession, skip_locked=True)
    )
    if attempt_id is not None:
        query = query.where(Attempt.attempt_id == attempt_id)
    after = None
    while True:
        with Session(engine) as db, db.begin():
            # 本次扫描只向后推进，不写入故障历史，也不重复锁定同一候选。
            scan = query if after is None else query.where(Attempt.attempt_id > after)
            candidate = db.execute(scan).first()
            if not candidate:
                return None
            sid, tid, aid = candidate
            after = aid
            repo = _repo(db, sid, tid, aid)
            try:
                handler = repo.load()
            except ValueError:
                # 发现候选后可能已发生重做，只有仍有效的异常作答才报告。
                if (
                    db.get(SessionTask, tid).current_attempt_id == aid
                    and db.get(Attempt, aid).status == "OPEN"
                    and db.get(AssessmentSession, sid).status == "IN_PROGRESS"
                ):
                    logging.getLogger(__name__).warning("对话题事实无法恢复，跳过 Attempt %s", aid)
                continue
            row = db.get(op, aid, with_for_update=True)
            now = db.scalar(select(func.clock_timestamp()))
            token = handler.pending_result
            if (
                not token
                or token.step not in (Step.ASR, Step.ADVANCE, Step.TTS)
                or (row.lease_until and row.lease_until > now)
            ):
                continue
            if row.dispatched_at:
                _release(row)
                repo.failed(token, UNKNOWN)
                continue
            row.claim_token = uuid4()
            row.lease_until = now + lease
            return Claim(sid, tid, token, row.claim_token)


def _owned(db, work, *, sent):
    token = work.operation
    task, attempt = _locked(db, work.session_id, work.task_id, token.attempt_id, allow_closed=True)
    if (
        db.get(AssessmentSession, work.session_id).status != "IN_PROGRESS"
        or task.current_attempt_id != attempt.attempt_id
        or attempt.status != "OPEN"
    ):
        return None
    row = db.get(DialogueOperation, attempt.attempt_id, with_for_update=True)
    if not row or row.claim_token != work.token or (row.dispatched_at is not None) != sent:
        return None
    repo = _repo(db, work.session_id, work.task_id, attempt.attempt_id)
    if repo.operation() != token or row.lease_until <= db.scalar(select(func.clock_timestamp())):
        return None
    return repo, row


def _dispatch(engine, work):
    with Session(engine) as db, db.begin():
        owned = _owned(db, work, sent=False)
        if not owned:
            return False
        _, row = owned
        row.dispatched_at = db.scalar(select(func.clock_timestamp()))
        return True


def _finish(engine, work, *, sent, result=None, error=None):
    with Session(engine) as db, db.begin():
        owned = _owned(db, work, sent=sent)
        if not owned:
            return False
        repo, row = owned
        token = work.operation
        _release(row)
        if error:
            repo.failed(token, error)
        elif token.step == Step.ASR:
            recording_id, recognition, evidence = result
            repo.recognized(token, recording_id, recognition, evidence=evidence)
        elif token.step == Step.ADVANCE:
            repo.generated(token, result)
        else:
            resource, store = result
            repo.synthesized(token, resource, store)
        return True


def _recognition(result, recording_id, sha256):
    if not isinstance(result, AdapterResult) or not isinstance(result.payload, dict):
        raise TypeError("Invalid ASR response")
    payload = result.payload
    text = payload.get("text")
    if payload.get("status") == "TEXT":
        recognition = Recognition(uuid4(), "TRANSCRIBED", text)
    elif (
        payload.get("status") == "NO_TEXT"
        and "text" in payload
        and isinstance(payload.get("reason"), str)
        and payload.get("confirmed_no_speech") is True
    ):
        recognition = Recognition(uuid4(), "NO_RECOGNIZED_SPEECH", text, payload.get("reason"))
    else:
        raise ValueError("Unconfirmed ASR response")
    evidence = {"recording_id": str(recording_id), "sha256": sha256, "result": asdict(result)}
    encoded = json.dumps(evidence, allow_nan=False, ensure_ascii=False)
    encoded.encode("utf-8")
    if "\\u0000" in encoded:
        raise ValueError("Invalid evidence")
    return UUID(recording_id), recognition, evidence


def _audio(data, store):
    if (
        not isinstance(data, AudioData)
        or data.media_type != "audio/wav"
        or not isinstance(data.data, bytes)
    ):
        raise TypeError("Invalid TTS response")
    with TemporaryDirectory() as root:
        path = Path(root) / "question.wav"
        path.write_bytes(data.data)
        info = inspect_audio(path, AudioTools())
        if info.container != "wav" or not info.has_audio or info.duration_seconds <= 0:
            raise ValueError("Invalid question audio")
    return Resource(*store.put(data.data), data.media_type), store


@dataclass
class DialogueWorker:
    engine: object
    recordings: RecordingStore
    audio: AudioStore
    asr: Recognizer
    llm: Followup
    tts: Synthesizer
    prompt_file: Path
    tts_config: dict

    def _prepare(self, work):
        token = work.operation
        prompt = None
        if token.step == Step.ADVANCE:
            prompt = self.prompt_file.read_text(encoding="utf-8")
            if not prompt.strip():
                raise ValueError("Empty system prompt")
        with Session(self.engine) as db, db.begin():
            owned = _owned(db, work, sent=False)
            if not owned:
                return None
            repo, _ = owned
            handler = repo.load()
            turn = handler.state.current
            if token.step == Step.ADVANCE:
                return handler.followup_input(token, system_prompt=prompt)
            if token.step == Step.TTS:
                return turn.question, validate_config(self.tts_config)
            answer = turn.answer
            row = db.get(Recording, answer.recording_id)
            if (
                row.status != "SAVED"
                or row.attempt_id != token.attempt_id
                or row.dialogue_turn_id != token.turn_id
                or row.sha256 != answer.audio.sha256
            ):
                raise ValueError("Wrong recording")
            ref, media_type = row.storage_ref, row.media_type
        digest = answer.audio.sha256
        self.recordings.verify(ref, digest)
        if self.recordings.path(ref, digest).stat().st_size != answer.audio.byte_length:
            raise ValueError("Wrong audio length")
        return {
            "recording_id": str(answer.recording_id),
            "storage_ref": ref,
            "sha256": digest,
            "media_type": media_type,
        }

    def execute(self, work):
        try:
            inputs = self._prepare(work)
        except (OSError, ValueError):
            return _finish(self.engine, work, sent=False, error="INPUT_UNAVAILABLE")
        if inputs is None or not _dispatch(self.engine, work):
            return False
        step = work.operation.step
        try:
            if step == Step.ASR:
                output = self.asr.recognize(inputs)
            elif step == Step.ADVANCE:
                output = self.llm.generate(inputs)
            else:
                output = self.tts.synthesize(*inputs)
        except KnownFailure as exc:
            return _finish(self.engine, work, sent=True, error=exc.code)
        except Exception:  # noqa: BLE001 - an unclassified dispatch may have been charged
            # 发送标记已提交，未经分类的异常不能证明未计费。
            return _finish(self.engine, work, sent=True, error=UNKNOWN)
        try:
            if step == Step.ASR:
                output = _recognition(output, inputs["recording_id"], inputs["sha256"])
            elif step == Step.TTS:
                output = _audio(output, self.audio)
        except (AudioError, OSError, TypeError, ValueError, RecursionError):
            return _finish(
                self.engine,
                work,
                sent=True,
                error="INVALID_AUDIO" if step == Step.TTS else "INVALID_ASR",
            )
        return _finish(self.engine, work, sent=True, result=output)

    def run_once(self, attempt_id=None):
        work = claim(self.engine, attempt_id)
        if not work:
            return False
        return self.execute(work)


@dataclass(frozen=True)
class _Offline:
    """仅供显式离线消费，不在 HTTP 或生产配置中注册。"""

    directory: Path

    def recognize(self, recording):
        payload = json.loads((self.directory / "asr.json").read_text(encoding="utf-8"))
        return AdapterResult(payload, provider="offline", model="fixture")

    def generate(self, context):
        return (self.directory / "question.json").read_text(encoding="utf-8")

    def synthesize(self, source_text, config):
        return AudioData((self.directory / "question.wav").read_bytes(), "audio/wav")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("attempt_id", type=UUID)
    parser.add_argument(
        "--offline-dir",
        type=Path,
        required=True,
        help="显式离线模式。目录提供 asr.json、prompt.txt、question.json、question.wav。仅允许本机 TEST_DATABASE_URL。",
    )
    args = parser.parse_args()
    url = make_url(os.environ["TEST_DATABASE_URL"])
    if (
        url.drivername != "postgresql+psycopg"
        or url.host not in {"localhost", "127.0.0.1", "::1"}
        or not (url.database or "").startswith("test_")
        or url.query
        or any(os.environ.get(k) for k in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE", "PGOPTIONS"))
    ):
        parser.error("离线消费仅允许本机 test_ 前缀的独立测试库")
    engine = create_engine(url)
    try:
        adapter = _Offline(args.offline_dir)
        worker = DialogueWorker(
            engine,
            RecordingStore(),
            AudioStore(),
            adapter,
            adapter,
            adapter,
            args.offline_dir / "prompt.txt",
            {
                "provider": "offline",
                "model": "fixture",
                "voice": "fixture",
                "version": "1",
                "speed": 1,
            },
        )
        while worker.run_once(args.attempt_id):
            pass
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
