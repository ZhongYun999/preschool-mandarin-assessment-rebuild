"""Continuous, independent formal evaluation and settlement commands."""

import argparse
import logging
import os
import signal
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from pathlib import Path
from threading import Event

from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.database import create_database_engine
from app.evaluation import (
    asr_contract,
    dialogue_acoustic_contract,
    dialogue_text_contract,
    iflytek_ise,
    qa_acoustic_contract,
    qa_formal_text_contract,
    speaking_acoustic,
    speaking_qwen_contract,
    speaking_qwen_worker,
    speaking_text_execution_contract,
    worker,
)
from app.evaluation.dashscope_asr import DashScopeASR
from app.evaluation.dialogue_acoustic import DialogueAcoustic
from app.evaluation.dialogue_text_providers import DynamicDialogueText
from app.evaluation.models import EvaluationJob
from app.evaluation.qa_acoustic import QaAcoustic
from app.evaluation.qa_text_providers import DynamicQAText
from app.evaluation.speaking_asr_models import SpeakingFormalASROperation
from app.evaluation.speaking_qwen_adapter import SpeakingQwenASR
from app.evaluation.speaking_text_providers import DeepSeekSpeakingText, QwenSpeakingText
from app.media.audio_inspection import AudioTools
from app.media.recording_store import RecordingStore
from app.scoring.registry import PRODUCTION_REGISTRY, Registry
from app.scoring.worker import run_settlement_once
from app.sessions.assessment_session import TEACHER_MANAGEMENT_SCOPE, AssessmentSession

LOG = logging.getLogger(__name__)
ASR = (speaking_qwen_contract.SOURCE, speaking_qwen_contract.VERSION)
ACOUSTIC = speaking_acoustic.CONTRACTS[0]
SPECIALIZED = (ASR, ACOUSTIC, speaking_acoustic.CONTRACTS[1])
BATCH_SIZE = 8
LEASE = timedelta(minutes=5)
IDLE_SECONDS = 2
DATABASE_BACKOFF_SECONDS = 5


def _next_specialized_job(engine, contract):
    job = EvaluationJob
    query = (
        worker.in_session_scope(select(job), job.submission_id, TEACHER_MANAGEMENT_SCOPE)
        .where(
            job.status == "WAITING",
            AssessmentSession.status != "TERMINATED",
            worker.job_contract() == contract,
        )
        .order_by(job.last_checked_at, job.job_id)
        .limit(1)
        .with_for_update(of=(AssessmentSession, job), skip_locked=True)
    )
    if contract == ASR:
        operation = SpeakingFormalASROperation
        waiting_segment = (
            select(operation.operation_id)
            .where(operation.job_id == job.job_id, operation.status == "WAITING")
            .exists()
        )
        unfinished_segment = (
            select(operation.operation_id)
            .where(operation.job_id == job.job_id, operation.status != "READY")
            .exists()
        )
        query = query.where(job.input_refs.is_(None) | waiting_segment | ~unfinished_segment)
    with Session(engine) as db, db.begin():
        candidate = db.scalar(query)
        if candidate is None:
            return None
        # Rotate past blocked jobs even if preparation fails before a claim.
        candidate.last_checked_at = func.clock_timestamp()
        return candidate.job_id


@dataclass
class EvaluationWorker:
    engine: object
    adapters: dict[tuple[str, str], worker.Adapter]
    speaking_asr: SpeakingQwenASR
    recordings: RecordingStore
    derived: RecordingStore
    tools: AudioTools
    registry: Registry = PRODUCTION_REGISTRY

    def _specialized(self, contract, should_stop):
        job_id = _next_specialized_job(self.engine, contract)
        if job_id is None:
            return False
        options = {
            "original_store": self.recordings,
            "derived_store": self.derived,
            "tools": self.tools,
            "lease": LEASE,
            "scope": TEACHER_MANAGEMENT_SCOPE,
        }
        try:
            if contract == ASR:
                finished = speaking_qwen_worker.run_job(
                    self.engine,
                    job_id,
                    provider=self.speaking_asr,
                    should_stop=should_stop,
                    **options,
                )
            else:
                finished = speaking_acoustic.run_job(self.engine, job_id, **options)
        except OperationalError:
            raise
        except Exception as exc:  # noqa: BLE001 - isolate the job without logging private inputs
            LOG.error(
                "Specialized evaluation job=%s source=%s error=%s",
                job_id,
                contract[0],
                type(exc).__name__,
            )
            return False

        with Session(self.engine) as db:
            status, error = db.execute(
                select(EvaluationJob.status, EvaluationJob.error_code).where(
                    EvaluationJob.job_id == job_id
                )
            ).one()
        report = LOG.info if finished or status != "WAITING" else LOG.debug
        report(
            "Specialized evaluation job=%s source=%s status=%s error=%s",
            job_id,
            contract[0],
            status,
            error or "-",
        )
        return finished

    def run_once(self, *, should_stop=None) -> bool:
        """Run bounded generic work, then give each Speaking coordinator a turn."""
        result = worker.run_once(
            self.engine,
            registry=self.registry,
            adapters=self.adapters,
            lease=LEASE,
            batch_size=BATCH_SIZE,
            recording_store=self.recordings,
            derived_recording_store=self.derived,
            scope=TEACHER_MANAGEMENT_SCOPE,
            exclude_sources=SPECIALIZED,
            should_stop=should_stop,
        )
        progress = bool(result["scheduled"] or result["recovered"] or result["finished"])
        if should_stop is not None and should_stop():
            return progress
        with Session(self.engine) as db, db.begin():
            recovered = speaking_qwen_worker.recover_expired(
                db, scope=TEACHER_MANAGEMENT_SCOPE, limit=BATCH_SIZE
            )
        progress |= bool(recovered)
        for contract in SPECIALIZED:
            if should_stop is not None and should_stop():
                break
            progress |= self._specialized(contract, should_stop)
        return progress


