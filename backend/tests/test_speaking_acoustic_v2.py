import math
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import timedelta

import httpx
import pytest
from audio_helpers import wav_spec
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from test_qa_acoustic import pcm
from test_speaking_evaluation_input import make_case
from test_speaking_qwen_worker import Provider
from test_speaking_text_providers import adapter, response
from test_speaking_text_providers import requirement as text_requirement
from test_trial_2026_speaking_scoring import acoustic_requirement, evidence

from app.evaluation import speaking_acoustic_contract as contract
from app.evaluation.models import EvaluationJob, RawEvaluation
from app.evaluation.speaking_acoustic import prepare_adapter, run_job
from app.evaluation.worker import claim_job, recover_expired
from app.media.audio_inspection import AudioError, AudioTools
from app.media.pcm_energy import measure_internal_energy
from app.media.recording_store import RecordingStore
from app.scoring.plugins.trial_2026.task_scores import score_speaking
from app.scoring.registry import (
    PRODUCTION_REGISTRY,
    SPEAKING_ACOUSTIC_V2_CONTRACT,
    SPEAKING_QWEN_ASR_CONTRACT,
    SPEAKING_TEXT_CONTRACTS,
    EvaluationContract,
)
from app.sessions.submission import Submission
from app.workers import background

pytest_plugins = ("test_speaking_process_asr",)


def measure(*chunks):
    return measure_internal_energy(pcm(*chunks), acoustic_requirement()["parameters"])


def test_aggregate_uses_all_samples_and_active_frames_with_partial_tail():
    first = measure((0, 320), (1024, 320), (8192, 100))
    second = measure((4096, 640), (0, 32000))
    aggregate = contract.aggregate_v2([first, second])
    assert aggregate["total_samples"] == 33380
    assert aggregate["active_samples"] == 1060
    assert aggregate["active_frames"] == 4
    assert aggregate["total_audio_duration_seconds"] == 33380 / 16000
    assert aggregate["total_energy_active_duration_seconds"] == 1060 / 16000
    assert aggregate["overall_energy_active_ratio"] == 1060 / 33380
    assert aggregate["mean_active_frame_rms_dbfs"] == pytest.approx(
        20 * math.log10((1024 + 8192 + 4096 * 2) / 4 / 32768)
    )
    assert aggregate["internal_long_low_energy_gap_count"] == 0


def test_only_internal_gaps_at_least_one_and_a_half_seconds_count():
    first = measure((0, 32000), (4096, 320), (0, 22400), (4096, 320), (0, 32000))
    second = measure((0, 32000), (4096, 320), (0, 24000), (4096, 320), (0, 32000))
    assert first["internal_long_low_energy_gap_count"] == 0
    assert second["internal_long_low_energy_gap_count"] == 1
    aggregate = contract.aggregate_v2([first, second])
    assert aggregate["internal_long_low_energy_gap_count"] == 1
    assert aggregate["internal_long_low_energy_gap_density"] == pytest.approx(
        1 / aggregate["total_audio_duration_seconds"]
    )


def test_silence_has_no_active_rms_or_internal_gap():
    aggregate = contract.aggregate_v2([measure((0, 40000)), measure((0, 123))])
    assert aggregate["active_samples"] == aggregate["internal_long_low_energy_gap_count"] == 0
    assert aggregate["mean_active_frame_rms_dbfs"] is None
    assert contract.review_recommendation({"aggregate": aggregate}) is True


@pytest.mark.parametrize("stream", [pcm(rate=8000), pcm(), pcm((800, 330), rate=8000)])
def test_invalid_pcm_is_rejected(stream):
    with pytest.raises(AudioError, match="ACOUSTIC_AUDIO_INVALID"):
        measure_internal_energy(stream, acoustic_requirement()["parameters"])


