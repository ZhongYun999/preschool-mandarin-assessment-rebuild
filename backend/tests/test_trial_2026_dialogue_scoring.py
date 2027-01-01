"""Dialogue grading and offline evaluation through the real background worker."""

import json
from copy import deepcopy
from dataclasses import asdict
from uuid import UUID

import pytest
from audio_helpers import wav_spec
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_dialogue_http import GUIDE, Api
from test_dialogue_providers import configure, runtime
from test_dialogue_store import Flow
from test_dialogue_submission import finish
from test_dialogue_text_evaluation import REQUIREMENT as TEXT
from test_dialogue_text_evaluation import RESULT, _provider_response
from test_dialogue_worker import drain
from test_publication import TestPlugin
from test_qa_acoustic import pcm
from test_trial_2026_paper_scoring import make_paper

from app.api.assessment_repetition import get_recording_store
from app.api.teacher_api import get_audio_store
from app.evaluation import dialogue_acoustic_contract as acoustic
from app.evaluation.models import EvaluationJob, RawEvaluation
from app.main import app
from app.media.audio_inspection import AudioTools
from app.media.audio_normalization import processing_identity
from app.media.pcm_energy import energy_metrics, measure_internal_energy
from app.scoring.plugins.trial_2026.paper_scores import calculate_paper_score
from app.scoring.plugins.trial_2026.task_scores import apply_dialogue_override, score_dialogue
from app.scoring.registry import (
    DIALOGUE_ACOUSTIC_CONTRACT,
    DIALOGUE_TEXT_CONTRACT,
    PRODUCTION_REGISTRY,
    Registry,
)
from app.sessions.assessment_session import TEACHER_MANAGEMENT_SCOPE
from app.sessions.submission import Submission
from app.workers.background import build_evaluation_worker

pytest_plugins = ("test_dialogue_providers",)
CONTEXT = {
    "task_type": "dialogue",
    "target_rounds": 3,
    "paper_entry_id": "entry",
    "task_revision_id": "revision",
}
MAX_BANDS = {**RESULT, "vocabulary_grammar_score": 1, "relevance_pragmatics_score": 1.5}
SPEC = {
    "container": "wav",
    "codec": "pcm_s16le",
    "sample_rate": 16000,
    "channels": 1,
    "processing_version": "fixture",
    "ffmpeg_version": "fixture",
    "ffprobe_version": "fixture",
}


def acoustic_requirement(spec):
    return {**acoustic.CONTRACT, "parameters": {**acoustic.PARAMETERS, "audio_spec": spec}}


def evidence(replays, chunks=None, bands=None):
    req = acoustic_requirement(SPEC)
    target = len(replays)
    context = {**CONTEXT, "target_rounds": target}
    facts = {
        "schema": "dialogue-input-v1",
        "target_rounds": target,
        "paper_entry_id": "entry",
        "task_revision_id": "revision",
        "guide_playback_id": "guide",
        "replay_count": sum(replays),
        "turns": [],
    }
    refs = {
        "paper_entry_id": "entry",
        "task_revision_id": "revision",
        "submission_id": "submission",
    }
    identities = []
    turns = []
    for index, count in enumerate(replays, 1):
        samples = chunks[index - 1] if chunks else [(4096, 6400)]
        stats = measure_internal_energy(pcm(*samples), req["parameters"])
        identity = {
            "position": index,
            "turn_id": f"turn-{index}",
            "recording_id": f"recording-{index}",
            "sha256": "a" * 64,
            "media_type": "audio/wav",
        }
        evidence_id = f"asr-{index}"
        identities.append(
            {**identity, "asr_evidence_id": evidence_id, "asr_evidence_sha256": "b" * 64}
        )
        facts["turns"].append(
            {
                **identity,
                "asr": {
                    "evidence_id": evidence_id,
                    "semantic": "TRANSCRIBED",
                    "transcript": "合成转写",
                },
                "replay_count": count,
                "replay_playback_ids": [f"replay-{index}-{i}" for i in range(count)],
                "initial_playback_id": f"initial-{index}",
            }
        )
        turns.append(
            {
                "position": index,
                "turn_id": identity["turn_id"],
                "stats": stats,
                "metrics": energy_metrics(stats),
                "audio_evidence": {
                    "recording_id": identity["recording_id"],
                    "original_sha256": identity["sha256"],
                    "normalized_sha256": identity["sha256"],
                    "audio_spec": SPEC,
                    "reused_original": True,
                    "processing_id": processing_identity(identity["sha256"], SPEC),
                },
            }
        )
    refs["dependencies"] = {"turns": identities, "attempt_id": "attempt"}
    text = {
        "requirement": TEXT,
        "input_refs": refs,
        "payload": {
            "evaluation": bands if bands is not None else MAX_BANDS,
            "contract": {"source": TEXT["source"], "version": TEXT["version"]},
            **TEXT["parameters"],
        },
    }
    local = {
        "requirement": req,
        "input_refs": deepcopy(refs),
        "payload": {"contract": acoustic.CONTRACT, "turns": turns},
    }
    return context, deepcopy([text, local]), facts


