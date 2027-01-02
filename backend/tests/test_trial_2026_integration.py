"""Offline publication, immutable plans and real trial_2026 settlement."""

import json
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session
from test_fixed_audio import Synth
from test_paper import draft
from test_publication import TEST_AUDIO_CONFIG
from test_taskbank import CONTENT, write
from test_teacher_api import AUTH
from test_teacher_papers import AUDIO_CONFIG
from test_trial_2026_dialogue_scoring import evidence as dialogue_evidence
from test_trial_2026_qa_scoring import inputs as qa_evidence
from test_trial_2026_speaking_scoring import evidence as speaking_evidence

from app.api.teacher_scoring import safe
from app.evaluation.models import EvaluationJob, RawEvaluation
from app.evaluation.provider_config import save
from app.evaluation.source_identity import recording_input
from app.evaluation.worker import AdapterResult, InputSnapshot, run_once
from app.media.audio_normalization import processing_identity
from app.media.fixed_audio import AudioStore, prepare_audio
from app.media.recording import Recording
from app.papers.paper import EvaluationPlan, PaperEntry, add_entry, copy_paper
from app.papers.publication import PublicationBlocked, preflight_publication, publish, select_plugin
from app.scoring.models import AutomaticPaperScore, AutomaticTaskScore, ReviewedPaperScore
from app.scoring.registry import PRODUCTION_REGISTRY
from app.scoring.review import record_review
from app.scoring.settlement import settle_session
from app.sessions.assessment_session import (
    TEACHER_MANAGEMENT_SCOPE,
    create_session,
    ordered_tasks,
    start_attempt,
)
from app.sessions.close_manifest import close_session
from app.sessions.submission import _accept_submission
from app.taskbank.models import TaskRevision

pytest_plugins = ("test_teacher_api",)
PLUGIN = PRODUCTION_REGISTRY.resolve("trial_2026", "1.0.0")