@pytest.mark.parametrize(
    ("total", "active", "rms", "gaps", "short", "count", "review"),
    [
        (16000, 5599, -20, 0, True, 0, True),
        (16000, 5600, -20, 0, False, 0, False),
        (32000, 8000, -20, 0, False, 0, False),
        (32000, 7999, -20, 0, False, 1, False),
        (32000, 8000, -42, 0, False, 0, False),
        (32000, 8000, -42.01, 0, False, 1, False),
        (32000, 8000, -6, 0, False, 0, False),
        (32000, 8000, -5.99, 0, False, 1, False),
        (320000, 160000, -20, 3, False, 1, False),
        (320001, 160000, -20, 3, False, 0, False),
        (320000, 16000, -5.99, 3, False, 3, True),
    ],
)
def test_diagnostic_thresholds_and_density_exact_boundary(
    total, active, rms, gaps, short, count, review
):
    aggregate = {
        "total_samples": total,
        "active_samples": active,
        "mean_active_frame_rms_dbfs": rms,
        "internal_long_low_energy_gap_count": gaps,
    }
    assert contract.diagnostic_conditions(aggregate) == (short, count)
    assert contract.review_recommendation({"aggregate": aggregate}) is review


@pytest.mark.parametrize(
    ("total", "active", "amplitude", "gaps", "score", "review"),
    [
        (32000, 32000, 4096, 0, 1, False),
        (32000, 6400, 4096, 0, 0.75, False),
        (32000, 6400, 20000, 0, 0.5, True),
        (96000, 6400, 20000, 1, 0.25, True),
        (6400, 320, 4096, 0, 0.25, True),
    ],
)
def test_scoring_and_review_use_same_diagnostics(total, active, amplitude, gaps, score, review):
    raw, facts = evidence()
    segments = raw[2]["payload"]["segments"]
    segments[0].update(
        total_samples=total,
        active_samples=active,
        active_frames=active // 320,
        active_frame_rms_sum=amplitude * (active // 320),
        internal_long_low_energy_gap_count=gaps,
    )
    segments[1].update(active_samples=0, active_frames=0, active_frame_rms_sum=0)
    raw[2]["payload"]["aggregate"] = contract.aggregate_v2(segments)
    assert (
        score_speaking({"task_type": "speaking"}, raw, facts)["dimensions"][
            "speech_clarity_fluency_score"
        ]
        == score
    )
    assert (
        PRODUCTION_REGISTRY.review_recommendation(raw[2]["requirement"], raw[2]["payload"])
        is review
    )


@pytest.mark.parametrize(
    "damage", ["source_sha", "original_sha", "input_sha", "rms_sum", "gap", "aggregate"]
)
def test_rejects_inconsistent_frozen_measurements(damage):
    raw, _ = evidence()
    envelope = raw[2]
    payload = deepcopy(envelope["payload"])
    if damage == "source_sha":
        payload["speaking_source_sha256"] = "other"
    elif damage == "original_sha":
        payload["segments"][0]["original_sha256"] = "other"
    elif damage == "input_sha":
        payload["segments"][0]["input_sha256"] = "other"
    elif damage == "rms_sum":
        payload["segments"][0]["active_frame_rms_sum"] = float("inf")
    elif damage == "gap":
        payload["segments"][0]["internal_long_low_energy_gap_count"] = 1
    else:
        payload["aggregate"]["total_samples"] += 1
    refs = envelope["input_refs"]
    assert not contract.valid_v2_payload(
        payload,
        envelope["requirement"],
        refs["speaking_source"],
        refs["dependencies"]["speaking_consumption"],
    )


@pytest.mark.parametrize("version", [contract.VERSION, contract.VERSION_V2])
def test_production_worker_preserves_v1_and_runs_v2_with_formal_evidence(
    db, client, flow, monkeypatch, tmp_path, version
):
    tools = AudioTools()
    spec = wav_spec(tools, "1", 16000)
    asr = {
        "source": background.ASR[0],
        "version": background.ASR[1],
        "parameters": {
            "provider": "dashscope",
            "model": "qwen3-asr-flash",
            "region": "cn-beijing",
            "workspace": "test-workspace",
            "enable_itn": False,
            "language": "zh",
            "audio_spec": asdict(spec),
            "processing_version": "1",
            "confirmed_no_text": False,
        },
    }
    text = text_requirement("deepseek")
    text["depends_on"]["source"] = asr["source"]
    req = acoustic_requirement(version)
    acoustic_contract = (
        SPEAKING_ACOUSTIC_V2_CONTRACT
        if version == contract.VERSION_V2
        else EvaluationContract(
            contract.SOURCE,
            version,
            frozenset({"speaking"}),
            contract.valid_parameters,
            speaking_consumption_validator=contract.valid_consumption,
        )
    )
    text_contract = next(c for c in SPEAKING_TEXT_CONTRACTS if c.source == text["source"])
    _, _, _, _, sid, _, store, ids = make_case(
        db,
        client,
        flow,
        monkeypatch,
        2,
        [asr, text, req],
        [SPEAKING_QWEN_ASR_CONTRACT, text_contract, acoustic_contract],
    )
    worker = background.build_evaluation_worker(db)
    calls = []

    def offline_reply(request):
        calls.append(request)
        return httpx.Response(200, json=response("deepseek"))

    worker.adapters[(text["source"], text["version"])] = adapter("deepseek", offline_reply)
    provider = Provider()
    runtime = replace(
        worker,
        speaking_asr=provider,
        recordings=store,
        derived=RecordingStore(tmp_path / "derived"),
    )

    assert runtime.run_once()
    with Session(db) as session:
        assert session.get(EvaluationJob, ids[2]).status == "READY"
        assert session.get(EvaluationJob, ids[1]).status == "WAITING"
    assert runtime.run_once()
    assert not runtime.run_once()
    assert provider.calls == 2 and len(calls) == 1

    with Session(db) as session:
        envelopes = []
        for job_id in ids:
            job = session.get(EvaluationJob, job_id)
            row = session.scalars(select(RawEvaluation).where(RawEvaluation.job_id == job_id)).one()
            assert row.status == job.status == "READY"
            assert (
                row.input_refs == job.input_refs and row.input_fingerprint == job.input_fingerprint
            )
            envelopes.append(
                {
                    "requirement": job.requirement,
                    "payload": row.payload,
                    "input_refs": row.input_refs,
                    "provider": row.provider,
                    "model": row.model,
                }
            )
        payload = envelopes[2]["payload"]
        assert payload["contract"] == {"source": contract.SOURCE, "version": version}
        facts = session.get(Submission, sid).inputs
        assert [s["segment_id"] for s in payload["segments"]] == [
            s["segment_id"] for s in facts["segments"]
        ]
        if version == contract.VERSION_V2:
            assert payload["schema"] == contract.SCHEMA_V2
            assert payload["aggregate"]["active_samples"] == 0
            assert score_speaking({"task_type": "speaking"}, envelopes, facts)["score"] == 3.25
        else:
            assert payload["schema"] == contract.SCHEMA
            assert "total_long_low_energy_gap_count" in payload["aggregate"]


def test_v2_local_expiry_and_frozen_sha_failure(db, client, flow, monkeypatch, tmp_path):
    req = acoustic_requirement()
    _, _, _, _, _, _, store, ids = make_case(
        db, client, flow, monkeypatch, 1, [req], [SPEAKING_ACOUSTIC_V2_CONTRACT]
    )
    tools = AudioTools()
    derived = RecordingStore(tmp_path / "derived")
    job_id = ids[0]
    local = prepare_adapter(db, job_id, store, derived, tools)
    assert claim_job(
        db,
        job_id,
        registry=PRODUCTION_REGISTRY,
        adapters={(contract.SOURCE, contract.VERSION_V2): local},
        lease=timedelta(minutes=1),
        recording_store=store,
        derived_recording_store=derived,
    )
    with Session(db) as session, session.begin():
        job = session.get(EvaluationJob, job_id)
        now = session.scalar(select(func.clock_timestamp()))
        job.dispatch_started_at = now - timedelta(seconds=2)
        job.lease_until = now - timedelta(seconds=1)
        session.flush()
        assert recover_expired(session) == 1
        assert job.status == "WAITING"
    segment = local.source["segments"][0]
    store.path(segment["storage_ref"], segment["sha256"]).write_bytes(b"corrupted")
    assert not run_job(db, job_id, original_store=store, derived_store=derived, tools=tools)
    with Session(db) as session:
        job = session.get(EvaluationJob, job_id)
        assert job.status == "WAITING" and job.error_code == "AUDIO_DIGEST_MISMATCH"
        assert session.scalar(select(RawEvaluation).where(RawEvaluation.job_id == job_id)) is None