@pytest.mark.parametrize(
    ("counts", "total"),
    [
        ([1, 1, 1], 5),
        ([2, 0, 1], 4.5),
        ([3, 2, 1], 3.5),
        ([0], 5),
        ([0, 0, 0, 0], 5),
    ],
)
def test_replay_allowance_applies_separately_per_turn(counts, total):
    context, evaluations, facts = evidence(counts)
    result = score_dialogue(context, evaluations[::-1], facts)
    assert result["base_score"] == 5
    assert result["score"] == total
    assert result["replay_deduction"]["total_excess_replay_count"] == sum(
        max(0, n - 1) for n in counts
    )
    assert result["replay_deduction"]["applied_deduction"] == 5 - total
    assert [row["replay_count"] for row in result["replay_deduction"]["turns"]] == counts


def test_weight_floor_ties_and_partial_sample_precision():
    # Silent round weighs 4000 samples, loud round scores 0.75.
    for active, expected in [(11999, 0.5), (12000, 0.75), (12001, 0.75)]:
        args = evidence([0, 0], [[(0, 20000)], [(20000, active)]])
        result = score_dialogue(*args)
        assert result["dimensions"]["speech_clarity_fluency_score"] == expected


def test_acoustic_turn_gaps_edges_ratios_and_review_are_independent():
    _, evaluations, _ = evidence(
        [0, 0],
        [
            [(0, 24000), (4096, 6400), (0, 22400), (4096, 320), (0, 24000)],
            [(0, 24000), (4096, 6400), (0, 24000), (4096, 320), (0, 24001)],
        ],
    )
    payload = evaluations[1]["payload"]
    first, second = [turn["metrics"] for turn in payload["turns"]]
    assert first["internal_long_low_energy_gap_count"] == 0
    assert second["internal_long_low_energy_gap_count"] == 1
    assert first["energy_active_ratio"] == 6720 / 77120
    assert second["energy_active_ratio"] == 6720 / 78721
    assert acoustic.review_recommendation(payload) is False
    _, evaluations, _ = evidence([0, 0], [[(4096, 6400)], [(0, 6400)]])
    assert acoustic.review_recommendation(evaluations[1]["payload"]) is True


@pytest.mark.parametrize(
    ("key", "value", "deduction"),
    [
        ("energy_active_duration_seconds", 0.34999, True),
        ("energy_active_duration_seconds", 0.35, False),
        ("energy_active_ratio", 0.24999, True),
        ("energy_active_ratio", 0.25, False),
        ("mean_active_frame_rms_dbfs", -42.01, True),
        ("mean_active_frame_rms_dbfs", -42, False),
        ("mean_active_frame_rms_dbfs", -6, False),
        ("mean_active_frame_rms_dbfs", -5.99, True),
        ("internal_long_low_energy_gap_count", 3, False),
        ("internal_long_low_energy_gap_count", 4, True),
    ],
)
def test_diagnostics_use_the_qa_boundaries(key, value, deduction):
    metrics = {
        "energy_active_duration_seconds": 1,
        "energy_active_ratio": 1,
        "mean_active_frame_rms_dbfs": -20,
        "internal_long_low_energy_gap_count": 0,
    }
    metrics[key] = value
    # Add a separate abnormality to exercise per-turn review except for the short flag.
    if key != "energy_active_duration_seconds":
        metrics[
            "internal_long_low_energy_gap_count"
            if key != "internal_long_low_energy_gap_count"
            else "energy_active_ratio"
        ] = 4 if key != "internal_long_low_energy_gap_count" else 0.1
    assert acoustic.review_recommendation({"turns": [{"metrics": metrics}]}) is deduction


