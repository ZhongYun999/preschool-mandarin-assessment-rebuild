import hashlib
import io
import math
import struct
import wave
from dataclasses import asdict
from uuid import UUID

import pytest
import test_asr_dependency as qa_flow_helpers
from audio_helpers import wav_spec
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_trial_2026_paper_scoring import make_paper
from test_trial_2026_qa_scoring import inputs as scoring_inputs

from app.evaluation import qa_acoustic_contract as contract
from app.evaluation.models import EvaluationJob, RawEvaluation
from app.evaluation.qa_acoustic import QaAcoustic, measure
from app.evaluation.worker import InputSnapshot, KnownFailure
from app.media.audio_inspection import AudioError, AudioTools
from app.media.recording import Recording
from app.media.recording_store import RecordingStore
from app.scoring.plugins.trial_2026.paper_scores import calculate_paper_score
from app.scoring.plugins.trial_2026.task_scores import score_qa
from app.scoring.registry import PRODUCTION_REGISTRY, QA_ACOUSTIC_CONTRACT, Registry
from app.workers.background import build_evaluation_worker

pytest_plugins = ("test_asr_dependency",)


def pcm(*segments, rate=16000):
    stream = io.BytesIO()
    with wave.open(stream, "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        for sample, length in segments:
            wav.writeframesraw(struct.pack("<h", sample) * length)
    stream.seek(0)
    return stream


@pytest.fixture
def requirement():
    return {
        **contract.CONTRACT,
        "parameters": {
            **contract.PARAMETERS,
            "audio_spec": asdict(wav_spec(AudioTools(), contract.ALGORITHM, 16000)),
        },
    }


def test_activity_full_duration_and_arithmetic_mean_with_partial_frame():
    metrics = measure(pcm((0, 320), (1024, 320), (8192, 100)), contract.PARAMETERS)
    assert metrics == {
        "audio_duration_seconds": 740 / 16000,
        "energy_active_duration_seconds": 420 / 16000,
        "energy_active_ratio": 420 / 740,
        "mean_active_frame_rms_dbfs": pytest.approx(20 * math.log10((1024 + 8192) / 2 / 32768)),
        "internal_long_low_energy_gap_count": 0,
    }
    assert contract.valid_metrics(metrics)


def test_silence_is_valid_measurement_and_recommends_review():
    metrics = measure(pcm((0, 32100)), contract.PARAMETERS)
    assert metrics == {
        "audio_duration_seconds": 32100 / 16000,
        "energy_active_duration_seconds": 0,
        "energy_active_ratio": 0,
        "mean_active_frame_rms_dbfs": None,
        "internal_long_low_energy_gap_count": 0,
    }
    assert contract.valid_metrics(metrics)
    assert contract.review_recommendation({"metrics": metrics}) is True


def test_energy_threshold_and_only_enclosed_gaps():
    metrics = measure(
        pcm(
            (0, 32000),
            (328, 320),
            (327, 22400),
            (328, 320),
            (0, 24000),
            (328, 320),
            (0, 24320),
            (328, 320),
            (0, 32000),
        ),
        contract.PARAMETERS,
    )
    assert metrics["internal_long_low_energy_gap_count"] == 2
    assert metrics["energy_active_duration_seconds"] == 0.08
    assert metrics["energy_active_ratio"] == (1280 / (32000 + 1280 + 22400 + 24000 + 24320 + 32000))
    assert contract.valid_metrics(metrics)


@pytest.mark.parametrize("stream", [pcm((1000, 100), rate=8000), pcm()])
def test_pcm_format_and_empty_audio_are_rejected(stream):
    with pytest.raises(AudioError, match="ACOUSTIC_AUDIO_INVALID"):
        measure(stream, contract.PARAMETERS)


@pytest.mark.parametrize(
    "update",
    [
        {"energy_active_duration_seconds": 2},
        {"energy_active_ratio": 0.9},
        {"audio_duration_seconds": float("inf")},
        {"mean_active_frame_rms_dbfs": None},
        {"mean_active_frame_rms_dbfs": 1},
        {"internal_long_low_energy_gap_count": True},
        {"internal_long_low_energy_gap_count": 1},
    ],
)
def test_rejects_invalid_or_inconsistent_metrics(update):
    metrics = measure(pcm((1600, 16000)), contract.PARAMETERS)
    assert not contract.valid_metrics({**metrics, **update})


def recording_snapshot(store, tmp_path, data):
    digest = hashlib.sha256(data).hexdigest()
    upload = tmp_path / "sample.wav"
    upload.write_bytes(data)
    ref = store.commit(upload, digest)
    return InputSnapshot(
        {},
        {
            "recording": {
                "recording_id": str(UUID(int=1)),
                "media_type": "audio/wav",
                "sha256": digest,
                "storage_ref": ref,
            }
        },
    )


@pytest.mark.parametrize("rate", [8000, 16000])
def test_consumer_verifies_and_normalizes_audio(tmp_path, requirement, rate):
    store = RecordingStore(tmp_path / "recordings")
    adapter = QaAcoustic(store, RecordingStore(tmp_path / "derived"), AudioTools())
    inputs = recording_snapshot(store, tmp_path, pcm((2048, rate), rate=rate).getvalue())
    result = adapter.evaluate(inputs, requirement)
    assert adapter.validate_result(result, requirement)
    assert result.payload["metrics"]["audio_duration_seconds"] == 1
    assert result.payload["metrics"]["energy_active_ratio"] == 1
    evidence = result.payload["audio_evidence"]
    assert evidence["recording_id"] == inputs.payload["recording"]["recording_id"]
    assert evidence["original_sha256"] == inputs.payload["recording"]["sha256"]
    assert evidence["audio_spec"] == requirement["parameters"]["audio_spec"]
    assert evidence["reused_original"] is (rate == 16000)


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        ("missing", "AUDIO_MISSING"),
        ("digest", "AUDIO_DIGEST_MISMATCH"),
        ("format", "AUDIO_UNRECOGNIZED|AUDIO_TOOL_FAILED"),
    ],
)
def test_adapter_audio_failures_are_known(tmp_path, requirement, failure, code):
    store = RecordingStore(tmp_path / "original")
    adapter = QaAcoustic(store, RecordingStore(tmp_path / "derived"), AudioTools())
    data = b"not a wav" if failure == "format" else pcm((2048, 16000)).getvalue()
    snapshot = recording_snapshot(store, tmp_path, data)
    recording = snapshot.payload["recording"]
    path = store.path(recording["storage_ref"], recording["sha256"])
    if failure == "missing":
        path.unlink()
    elif failure == "digest":
        path.write_bytes(b"wrong bytes")
    with pytest.raises(KnownFailure, match=code):
        adapter.evaluate(snapshot, requirement)