@pytest.fixture
def deployment(db, monkeypatch):
    for name, value in {
        "IFLYTEK_ISE_APP_ID": "offline-app",
        "IFLYTEK_ISE_API_KEY": "offline-ise-key",
        "IFLYTEK_ISE_API_SECRET": "offline-ise-secret",
        "DASHSCOPE_API_KEY": "offline-qwen-key",
        "DASHSCOPE_REGION": "cn-beijing",
        "DASHSCOPE_WORKSPACE": "offline-space",
        "DEEPSEEK_API_KEY": "offline-deepseek-key",
        "VNEXT_LLM_PROVIDER_ENCRYPTION_KEY": Fernet.generate_key().decode(),
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("TRIAL_2026_SPEAKING_TEXT_MODEL", raising=False)
    with Session(db) as session, session.begin():
        save(session, provider="deepseek", model="deepseek-flash", api_key="offline-chat-key")


def make_draft(db, bank, grade, *, damage=None, dialogue_rounds=1, review_images=None):
    paper = draft(db, bank)
    open_type = "qa" if grade == "小班" else "speaking"
    types = ["instruction"] * 5 + ["repetition"] * 3 + ["dialogue", open_type]
    if damage == "count":
        types.pop()
    if damage == "mix":
        types[-1] = "speaking"
    references = iter(("小 猫", "我们一起读故事", "西瓜"))
    tasks = [
        write(
            db,
            bank,
            replace(
                CONTENT,
                task_type=kind,
                material_description="复核材料" if review_images and kind == open_type else None,
                grade_level="大班" if damage == "grade" and index == 0 else grade,
                target_rounds=dialogue_rounds if kind == "dialogue" else None,
                reference_answer=next(references) if kind == "repetition" else "A",
            ),
            code=f"{paper}-{index}",
            images=review_images.get(kind) if review_images else None,
        )
        for index, kind in enumerate(types)
    ]
    with Session(db) as session, session.begin():
        for index, task in enumerate(tasks):
            add_entry(
                session,
                paper_id=paper,
                expected_version=index,
                task_id=task.task_id,
                position=index + 1,
            )
        select_plugin(
            session,
            paper_id=paper,
            expected_version=len(tasks),
            plugin_id="trial_2026",
            version="1.0.0",
        )
    return paper, len(tasks) + 1


def freeze(db, paper, version):
    with Session(db) as session, session.begin():
        return publish(
            session, paper_id=paper, expected_version=version, audio_config=TEST_AUDIO_CONFIG
        )


@pytest.mark.parametrize("grade", ["小班", "中班", "大班"])
def test_production_registry_publishes_only_required_sources(
    db, bank, client, deployment, monkeypatch, grade
):
    assert PLUGIN in PRODUCTION_REGISTRY.selectable_plugins()
    response = client.get("/teacher/scoring/plugins", headers=AUTH)
    assert response.status_code == 200, response.text
    assert {
        "plugin_id": "trial_2026",
        "implementation_version": "1.0.0",
        "display_name": PLUGIN.display_name,
    } in response.json()
    if grade == "大班":
        monkeypatch.setenv("TRIAL_2026_SPEAKING_TEXT_MODEL", "deepseek-flash")
    paper, version = make_draft(db, bank, grade)
    monkeypatch.setenv("FIXED_AUDIO_CONFIG_JSON", json.dumps(AUDIO_CONFIG))
    preview = client.get(f"/teacher/papers/{paper}/publication-preflight", headers=AUTH)
    assert preview.status_code == 200, preview.text
    assert preview.json()["valid"]
    with Session(db) as session, session.begin():
        session.execute(text("SET TRANSACTION READ ONLY"))
        draft_result = preflight_publication(session, paper)
        assert draft_result.valid, draft_result
        assert session.scalar(select(func.count()).select_from(EvaluationPlan)) == 0
    for entry, row in zip(draft_result.entries, preview.json()["entries"], strict=True):
        assert row["paper_entry_id"] == str(entry.entry_id)
        assert row["requirements"] == [
            {
                "source": req["source"],
                "version": req["version"],
                "depends_on": req.get("depends_on"),
                "category": req["parameters"].get("category"),
            }
            for req in entry.requirements
        ]
    for private in (
        "offline-space",
        "offline-qwen-key",
        "offline-chat-key",
        "offline-ise-secret",
        "endpoint",
        "prompt_sha256",
        "prompt_version",
        "audio_spec",
        "parameters",
    ):
        assert private not in preview.text
    published = freeze(db, paper, version)
    assert published == draft_result
    types = {}
    with Session(db) as session:
        for entry in published.entries:
            assert session.get(EvaluationPlan, entry.entry_id).requirements == entry.requirements
            types.setdefault(entry.task_type, []).append(entry.requirements)
    assert types["instruction"] == [[]] * 5
    assert [
        (
            reqs[0]["parameters"]["category"],
            reqs[0]["parameters"]["group"],
            reqs[0]["parameters"]["grade"],
        )
        for reqs in types["repetition"]
    ] == [
        ("read_word", "pupil", None),
        ("read_sentence", "pupil", "junior"),
        ("read_word", "pupil", None),
    ]
    assert all(
        [(r["source"], r["version"]) for r in reqs] == [("iflytek-ise", "1")]
        for reqs in types["repetition"]
    )
    assert [(r["source"], r["version"]) for r in types["dialogue"][0]] == [
        ("dialogue-text-evaluation", "1"),
        ("local-dialogue-acoustic", "1"),
    ]
    assert all("depends_on" not in r for r in types["dialogue"][0])
    if grade == "小班":
        asr, model, local = types["qa"][0]
        assert [(r["source"], r["version"]) for r in (asr, model, local)] == [
            ("dashscope-qwen3-asr", "1"),
            ("qa-text-evaluation", "1"),
            ("local-qa-acoustic", "1"),
        ]
    else:
        asr, model, local = types["speaking"][0]
        assert (asr["source"], asr["version"]) == ("dashscope-speaking-qwen3-asr", "1")
        assert model["source"] == (
            "deepseek-speaking-text" if grade == "大班" else "dashscope-speaking-text"
        )
        assert model["version"] == "1"
        assert (local["source"], local["version"]) == ("local-speaking-acoustic", "2")
        assert asr["parameters"]["confirmed_no_text"] is False
    assert model["depends_on"] == {"requirement_index": 0, "source": asr["source"], "version": "1"}
    assert "depends_on" not in asr and "depends_on" not in local
    assert "offline-qwen-key" not in str(published) and "offline-chat-key" not in str(published)


@pytest.mark.parametrize("damage", ["count", "grade", "mix"])
def test_structure_blocks_publication(db, bank, client, deployment, monkeypatch, damage):
    paper, version = make_draft(db, bank, "小班", damage=damage)
    with pytest.raises(PublicationBlocked) as rejected:
        freeze(db, paper, version)
    expected = {"count": "十个", "grade": "同一学段", "mix": "矩阵"}[damage]
    assert any(expected in blocker for blocker in rejected.value.result.blockers)
    monkeypatch.setenv("FIXED_AUDIO_CONFIG_JSON", json.dumps(AUDIO_CONFIG))
    url = f"/teacher/papers/{paper}"
    preview = client.get(f"{url}/publication-preflight", headers=AUTH)
    response = client.post(f"{url}/publish", headers=AUTH, json={"expected_version": version})
    assert preview.status_code == 200
    assert response.status_code == 409
    assert response.json()["detail"] == preview.json()
    assert preview.json()["entries"][5]["requirements"] == [
        {"source": "iflytek-ise", "version": "1", "depends_on": None, "category": "read_word"}
    ]
    with Session(db) as session:
        assert session.scalar(select(func.count()).select_from(EvaluationPlan)) == 0


@pytest.mark.parametrize(
    ("reference", "failure"),
    [(None, "参考文本"), ("字", "read_syllable"), ("字" * 41, "read_chapter")],
)
def test_outside_supported_ise_categories(reference, failure):
    with pytest.raises(ValueError, match=failure):
        PLUGIN.resolve_requirements(
            SimpleNamespace(task_type="repetition", reference_answer=reference), None
        )


def test_only_affected_tasks_are_blocked_by_deployment(db, bank, deployment, monkeypatch):
    paper, _ = make_draft(db, bank, "中班")
    monkeypatch.setenv("TRIAL_2026_SPEAKING_TEXT_MODEL", "unsupported-model")
    monkeypatch.delenv("IFLYTEK_ISE_API_KEY")
    with Session(db) as session:
        result = preflight_publication(session, paper)
    assert not result.valid
    for entry in result.entries:
        if entry.task_type == "speaking":
            assert "TRIAL_2026_SPEAKING_TEXT_MODEL" in entry.blockers[0]
        elif entry.task_type == "repetition":
            assert "IFLYTEK_ISE_API_KEY" in entry.blockers[0]
        else:
            assert not entry.blockers


def test_copy_and_session_use_frozen_configuration(db, bank, deployment, monkeypatch, tmp_path):
    paper, version = make_draft(db, bank, "中班")
    original = freeze(db, paper, version)
    newest = write(
        db, bank, replace(CONTENT, reference_answer="不再使用的参考文本"), code=f"{paper}-5"
    )
    monkeypatch.setenv("TRIAL_2026_SPEAKING_TEXT_MODEL", "deepseek-flash")
    monkeypatch.setenv("DASHSCOPE_WORKSPACE", "changed")
    monkeypatch.delenv("IFLYTEK_ISE_API_KEY")
    monkeypatch.delenv("VNEXT_LLM_PROVIDER_ENCRYPTION_KEY")
    with Session(db) as session, session.begin():
        copied = copy_paper(session, source_id=paper).paper_id
    frozen_copy = freeze(db, copied, 0)
    assert [r.requirements for r in frozen_copy.entries] == [
        r.requirements for r in original.entries
    ]
    assert [r.revision_id for r in frozen_copy.entries] == [r.revision_id for r in original.entries]
    assert newest.task_revision_id != original.entries[5].revision_id

    store = AudioStore(tmp_path)
    prepare_audio(db, copied, store, Synth())
    with Session(db) as session, session.begin():
        owner = create_session(
            session,
            paper_id=copied,
            scope=TEACHER_MANAGEMENT_SCOPE,
            create_request_id="copy",
            review_policy={"version": "v1", "default_ratio": 0},
            store=store,
        )
        assert len(ordered_tasks(session, owner.session_id)) == 10


def test_frozen_match_requires_source_and_dependency(db, deployment):
    qa = SimpleNamespace(task_type="qa")
    with pytest.raises(ValueError, match="不支持"):
        PLUGIN.score_task({"task_type": "other"}, [], {})
    with pytest.raises(ValueError):
        PLUGIN.score_task({"task_type": "qa"}, [], {})
    assert not PRODUCTION_REGISTRY.matches_frozen_plan("trial_2026", "1.0.0", qa, [])
    with Session(db) as session:
        plan = PLUGIN.resolve_requirements(qa, session)
    assert not PRODUCTION_REGISTRY.matches_frozen_plan("trial_2026", "1.0.0", qa, plan[:-1])
    assert not PRODUCTION_REGISTRY.matches_frozen_plan("trial_2026", "1.0.0", qa, plan[::-1])
    invalid = [
        plan[0],
        {**plan[1], "depends_on": {**plan[1]["depends_on"], "requirement_index": 2}},
        plan[2],
    ]
    assert not PRODUCTION_REGISTRY.matches_frozen_plan("trial_2026", "1.0.0", qa, invalid)
    with pytest.raises(ValueError, match="不支持"):
        PLUGIN.apply_override({"task_type": "other"}, {}, 4)


@pytest.mark.parametrize("task_type", ["instruction", "repetition", "qa", "dialogue", "speaking"])
def test_override_dispatches_existing_contract(task_type):
    original = {"score": 3.5}
    assert PLUGIN.apply_override({"task_type": task_type}, original, 4.25) == {"score": 4.25}
    with pytest.raises(ValueError):
        PLUGIN.apply_override({"task_type": task_type}, original, True)
    assert original == {"score": 3.5}


def test_speaking_dispatches_existing_contract():
    evaluations, facts = speaking_evidence()
    assert PLUGIN.score_task({"task_type": "speaking"}, evaluations, facts)["score"] == 5


def test_labels_only_expose_finite_contract_values():
    result = safe(
        {
            "total_score": 3.5,
            "level": "良好",
            "reference_answer": "private",
            "task_type_summaries": [
                {"task_type": "dialogue", "score": 4, "prompt": "private"},
                {"task_type": "private", "level": "private"},
            ],
        }
    )
    assert result.redacted
    assert result.value == {
        "total_score": 3.5,
        "level": "良好",
        "task_type_summaries": [{"task_type": "dialogue", "score": 4}, {}],
    }


class FixtureEvaluation:
    """The evaluation Worker uses synthetic payloads with frozen submission identities."""

    def __init__(self, evidence, *, invalid=False):
        self.evidence = evidence
        self.invalid = invalid
        self.calls = 0

    def resolve_inputs(self, session, submission, revision, requirement):
        refs, payload = self.evidence[(submission.submission_id, requirement["source"])]
        if requirement["source"] == "dashscope-qwen3-asr":
            recording = recording_input(session, submission)
            refs = {key: recording[key] for key in ("recording_id", "sha256", "media_type")}
        return InputSnapshot(dict(refs), {"result": payload})

    def evaluate(self, inputs, requirement):
        self.calls += 1
        provider, model = {
            "iflytek-ise": ("iflytek", "iflytek-ise-streaming"),
            "dashscope-qwen3-asr": ("dashscope", "qwen3-asr-flash"),
            "qa-text-evaluation": ("deepseek", "deepseek-flash"),
            "dialogue-text-evaluation": ("deepseek", "deepseek-flash"),
        }.get(requirement["source"], ("local", requirement["source"]))
        return AdapterResult(inputs.payload["result"], provider, model, requirement["version"])

    def validate_result(self, result, requirement):
        return not (self.invalid and requirement["source"] == "iflytek-ise")


def seal_fixtures(session, session_id):
    evidence, first = {}, None
    for task in ordered_tasks(session, session_id):
        attempt = start_attempt(
            session, session_id=session_id, session_task_id=task.session_task_id
        )
        entry = session.get(PaperEntry, task.paper_entry_id)
        revision = session.get(TaskRevision, entry.task_revision_id)
        plan = session.get(EvaluationPlan, entry.paper_entry_id)
        kind = revision.task_type
        facts, rows = {"replay_playback_ids": []}, []
        if kind == "instruction":
            facts["selected_choice_id"] = "A"
        elif kind == "repetition":
            rows = [
                ({}, {"scores": {"total_score": 100}, "is_rejected": False, "except_info": "0"})
            ]
        elif kind == "qa":
            recording = Recording(
                attempt_id=attempt.attempt_id,
                status="STARTED",
                request_id="fixture",
            )
            session.add(recording)
            session.flush()
            recording.status = "SAVED"
            recording.storage_ref, recording.sha256, recording.media_type = (
                "fixture",
                "a" * 64,
                "audio/wav",
            )
            session.flush()
            facts["recording_id"] = str(recording.recording_id)
            payloads = [row["payload"] for row in qa_evidence()]
            audio = payloads[-1]["audio_evidence"]
            spec = plan.requirements[-1]["parameters"]["audio_spec"]
            audio.update(
                audio_spec=spec,
                recording_id=str(recording.recording_id),
                processing_id=processing_identity(recording.sha256, spec),
            )
            rows = [({}, payload) for payload in payloads]
        elif kind == "dialogue":
            _, results, facts = dialogue_evidence([0])
            results[0]["payload"]["evaluation"].update(review_recommended=False, review_reasons=[])
            facts.update(
                paper_entry_id=str(entry.paper_entry_id),
                task_revision_id=str(revision.task_revision_id),
            )
            for result in results:
                refs = result["input_refs"]["dependencies"]
                refs["attempt_id"] = str(attempt.attempt_id)
            for turn in results[-1]["payload"]["turns"]:
                audio = turn["audio_evidence"]
                spec = plan.requirements[-1]["parameters"]["audio_spec"]
                audio.update(
                    audio_spec=spec,
                    processing_id=processing_identity(audio["original_sha256"], spec),
                )
            rows = [(row["input_refs"]["dependencies"], row["payload"]) for row in results]
        submission = _accept_submission(
            session, task=task, attempt=attempt, request_id="fixture-submit", inputs=facts
        )
        if first is None:
            first = (task.session_task_id, submission.submission_id)
        for requirement, row in zip(plan.requirements, rows, strict=True):
            evidence[(submission.submission_id, requirement["source"])] = row
    return evidence, first


@pytest.mark.parametrize("invalid", [False, True])
def test_database_scoring_review_and_teacher_projection(
    db, bank, deployment, client, tmp_path, monkeypatch, invalid
):
    paper, version = make_draft(db, bank, "小班")
    published = freeze(db, paper, version)
    store = AudioStore(tmp_path)
    prepare_audio(db, paper, store, Synth())
    with Session(db) as session, session.begin():
        owner = create_session(
            session,
            paper_id=paper,
            scope=TEACHER_MANAGEMENT_SCOPE,
            create_request_id="scoring",
            review_policy={
                "version": "v1",
                "default_ratio": 0,
                "paper_entry_ratios": {str(published.entries[0].entry_id): 1},
            },
            store=store,
        )
        sid = owner.session_id
        evidence, (task_id, submission_id) = seal_fixtures(session, sid)
        close_session(session, session_id=sid, close_request_id="close")
        assert settle_session(session, session_id=sid) is None
        assert session.scalar(select(AutomaticPaperScore)) is None

    # Settlement uses persisted planning facts after deployment settings disappear.
    monkeypatch.delenv("DASHSCOPE_WORKSPACE")
    adapter = FixtureEvaluation(evidence, invalid=invalid)
    adapters = {(source, "1"): adapter for _, source in evidence}
    for _ in range(2):
        run_once(
            db,
            registry=PRODUCTION_REGISTRY,
            adapters=adapters,
            lease=timedelta(minutes=1),
            batch_size=20,
            scope=TEACHER_MANAGEMENT_SCOPE,
        )
    with Session(db) as session, session.begin():
        jobs = list(session.scalars(select(EvaluationJob)))
        assert len(jobs) == adapter.calls == 8
        assert settle_session(session, session_id=sid) is None
        paper_score = session.scalar(select(AutomaticPaperScore))
        if invalid:
            assert paper_score is None
            assert {j.status for j in jobs if j.requirement["source"] == "iflytek-ise"} == {
                "INVALID"
            }
            assert session.scalar(select(func.count()).select_from(AutomaticTaskScore)) == 7
            return
        assert paper_score.result["total_score"] == 5
        assert session.scalar(select(func.count()).select_from(RawEvaluation)) == 8

    endpoint = f"/teacher/sessions/{sid}"
    response = client.get(endpoint + "/scoring", headers=AUTH)
    assert response.status_code == 200, response.text
    initial = response.json()
    assert initial["automatic_paper_score"]["result"]["value"]["level"] == "优秀"
    assert initial["automatic_paper_score"]["result"]["value"]["total_score_percent"] == 100
    tasks = {
        row["task_type"]: row["automatic_score"]["result"]["value"] for row in initial["tasks"]
    }
    assert tasks["instruction"]["is_correct"] is True
    assert tasks["qa"]["dimensions"]["grammar_score"] == 1
    assert tasks["dialogue"]["replay_deduction"]["turns"][0]["replay_count"] == 0
    assert tasks["repetition"]["ise_total_score"] == 100

    def unexpected_task_scoring(*args):
        pytest.fail("Review must not rerun the task scorer")

    monkeypatch.setattr(PLUGIN, "score_task", unexpected_task_scoring)
    with Session(db) as session, session.begin():
        record_review(
            session,
            session_id=sid,
            session_task_id=task_id,
            submission_id=submission_id,
            operation_id="override",
            teacher_id="offline-teacher",
            expected_revision=0,
            action="OVERRIDE",
            override_value=0,
        )
        assert session.scalar(select(ReviewedPaperScore)).result["total_score"] == 4.7
        assert settle_session(session, session_id=sid) is not None
        assert session.scalar(select(func.count()).select_from(EvaluationJob)) == 8
        assert session.scalar(select(func.count()).select_from(RawEvaluation)) == 8
    final = client.get(endpoint + "/result", headers=AUTH).json()
    assert final["ready"] is True
    assert final["paper_score"]["result"]["value"]["total_score"] == 4.7
    assert final["tasks"][0]["effective_score"]["value"] == {"score": 0}