@pytest.mark.parametrize(
    ("field", "bands"),
    [
        ("participation_interaction_score", [0.25, 0.5, 1, 1.5]),
        ("vocabulary_grammar_score", [0.25, 0.5, 0.75, 1]),
        ("relevance_pragmatics_score", [0.25, 0.5, 1, 1.5]),
    ],
)
def test_text_values_are_adopted_without_conversion(field, bands):
    for band in bands:
        assert (
            score_dialogue(*evidence([0], bands={**MAX_BANDS, field: band}))["dimensions"][field]
            == band
        )


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "duplicate",
        "version",
        "submission",
        "order",
        "sha",
        "proof",
        "stats",
        "metrics",
        "text",
        "count",
        "cross_replay",
        "same_replay",
        "guide",
        "initial",
        "boolean",
        "empty_id",
    ],
)
def test_rejects_damaged_evidence_and_replay_facts(fault):
    context, raw, facts = evidence([2, 1])
    turn = facts["turns"][0]
    if fault == "missing":
        raw.pop()
    elif fault == "duplicate":
        raw[1] = raw[0]
    elif fault == "version":
        raw[1]["requirement"]["version"] = "2"
    elif fault == "submission":
        raw[1]["input_refs"]["submission_id"] = "other"
    elif fault == "order":
        raw[1]["payload"]["turns"].reverse()
    elif fault == "sha":
        raw[1]["payload"]["turns"][0]["audio_evidence"]["original_sha256"] = "c" * 64
    elif fault == "proof":
        raw[1]["input_refs"]["dependencies"]["turns"][0]["asr_evidence_sha256"] = "c" * 64
    elif fault == "stats":
        raw[1]["payload"]["turns"][0]["stats"]["active_samples"] = True
    elif fault == "metrics":
        raw[1]["payload"]["turns"][0]["metrics"]["energy_active_ratio"] = 0.9
    elif fault == "text":
        raw[0]["payload"]["evaluation"]["vocabulary_grammar_score"] = True
    elif fault == "count":
        turn["replay_count"] = 1
    elif fault == "cross_replay":
        facts["turns"][1]["replay_playback_ids"][0] = turn["replay_playback_ids"][0]
    elif fault == "same_replay":
        turn["replay_playback_ids"][1] = turn["replay_playback_ids"][0]
    elif fault == "guide":
        turn["replay_playback_ids"][0] = "guide"
    elif fault == "initial":
        turn["replay_playback_ids"][0] = facts["turns"][1]["initial_playback_id"]
    elif fault == "boolean":
        facts["turns"][1]["replay_count"] = True
    else:
        turn["replay_playback_ids"][0] = " "
    with pytest.raises(ValueError):
        score_dialogue(context, raw, facts)


def test_zero_is_legal_and_teacher_adopted_score_reaches_whole_paper():
    args = evidence(
        [6],
        bands={
            **MAX_BANDS,
            "participation_interaction_score": 0.25,
            "vocabulary_grammar_score": 0.25,
            "relevance_pragmatics_score": 0.25,
        },
        chunks=[[(4096, 6400), (0, 24000)]],
    )
    # The active ratio gives 0.75 for speech, so the base is 1.50.
    before = deepcopy(args)
    automatic = score_dialogue(*args)
    assert automatic["base_score"] == automatic["replay_deduction"]["applied_deduction"] == 1.5
    assert automatic["score"] == 0
    assert automatic == json.loads(json.dumps(automatic, allow_nan=False)) == score_dialogue(*args)
    assert args == before
    paper = make_paper()
    paper[3]["score"] = automatic
    assert calculate_paper_score(paper)["total_score"] == 4
    paper[3]["score"] = apply_dialogue_override(args[0], automatic, 2)
    assert calculate_paper_score(paper)["total_score"] == 4.4
    assert automatic["score"] == 0


@pytest.mark.parametrize(
    "value", [0, 5, 3.123456, True, "4", float("nan"), float("inf"), -0.1, 5.1]
)
def test_teacher_override_uses_existing_numeric_contract(value):
    if type(value) in (float, int) and 0 <= value <= 5:
        assert apply_dialogue_override(CONTEXT, {}, value) == {"score": value}
    else:
        with pytest.raises(ValueError, match="override_value"):
            apply_dialogue_override(CONTEXT, {}, value)


@pytest.fixture
def dialogue_with_acoustics(db, bank, client, tmp_path, monkeypatch):
    spec = wav_spec(AudioTools(), "dialogue-acoustic-test", 16000)
    req = acoustic_requirement(asdict(spec))
    plugin = TestPlugin()
    plugin.evaluation_requirements["dialogue"] = [TEXT, req]
    registry = Registry([plugin], [DIALOGUE_TEXT_CONTRACT, DIALOGUE_ACOUSTIC_CONTRACT])
    monkeypatch.setattr("test_dialogue_store.registry", lambda: registry)
    monkeypatch.setattr("test_dialogue_http.registry", lambda: registry)
    flow = Flow(db, bank, tmp_path, 2, guide=GUIDE)
    app.dependency_overrides[get_audio_store] = lambda: flow.audio
    app.dependency_overrides[get_recording_store] = lambda: flow.upload[-1]
    return Api(db, client, flow, scope=TEACHER_MANAGEMENT_SCOPE), req