def build_evaluation_worker(engine) -> EvaluationWorker:
    recordings = RecordingStore()
    root = os.environ.get("EVALUATION_DERIVED_AUDIO_ROOT")
    derived = RecordingStore(Path(root) if root else recordings.root / "evaluation-derived")
    tools = AudioTools()
    text_contract = speaking_text_execution_contract
    return EvaluationWorker(
        engine,
        {
            (asr_contract.SOURCE, asr_contract.VERSION): DashScopeASR(recordings, derived, tools),
            (qa_formal_text_contract.SOURCE, qa_formal_text_contract.VERSION): DynamicQAText(),
            (dialogue_text_contract.SOURCE, dialogue_text_contract.VERSION): DynamicDialogueText(),
            (
                dialogue_acoustic_contract.SOURCE,
                dialogue_acoustic_contract.VERSION,
            ): DialogueAcoustic(recordings, derived, tools),
            (qa_acoustic_contract.SOURCE, qa_acoustic_contract.VERSION): QaAcoustic(
                recordings, derived, tools
            ),
            (iflytek_ise.SOURCE, iflytek_ise.VERSION): iflytek_ise.IseRepetition(
                recordings, derived, tools
            ),
            (text_contract.QWEN_SOURCE, text_contract.VERSION): QwenSpeakingText(),
            (text_contract.DEEPSEEK_SOURCE, text_contract.VERSION): DeepSeekSpeakingText(),
        },
        SpeakingQwenASR(),
        recordings,
        derived,
        tools,
    )


def settlement_once(engine, *, registry=PRODUCTION_REGISTRY, should_stop=None) -> bool:
    result = run_settlement_once(
        engine, registry=registry, scope=TEACHER_MANAGEMENT_SCOPE, should_stop=should_stop
    )
    for item in result["completed"]:
        LOG.info(
            "Settlement session=%s result=%s status=COMPLETED",
            item["session_id"],
            item["result_id"],
        )
    for item in result["failures"]:
        LOG.error(
            "Settlement session=%s error=%s at %s:%s",
            item["session_id"],
            item["error_type"],
            item["location"]["function"],
            item["location"]["line"],
        )
    LOG.debug(
        "Settlement pending=%d skipped_locked=%d",
        len(result["pending"]),
        len(result["skipped_locked"]),
    )
    return bool(result["completed"])


def run(poll, stop: Event) -> None:
    while not stop.is_set():
        try:
            if not poll():
                stop.wait(IDLE_SECONDS)
        except OperationalError as exc:
            LOG.warning("Background database unavailable error=%s", type(exc.orig).__name__)
            stop.wait(DATABASE_BACKOFF_SECONDS)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("evaluation", "settlement"))
    mode = parser.parse_args().mode
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    for logger in (LOG, worker.LOG, speaking_qwen_worker.LOG):
        logger.setLevel(logging.INFO)
    stop = Event()

    def stop_worker(_signum, _frame):
        stop.set()

    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, stop_worker)

    engine = None
    try:
        engine = create_database_engine()
        if mode == "evaluation":
            poll = partial(build_evaluation_worker(engine).run_once, should_stop=stop.is_set)
        else:
            poll = partial(settlement_once, engine, should_stop=stop.is_set)

        LOG.info("Background worker started mode=%s scope=%s", mode, TEACHER_MANAGEMENT_SCOPE)
        run(poll, stop)
        return 0
    except Exception as exc:  # noqa: BLE001 - exit visibly without exposing settings or SQL values
        LOG.error("Background worker exited mode=%s error=%s", mode, type(exc).__name__)
        return 1
    finally:
        if engine is not None:
            engine.dispose()
        LOG.info("Background worker stopped mode=%s", mode)


if __name__ == "__main__":
    raise SystemExit(main())