@pytest.mark.parametrize("damaged", [False, True])
def test_background_worker_schedules_and_persists_local_qa_only(
    db, dependency_flow, requirement, monkeypatch, tmp_path, damaged
):
    def make_registry(requirements, _allow_no_text, _version2):
        plugin = qa_flow_helpers.Plugin(requirements)
        return plugin, Registry([plugin], [QA_ACOUSTIC_CONTRACT])

    monkeypatch.setattr(qa_flow_helpers, "make_registry", make_registry)
    flow = dependency_flow(requirements=[requirement], schedule_jobs=False)
    if damaged:
        with Session(db) as session:
            recording = session.get(Recording, UUID(flow["recording_id"]))
            flow["store"].path(recording.storage_ref, recording.sha256).write_bytes(b"wrong bytes")
    monkeypatch.setenv("RECORDING_ROOT", str(flow["store"].root))
    monkeypatch.setenv("EVALUATION_DERIVED_AUDIO_ROOT", str(tmp_path / "evaluation-derived"))

    assert PRODUCTION_REGISTRY.supports("qa", requirement)
    assert not PRODUCTION_REGISTRY.supports("speaking", requirement)
    runtime = build_evaluation_worker(db)
    local = (contract.SOURCE, contract.VERSION)
    assert isinstance(runtime.adapters[local], QaAcoustic)

    def forbidden(*_args, **_kwargs):
        pytest.fail("QA 本地声学任务不能调用供应商适配器")

    for identity, adapter in runtime.adapters.items():
        if identity != local:
            monkeypatch.setattr(adapter, "resolve_inputs", forbidden)
    assert runtime.run_once()
    assert not runtime.run_once()

    with Session(db) as session:
        job = session.scalars(select(EvaluationJob)).one()
        raw = session.scalars(select(RawEvaluation)).one()
        recording = session.get(Recording, UUID(flow["recording_id"]))
        assert job.requirement == requirement
        assert raw.job_id == job.job_id
        assert raw.input_refs == job.input_refs
        assert raw.input_refs["dependencies"]["recording_id"] == flow["recording_id"]
        if damaged:
            assert job.status == raw.status == "FAILED"
            assert job.error_code == raw.error_code == "AUDIO_DIGEST_MISMATCH"
            assert raw.payload is None
            return
        assert job.status == raw.status == "READY"
        assert raw.payload["audio_evidence"]["original_sha256"] == recording.sha256
        assert raw.payload["contract"] == contract.CONTRACT
        assert contract.valid_payload(raw.payload)
        assert set(raw.payload) == {"contract", "metrics", "audio_evidence"}
        assert raw.payload["metrics"]["energy_active_ratio"] == 0
        assert runtime.registry.review_recommendation(requirement, raw.payload) is True

        evaluations = scoring_inputs()
        evaluations[2] = {"requirement": job.requirement, "payload": raw.payload}
        score = score_qa({"task_type": "qa"}, evaluations, {})
        assert score["score"] == 4.25
        paper = make_paper()
        paper[6]["score"] = score
        assert calculate_paper_score(paper)["total_score"] == 4.85