@pytest.mark.parametrize("damage", [None, "missing", "digest"])
def test_background_worker_persists_both_sources_and_feeds_scoring(
    dialogue_with_acoustics, network, monkeypatch, tmp_path, damage
):
    a, req = dialogue_with_acoustics
    configure(a, "deepseek")
    process = runtime(a, monkeypatch)
    for index, audio in enumerate([pcm((4096, 12800)), pcm((0, 12100))]):
        a.turn = a.state()["dialogue"]["turn_id"]
        if index == 0:
            a.finish(a.play("guide", "GUIDE"))
        a.finish(a.play(f"initial-{index}"))
        if index == 0:
            for replay in range(2):
                a.finish(a.play(f"replay-{replay}", "USER_REPLAY"))
        recording = a.record(f"record-{index}")
        assert a.upload(recording, audio.getvalue()).status_code == 200
        drain(process)
    reply = finish(a)
    assert reply.status_code == 200
    submission_id = UUID(reply.json()["submission_id"])
    if damage:
        with Session(a.db) as session:
            turn = session.get(Submission, submission_id).inputs["turns"][-1]
            path = a.flow.upload[-1].path(turn["storage_ref"], turn["sha256"])
        if damage == "missing":
            path.unlink()
        else:
            path.write_bytes(b"damaged")
    before = len(network.requests)
    network.responses["chat"] = _provider_response("deepseek", json.dumps(MAX_BANDS))
    monkeypatch.setenv("EVALUATION_DERIVED_AUDIO_ROOT", str(tmp_path / "derived-evaluation"))
    backend = build_evaluation_worker(a.db)
    text_adapter = backend.adapters.pop((TEXT["source"], TEXT["version"]))
    assert PRODUCTION_REGISTRY.supports("dialogue", req)
    assert not PRODUCTION_REGISTRY.supports("qa", req)
    assert backend.run_once()
    assert len(network.requests) == before
    with Session(a.db) as session:
        job = session.scalars(select(EvaluationJob).where(EvaluationJob.requirement == req)).one()
        assert job.status == ("FAILED" if damage else "READY")
        other = session.scalars(
            select(EvaluationJob).where(EvaluationJob.requirement == TEXT)
        ).one()
        assert other.status == "WAITING"
    backend.adapters[(TEXT["source"], TEXT["version"])] = text_adapter
    assert backend.run_once()
    assert not backend.run_once()
    assert [kind for kind, _ in network.requests[before:]] == ["chat"]

    with Session(a.db) as session:
        submission = session.get(Submission, submission_id)
        context = {
            "task_type": "dialogue",
            "target_rounds": 2,
            "paper_entry_id": submission.inputs["paper_entry_id"],
            "task_revision_id": submission.inputs["task_revision_id"],
        }
        rows = session.execute(
            select(EvaluationJob, RawEvaluation).join(
                RawEvaluation, RawEvaluation.job_id == EvaluationJob.job_id
            )
        ).all()
        assert len(rows) == 2
        envelopes = []
        for job, raw in rows:
            assert raw.input_refs == job.input_refs and raw.submission_id == submission_id
            if job.requirement == req:
                if damage:
                    expected = "AUDIO_MISSING" if damage == "missing" else "AUDIO_DIGEST_MISMATCH"
                    assert raw.error_code == expected and raw.payload is None
                else:
                    assert [turn["stats"]["total_samples"] for turn in raw.payload["turns"]] == [
                        12800,
                        12100,
                    ]
                    assert [
                        turn["metrics"]["energy_active_ratio"] for turn in raw.payload["turns"]
                    ] == [1, 0]
                    assert backend.registry.review_recommendation(req, raw.payload) is True
            envelopes.append(
                {
                    "payload": raw.payload,
                    "requirement": job.requirement,
                    "input_refs": raw.input_refs,
                }
            )
        if damage:
            with pytest.raises(ValueError, match="声学评价"):
                score_dialogue(context, envelopes, submission.inputs)
        else:
            result = score_dialogue(context, envelopes, submission.inputs)
            assert result["score"] == 4.25
            paper = make_paper()
            paper[3]["score"] = result
            assert calculate_paper_score(paper)["total_score"] == 4.85
