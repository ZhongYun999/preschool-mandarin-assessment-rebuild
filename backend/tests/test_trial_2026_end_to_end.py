"""三学段正式试测链路验收，供应商调用全部在网络或 SDK 边界替换。"""

import base64
import json
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
import test_qa_http as recording_http
import websocket
from sqlalchemy import event, select
from sqlalchemy.orm import Session
from test_assessment_http import access, create_body, issue
from test_dashscope_asr import body as asr_response
from test_dialogue_text_evaluation import RESULT as DIALOGUE_RESULT
from test_dialogue_text_evaluation import _provider_response
from test_dialogue_worker import drain
from test_iflytek_ise import FakeSocket, response_xml
from test_qa_acoustic import pcm
from test_qa_formal_text_contract import RESULT as QA_RESULT
from test_result_export import BASE_URL, assert_final_workbook, assert_pending_workbook
from test_speaking_submission import finish as finish_speaking
from test_speaking_submission import policy
from test_speaking_text_evaluation import RESULT as SPEAKING_RESULT
from test_taskbank import CONTENT, write
from test_taskbank_import import picture
from test_teacher_api import AUTH
from test_teacher_papers import AUDIO_CONFIG
from test_trial_2026_integration import PLUGIN, make_draft
from test_tts_worker import FINISHED, fake_client

from app.api.teacher_api import get_image_store
from app.api.teacher_auth import COOKIE_NAME, dummy_hash, token_digest
from app.auth.models import AuthSession, User
from app.evaluation import dialogue_text_contract, qa_formal_text_contract, speaking_text_contract
from app.evaluation.models import EvaluationJob, RawEvaluation
from app.evaluation.provider_config import save
from app.evaluation.worker import authorize_retry
from app.main import app
from app.media.dashscope_tts import DashScopeSynthesizer
from app.media.fixed_audio import AudioStore, prepare_audio
from app.media.recording import Recording
from app.media.recording_store import RecordingStore
from app.papers.paper import EvaluationPlan
from app.scoring.models import AutomaticPaperScore, AutomaticTaskScore, FinalScoreResult
from app.sessions.assessment_session import AssessmentSession
from app.sessions.close_manifest import CloseManifestEntry
from app.sessions.submission import EvaluationIntent, Submission
from app.taskbank.excel import ImageData
from app.taskbank.image_store import ImageStore
from app.taskbank.models import Asset
from app.workers.background import build_evaluation_worker, settlement_once
from app.workers.interaction import build_worker

pytest_plugins = ("test_trial_2026_integration", "test_dialogue_providers")

# S1.0 §10.1: instruction 2.95, repetition 2.085, QA 3.80, Dialogue 3.00,
# Speaking 3.75. Middle: replacing 3.75 by 4.50 adds 0.1875 before rounding.
EXPECTED = {
    "小班": (2.87, 2.87, "不合格"),
    "中班": (2.90, 3.09, "合格"),
    "大班": (3.03, 3.03, "合格"),
}
TARGETS = {
    "小 猫": ("read_word", 85),
    "我们一起读故事": ("read_sentence", 64),
    "西瓜": ("read_word", 0),
}
VOICE = "再说一个细节。"


@pytest.fixture
def providers(network, deployment, monkeypatch, tmp_path):
    import dashscope

    calls = SimpleNamespace(http=[], ise=[], tts=[], formal=False, fail_asr=False, late=None)
    prompts = {
        "current JSON prompt": ("followup", {"next_question": "它在做什么？", "should_end": False}),
        "fixture guidance": ("guidance", {"guidance_text": VOICE}),
        qa_formal_text_contract.PROMPT: (
            "qa-text",
            {**QA_RESULT, "pragmatic_score": 0.3, "completeness_score": 0.25},
        ),
        speaking_text_contract.PROMPT: (
            "speaking-text",
            {
                **SPEAKING_RESULT,
                "content_coherence_score": 1.5,
                "vocabulary_grammar_score": 0.75,
                "expression_naturalness_score": 0.75,
                "review_recommended": False,
                "review_reasons": [],
            },
        ),
        dialogue_text_contract.PROMPT: (
            "dialogue-text",
            {
                **DIALOGUE_RESULT,
                "participation_interaction_score": 1,
                "review_recommended": False,
                "review_reasons": [],
            },
        ),
    }

    def handle(request):
        data = json.loads(request.content)
        vendor = "deepseek" if request.url.host == "api.deepseek.com" else "dashscope"
        data["fixture_host"] = request.url.host
        if data["model"] == "qwen3-asr-flash":
            calls.http.append(("formal-asr" if calls.formal else "process-asr", vendor, data))
            if calls.fail_asr:
                calls.fail_asr = False
                return httpx.Response(400, json={"code": "InvalidParameter", "message": "fixture"})
            return httpx.Response(200, json=asr_response("合成语音的转写"))
        messages = data.get("input", data)["messages"]
        kind, content = prompts[messages[0]["content"]]
        if kind == "speaking-text" and vendor == "dashscope":
            content = {
                **content,
                "review_recommended": True,
                "review_reasons": ["合成转写存在歧义"],
            }
        calls.http.append((kind, vendor, data))
        return _provider_response(vendor, json.dumps(content, ensure_ascii=False))

    original_client = dashscope.Client

    def client(**kwargs):
        if "base_url" in kwargs:
            return original_client(**kwargs)
        call = {}
        calls.tts.append(call)
        return fake_client([bytes(320), FINISHED], call)(**kwargs)

    monkeypatch.setattr(network, "handle", handle)
    monkeypatch.setattr(dashscope, "Client", client)

    class StreamingISE(FakeSocket):
        def recv(self):
            if self.sent[-1]["business"].get("aus") == 4:
                business = self.sent[0]["business"]
                text = business["text"].removeprefix("\ufeff")
                category, score = TARGETS[text]
                assert business["category"] == category
                assert business["group"] == "pupil"
                assert business.get("grade") == ("junior" if category == "read_sentence" else None)
                calls.ise.append((text, category))
                if calls.late is not None:
                    redo, calls.late = calls.late, None
                    redo()
                    score = 20  # Old evidence would visibly change the current score.
                xml = response_xml(category, f'total_score="{score}"')
                self.response = json.dumps(
                    {
                        "code": 0,
                        "data": {"status": 2, "data": base64.b64encode(xml.encode()).decode()},
                    }
                )
            return super().recv()

    monkeypatch.setattr(websocket, "create_connection", lambda *a, **kw: StreamingISE(None))
    for key, path in {
        "FIXED_AUDIO_ROOT": "fixed",
        "RECORDING_ROOT": "recordings",
        "EVALUATION_DERIVED_AUDIO_ROOT": "formal-derived",
        "INTERACTION_DERIVED_AUDIO_ROOT": "process-derived",
    }.items():
        monkeypatch.setenv(key, str(tmp_path / path))
    guidance = tmp_path / "guidance.txt"
    guidance.write_text("fixture guidance", encoding="utf-8")
    monkeypatch.setenv("SPEAKING_GUIDANCE_PROMPT_FILE", str(guidance))
    monkeypatch.setenv("SPEAKING_GUIDANCE_MODEL", "qwen-plus")
    for name in ("FIXED_AUDIO_CONFIG_JSON", "INTERACTION_TTS_CONFIG_JSON"):
        monkeypatch.setenv(name, json.dumps(AUDIO_CONFIG))
    return calls


def ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def play(client, url, headers, attempt, kind="INITIAL_PROMPT", **extras):
    started = ok(
        client.post(
            url + "/playbacks",
            headers=headers,
            json={"attempt_id": attempt, "request_id": str(uuid4()), "kind": kind, **extras},
        )
    )
    ok(
        client.post(
            url + f"/playbacks/{started['playback_id']}/finish",
            headers=headers,
            json={"attempt_id": attempt, "completed": True},
        )
    )


def record(client, url, headers, attempt, data, **extras):
    rid = ok(
        client.post(
            url + "/recordings",
            headers=headers,
            json={"attempt_id": attempt, "request_id": str(uuid4()), **extras},
        )
    )["recording_id"]
    ok(
        client.post(
            url + f"/recordings/{rid}/content",
            headers={**headers, "X-Attempt-Id": attempt, "Content-Type": "audio/wav"},
            content=data,
        )
    )
    return rid


def submit_recording(client, flow, index, kind, replay):
    attempt = recording_http.deliver(client, flow, index, replay=replay)
    url = recording_http.base(flow, index)
    rid = record(client, url, flow["headers"], attempt, pcm((4096, 9600)).getvalue())
    submitted = ok(
        recording_http.submit(
            client, flow, attempt, rid, index, request=str(uuid4()), task_type=kind
        )
    )
    return attempt, UUID(submitted["submission_id"])


def dialogue(client, flow, index, interaction):
    url, headers = recording_http.base(flow, index), flow["headers"]
    attempt = ok(client.post(url + "/attempt", headers=headers))["attempt_id"]
    for sample, length, replays in ((4096, 6400, 2), (20000, 12800, 1)):
        state = ok(client.get(flow["root"], headers=headers))["tasks"][index]["dialogue"]
        turn = {"turn_id": state["turn_id"]}
        play(client, url, headers, attempt, **turn)
        for _ in range(replays):
            play(client, url, headers, attempt, "USER_REPLAY", **turn)
        record(client, url, headers, attempt, pcm((sample, length)).getvalue(), **turn)
        drain(interaction)
    out = ok(
        client.post(
            url + "/submissions/dialogue",
            headers=headers,
            json={"attempt_id": attempt, "finish_request_id": "dialogue-complete"},
        )
    )
    return UUID(out["submission_id"])


def speaking(client, flow, index, interaction):
    ok(policy(client, 1))
    url, headers = recording_http.base(flow, index), flow["headers"]
    attempt = recording_http.deliver(client, flow, index)
    record(client, url, headers, attempt, pcm((4096, 9600)).getvalue())
    drain(interaction)
    help_id = ok(
        client.post(
            url + "/help-requests",
            headers=headers,
            json={"attempt_id": attempt, "request_id": "speaking-help"},
        )
    )["help_request_id"]
    drain(interaction)
    play(client, url, headers, attempt, "GUIDANCE", help_request_id=help_id)
    record(client, url, headers, attempt, pcm((8192, 12800)).getvalue())
    drain(interaction)
    return UUID(ok(finish_speaking(client, url, headers, attempt))["submission_id"])


def stored_evidence(session):
    raw = {
        row.evaluation_id: (row.job_id, row.status, row.input_fingerprint, row.payload)
        for row in session.scalars(select(RawEvaluation))
    }
    tasks = {
        row.submission_id: (row.score_id, row.raw_evaluation_ids, row.result)
        for row in session.scalars(select(AutomaticTaskScore))
    }
    paper = session.scalars(select(AutomaticPaperScore)).one()
    return raw, tasks, (paper.score_id, paper.result)


def assert_jobs(session, submitted, flow, grade, old_submission):
    jobs = list(session.scalars(select(EvaluationJob)))
    active = [job for job in jobs if job.submission_id in submitted]
    assert len(active) == 8 and len(jobs) == 8 + bool(old_submission)
    assert len(list(session.scalars(select(EvaluationIntent)))) == len(jobs)
    assert {job.submission_id for job in active} == set(submitted[5:])
    assert set(session.scalars(select(CloseManifestEntry.submission_id))) == set(submitted)
    for job in active:
        plan = session.get(EvaluationPlan, job.paper_entry_id)
        task = session.get(Submission, job.submission_id)
        raw = session.scalars(
            select(RawEvaluation).where(
                RawEvaluation.job_id == job.job_id, RawEvaluation.status == "READY"
            )
        ).one()
        refs = raw.input_refs
        assert job.status == "READY" and job.requirement == plan.requirements[job.requirement_index]
        assert raw.input_fingerprint == job.input_fingerprint and refs == job.input_refs
        assert refs["submission_id"] == str(job.submission_id)
        assert refs["task_revision_id"] == str(plan.task_revision_id)
        assert refs["paper_entry_id"] == str(job.paper_entry_id)
        source = job.requirement["source"]
        if source in ("iflytek-ise", "dashscope-qwen3-asr", "local-qa-acoustic"):
            recording = session.get(Recording, UUID(task.inputs["recording_id"]))
            assert refs["dependencies"]["recording_id"] == str(recording.recording_id)
            assert refs["dependencies"]["sha256"] == recording.sha256
        if source == "iflytek-ise":
            assert (
                raw.payload["scores"]["total_score"]
                == (85, 64, 0)[submitted.index(job.submission_id) - 5]
            )
        if source in ("dialogue-text-evaluation", "local-dialogue-acoustic"):
            assert [turn["recording_id"] for turn in refs["dependencies"]["turns"]] == [
                turn["recording_id"] for turn in task.inputs["turns"]
            ]
            assert [turn["asr_evidence_id"] for turn in refs["dependencies"]["turns"]] == [
                turn["asr"]["evidence_id"] for turn in task.inputs["turns"]
            ]
            assert [turn["sha256"] for turn in refs["dependencies"]["turns"]] == [
                turn["sha256"] for turn in task.inputs["turns"]
            ]
            assert [turn["replay_count"] for turn in task.inputs["turns"]] == [2, 1]
            if source == "local-dialogue-acoustic":
                assert [x["stats"]["active_samples"] for x in raw.payload["turns"]] == [6400, 12800]
            else:
                assert raw.execution_snapshot["provider"] == (
                    "dashscope" if grade == "小班" else "deepseek"
                )
        if source == "qa-text-evaluation":
            assert refs["dependencies"]["asr"]["recording_id"] == task.inputs["recording_id"]
            assert raw.execution_snapshot["provider"] == "dashscope"
        if task.inputs.get("schema") == "speaking-input-v1":
            segment_ids = [item["segment_id"] for item in task.inputs["segments"]]
            assert len(segment_ids) == 2 and task.inputs["effective_help_count"] == 1
            assert [
                item["segment_id"] for item in refs["speaking_source"]["segments"]
            ] == segment_ids
            assert refs["dependencies"]["speaking_consumption"]["segment_ids"] == segment_ids
            assert [item["sha256"] for item in refs["speaking_source"]["segments"]] == [
                item["sha256"] for item in task.inputs["segments"]
            ]
            if source == "local-speaking-acoustic":
                assert job.requirement["version"] == "2"
    if old_submission:
        old_job = next(job for job in jobs if job.submission_id == old_submission)
        old_raw = session.scalars(
            select(RawEvaluation).where(RawEvaluation.job_id == old_job.job_id)
        ).one()
        assert old_raw.payload["scores"]["total_score"] == 20
        assert old_submission not in set(session.scalars(select(AutomaticTaskScore.submission_id)))
    assert [task["task_type"] for task in flow["tasks"][:5]] == ["instruction"] * 5


def teacher_decision(client, endpoint, task, revision, action, **extra):
    return ok(
        client.post(
            f"{endpoint}/reviews/{task['session_task_id']}/decisions",
            headers=AUTH,
            json={
                "submission_id": task["submission_id"],
                "operation_id": action,
                "expected_revision": revision,
                "action": action,
                **extra,
            },
        )
    )


def review_fixture_images(db, tmp_path, monkeypatch):
    store = ImageStore(tmp_path / "review-images")
    monkeypatch.setitem(app.dependency_overrides, get_image_store, lambda: store)
    assets = {}
    with Session(db) as session, session.begin():
        for slot, color in zip(
            ("option_A", "option_B", "option_C", "question_image"),
            ("red", "purple", "blue", "green"),
            strict=True,
        ):
            data = picture(color)
            image = ImageData(data, sha256(data).hexdigest(), "image/png")
            asset = Asset(
                storage_ref=store.put(image), sha256=image.sha256, media_type=image.media_type
            )
            session.add(asset)
            session.flush()
            assets[slot] = asset.asset_id
    return {
        "instruction": {key: value for key, value in assets.items() if key.startswith("option_")},
        "qa": {"question_image": assets["question_image"]},
        "speaking": {"question_image": assets["question_image"]},
    }


def review_url(endpoint, task):
    return f"{endpoint}/reviews/{task['session_task_id']}/evidence"


def assert_review_materials(db, client, endpoint, initial, headers, old_submission):
    views = []
    for index in (0, 5, 8, 9):
        task = initial["tasks"][index]
        url = review_url(endpoint, task)
        response = client.get(url, headers=AUTH)
        evidence = ok(response)
        assert response.headers["Cache-Control"] == "no-store"
        assert evidence["submission_id"] == task["submission_id"]
        assert evidence["manifest_id"] == initial["manifest_id"]
        assert evidence["automatic_score"] == task["automatic_score"]
        assert evidence["revision_version"] == 1
        for key in (
            "storage_ref",
            "input_refs",
            "execution_snapshot",
            "system_prompt",
            "scoring_instruction",
            "offline-",
        ):
            assert key not in response.text
        assert client.get(url, headers=headers).status_code == 401
        views.append(evidence)

    instruction, repetition, dialogue, open_task = views
    assert instruction["prompt_text"] == CONTENT.prompt_text
    assert instruction["answer"] == {
        "task_type": "instruction",
        "selected_choice_id": "A",
        "correct_choice_id": "A",
        "replay_count": 2,
    }
    assert set(instruction["images"]) == {"option_A", "option_B", "option_C"}
    assert client.get(instruction["images"]["option_A"], headers=AUTH).content == picture("red")
    assert client.get(instruction["images"]["option_A"], headers=headers).status_code == 401
    assert repetition["answer"]["reference_text"] == "小 猫"
    assert repetition["answer"]["replay_count"] == 2
    ise = repetition["evaluations"][0]
    assert ise["source"] == "iflytek-ise" and ise["values"]["total_score"] == 85
    repetition_audio = repetition["answer"]["recording"]
    assert client.get(repetition_audio["url"], headers=AUTH).content == pcm((4096, 9600)).getvalue()

    turns = dialogue["answer"]["turns"]
    assert [row["position"] for row in turns] == [1, 2]
    assert [row["question"] for row in turns] == [CONTENT.prompt_text, "它在做什么？"]
    assert [row["source"] for row in turns] == ["PRESET", "LLM"]
    assert [row["replay_count"] for row in turns] == [2, 1]
    assert all(row["transcript"]["source"] == "PROCESS_ASR" for row in turns)
    for row, (sample, length) in zip(turns, ((4096, 6400), (20000, 12800)), strict=True):
        url = row["recording"]["url"]
        response = client.get(url, headers=AUTH)
        assert response.content == pcm((sample, length)).getvalue()
        assert response.headers["content-type"] == "audio/wav"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert client.get(url, headers=headers).status_code == 401
        assert (
            client.get(url.replace(initial["session_id"], str(uuid4())), headers=AUTH).status_code
            == 404
        )
        assert (
            client.get(
                url.replace(dialogue["session_task_id"], repetition["session_task_id"]),
                headers=AUTH,
            ).status_code
            == 404
        )
    assert set(next(row for row in dialogue["evaluations"] if row["turns"])["turns"]) == {"1", "2"}
    assert client.get(open_task["images"]["question_image"], headers=AUTH).content == picture(
        "green"
    )
    assert open_task["material_description"] == "复核材料"
    answer = open_task["answer"]
    if answer["task_type"] == "qa":
        assert answer["transcript"] == {
            "source": "FORMAL_ASR",
            "status": "TEXT",
            "text": "合成语音的转写",
        }
        assert (
            client.get(answer["recording"]["url"], headers=AUTH).content
            == pcm((4096, 9600)).getvalue()
        )
        assert {row["source"] for row in open_task["evaluations"]} == {
            "qa-text-evaluation",
            "local-qa-acoustic",
        }
    else:
        assert answer["effective_help_count"] == 1
        assert [row["text"] for row in answer["delivered_help"]] == [VOICE]
        assert [row["position"] for row in answer["segments"]] == [1, 2]
        for row, (sample, length) in zip(
            answer["segments"], ((4096, 9600), (8192, 12800)), strict=True
        ):
            assert row["transcript"]["source"] == "FORMAL_ASR"
            assert (
                client.get(row["recording"]["url"], headers=AUTH).content
                == pcm((sample, length)).getvalue()
            )

    if old_submission:
        with Session(db) as session:
            paper_id = session.get(AssessmentSession, UUID(initial["session_id"])).paper_id
        token = "review-evidence-fixture-teacher"
        with Session(db) as session, session.begin():
            teacher = User(
                username="evidence-teacher",
                display_name="测试教师",
                password_hash=dummy_hash,
                role="teacher",
                is_active=True,
            )
            session.add(teacher)
            session.flush()
            session.add(
                AuthSession(
                    user_id=teacher.user_id,
                    token_digest=token_digest(token),
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                )
            )
        teacher_cookie = {"Cookie": f"{COOKIE_NAME}={token}"}
        assert (
            client.get(
                review_url(endpoint, initial["tasks"][5]), headers=teacher_cookie
            ).status_code
            == 200
        )
        assert client.get(repetition_audio["url"], headers=teacher_cookie).status_code == 200
        assert client.get(repetition_audio["url"]).status_code == 401
        other_session = ok(
            client.post(
                "/teacher/assessment/sessions",
                headers=AUTH,
                json=create_body(db, paper_id, "other-review-session"),
            )
        )["session_id"]
        assert (
            client.get(
                repetition_audio["url"].replace(initial["session_id"], other_session), headers=AUTH
            ).status_code
            == 404
        )
        with Session(db) as session:
            old_recording_id = session.get(Submission, old_submission).inputs["recording_id"]
            old_raw_ids = session.scalars(
                select(RawEvaluation.evaluation_id).where(
                    RawEvaluation.submission_id == old_submission
                )
            ).all()
            recording = session.get(Recording, UUID(turns[1]["recording"]["recording_id"]))
            file = RecordingStore().path(recording.storage_ref, recording.sha256)
        assert old_raw_ids and ise["evaluation_id"] not in {str(raw) for raw in old_raw_ids}
        old_url = repetition_audio["url"].replace(
            repetition_audio["recording_id"], old_recording_id
        )
        assert client.get(old_url, headers=AUTH).status_code == 404
        url = turns[1]["recording"]["url"]
        data = file.read_bytes()
        file.write_bytes(b"bad audio bytes")
        try:
            assert client.get(url, headers=AUTH).status_code == 404
            assert (
                client.get(
                    review_url(endpoint, initial["tasks"][8]) + "/recording", headers=AUTH
                ).status_code
                == 404
            )
            file.unlink()
            response = client.get(url, headers=AUTH)
            assert response.status_code == 404 and str(file) not in response.text
            assert (
                ok(client.get(review_url(endpoint, initial["tasks"][8]), headers=AUTH)) == dialogue
            )
        finally:
            file.write_bytes(data)


@pytest.mark.parametrize("grade", ["小班", "中班", "大班"])
def test_trial_2026_complete_assessment(db, bank, client, providers, monkeypatch, grade, tmp_path):
    if grade == "大班":
        monkeypatch.setenv("TRIAL_2026_SPEAKING_TEXT_MODEL", "deepseek-flash")
    monkeypatch.setenv("VNEXT_RESULT_EXPORT_BASE_URL", BASE_URL)
    images = review_fixture_images(db, tmp_path, monkeypatch)
    paper, version = make_draft(db, bank, grade, dialogue_rounds=2, review_images=images)
    published = ok(
        client.post(
            f"/teacher/papers/{paper}/publish", headers=AUTH, json={"expected_version": version}
        )
    )
    assert published["scoring_plugin_id"] == "trial_2026"
    assert published["scoring_plugin_version"] == "1.0.0"
    prepare_audio(db, paper, AudioStore(), DashScopeSynthesizer())
    fixed_tts = len(providers.tts)
    assert fixed_tts > 0
    interaction = build_worker(db)

    if grade == "小班":
        # Publication has already frozen the word target and all ASR parameters.
        write(
            db,
            bank,
            replace(CONTENT, prompt_text="新版题干", reference_answer="C"),
            code=f"{paper}-0",
        )
        write(db, bank, replace(CONTENT, reference_answer="新版本不会被读出"), code=f"{paper}-5")
        with Session(db) as session, session.begin():
            save(
                session,
                provider="dashscope",
                model="qwen-plus",
                region="cn-beijing",
                workspace="runtime-space",
                api_key="fixture-runtime-key",
            )
    monkeypatch.setenv("DASHSCOPE_WORKSPACE", "new-deployment")
    monkeypatch.setenv(
        "TRIAL_2026_SPEAKING_TEXT_MODEL", "qwen-plus" if grade == "大班" else "deepseek-flash"
    )
    create = create_body(db, paper)
    if grade == "中班":
        create["review_policy"]["task_type_ratios"] = {"repetition": 1, "speaking": 1}
    sid = ok(client.post("/teacher/assessment/sessions", headers=AUTH, json=create))["session_id"]
    endpoint = f"/teacher/sessions/{sid}"
    root = f"/assessment/sessions/{sid}"
    headers = access(issue(client, sid))
    flow = {
        "root": root,
        "headers": headers,
        "tasks": ok(client.get(root, headers=headers))["tasks"],
    }
    submitted = []
    for index, choice in enumerate("ABABA"):
        attempt = recording_http.deliver(client, flow, index, replay=2 if index == 0 else 0)
        out = ok(
            client.post(
                recording_http.base(flow, index) + "/submissions/instruction",
                headers=headers,
                json={
                    "attempt_id": attempt,
                    "submit_request_id": "choice",
                    "selected_choice_id": choice,
                },
            )
        )
        submitted.append(UUID(out["submission_id"]))
    with Session(db) as session:
        assert list(session.scalars(select(EvaluationIntent))) == []
    assert not providers.http and not providers.ise

    old_submission = None
    if grade == "小班":
        old_attempt, old_submission = submit_recording(client, flow, 5, "repetition", 0)

        def redo_during_request():
            ok(
                client.post(
                    recording_http.base(flow, 5) + "/redo",
                    headers=headers,
                    json={
                        "redo_request_id": "replace-recording",
                        "expected_attempt_id": old_attempt,
                    },
                )
            )

        providers.late = redo_during_request
        assert build_evaluation_worker(db).run_once()
        assert providers.late is None
    for index, replays in enumerate((2, 1, 0), 5):
        _, submission = submit_recording(client, flow, index, "repetition", replays)
        submitted.append(submission)
    submitted.append(dialogue(client, flow, 8, interaction))
    if grade == "小班":
        _, submission = submit_recording(client, flow, 9, "qa", 0)
    else:
        submission = speaking(client, flow, 9, interaction)
    submitted.append(submission)

    task_calls, paper_calls = [], []
    actual_task, actual_paper = PLUGIN.score_task, PLUGIN.score_paper

    def score_task(context, raw, facts):
        task_calls.append(context["paper_entry_id"])
        return actual_task(context, raw, facts)

    def score_paper(context, scores):
        paper_calls.append(len(scores))
        return actual_paper(context, scores)

    monkeypatch.setattr(PLUGIN, "score_task", score_task)
    monkeypatch.setattr(PLUGIN, "score_paper", score_paper)
    assert client.get(review_url(endpoint, flow["tasks"][0]), headers=AUTH).status_code == 404
    ok(client.post(root + "/close", headers=headers, json={"close_request_id": "final-input"}))
    state = ok(client.get(root, headers=headers))
    assert state["status"] == "INPUT_CLOSED" and all(
        row["submission_exists"] for row in state["tasks"]
    )
    response = client.post(
        recording_http.base(flow, 0) + "/redo",
        headers=headers,
        json={"redo_request_id": "closed", "expected_attempt_id": state["tasks"][0]["attempt_id"]},
    )
    assert response.status_code == 409
    assert not settlement_once(db)
    assert not ok(client.get(root, headers=headers))["final_result_available"]
    assert not ok(client.get(endpoint + "/result", headers=AUTH))["ready"]
    assert client.get(endpoint + "/scoring", headers=headers).status_code == 401
    if grade == "小班":
        waiting = ok(client.get(review_url(endpoint, flow["tasks"][9]), headers=AUTH))
        assert waiting["answer"]["transcript"] is None and waiting["automatic_score"] is None
    else:
        waiting = ok(client.get(review_url(endpoint, flow["tasks"][9]), headers=AUTH))
        assert [part["transcript"]["source"] for part in waiting["answer"]["segments"]] == [
            "PROCESS_ASR",
            "PROCESS_ASR",
        ]

    if grade == "中班":
        assert_pending_workbook(client, sid)
    providers.formal = True
    worker = build_evaluation_worker(db)
    if grade == "小班":
        providers.fail_asr = True
        drain(worker)
        with Session(db) as session, session.begin():
            qa_jobs = {
                job.requirement["source"]: job
                for job in session.scalars(
                    select(EvaluationJob).where(EvaluationJob.submission_id == submission)
                )
            }
            failed = qa_jobs["dashscope-qwen3-asr"]
            assert failed.status == "FAILED"
            assert qa_jobs["local-qa-acoustic"].status == "READY"
            assert qa_jobs["qa-text-evaluation"].status == "WAITING"
            failed_raw = session.scalars(
                select(RawEvaluation).where(RawEvaluation.job_id == failed.job_id)
            ).one()
            assert failed_raw.payload is None
            assert not any(kind == "qa-text" for kind, _, _ in providers.http)
            failed_fingerprint = failed_raw.input_fingerprint
            failed_job = failed.job_id
        assert not settlement_once(db)
        assert not ok(client.get(endpoint + "/result", headers=AUTH))["ready"]
        with Session(db) as session, session.begin():
            assert (
                session.scalar(
                    select(AutomaticTaskScore).where(AutomaticTaskScore.submission_id == submission)
                )
                is None
            )
            authorize_retry(session, failed_job)
        worker = build_evaluation_worker(db)

    drain(worker)
    with Session(db) as session:
        assert_jobs(session, submitted, flow, grade, old_submission)
        if grade == "小班":
            retried = session.get(EvaluationJob, failed_job)
            assert (retried.attempts, retried.input_fingerprint) == (2, failed_fingerprint)
    assert Counter(providers.ise) == Counter(
        [("小 猫", "read_word")] * (2 if old_submission else 1)
        + [("我们一起读故事", "read_sentence"), ("西瓜", "read_word")]
    )
    counts = Counter((kind, vendor) for kind, vendor, _ in providers.http)
    expected_calls = {
        ("process-asr", "dashscope"): 2 if grade == "小班" else 4,
        ("formal-asr", "dashscope"): 2,
        ("followup", "dashscope" if grade == "小班" else "deepseek"): 1,
        ("dialogue-text", "dashscope" if grade == "小班" else "deepseek"): 1,
    }
    if grade == "小班":
        expected_calls["qa-text", "dashscope"] = 1
    else:
        expected_calls["guidance", "dashscope"] = 1
        expected_calls["speaking-text", "deepseek" if grade == "大班" else "dashscope"] = 1
    assert counts == expected_calls
    assert all(
        data["fixture_host"].startswith("offline-space.")
        for kind, _, data in providers.http
        if kind == "formal-asr"
    )
    assert len(providers.tts) - fixed_tts == (1 if grade == "小班" else 2)
    external_counts = (len(providers.http), len(providers.ise), len(providers.tts))
    assert not build_evaluation_worker(db).run_once()

    assert settlement_once(db) is (grade != "中班")
    initial = ok(client.get(endpoint + "/scoring", headers=AUTH))
    auto_total, adopted_total, level = EXPECTED[grade]
    assert initial["automatic_paper_score"]["result"]["value"]["total_score"] == auto_total
    expected_scores = [4.75, 0, 5, 0, 5, 3.75, 3.2, 0, 3, 3.8 if grade == "小班" else 3.75]
    assert [
        row["automatic_score"]["result"]["value"]["score"] for row in initial["tasks"]
    ] == expected_scores
    for row in initial["tasks"]:
        value = row["automatic_score"]["result"]["value"]
        if row["task_type"] == "dialogue":
            assert value["dimensions"]["speech_clarity_fluency_score"] == 0.75
            assert value["replay_deduction"]["applied_deduction"] == 0.5
        if row["task_type"] == "speaking":
            assert value["dimensions"]["speech_clarity_fluency_score"] == 1
            assert value["support"]["applied_deduction"] == 0.25
    with Session(db) as session:
        initial_evidence = stored_evidence(session)
    assert_review_materials(db, client, endpoint, initial, headers, old_submission)
    if grade == "中班":
        assert_pending_workbook(client, sid, source="正式 ASR")
        assert not ok(client.get(endpoint + "/result", headers=AUTH))["ready"]
        assert not ok(client.get(root, headers=headers))["final_result_available"]
        selected = [row for row in initial["tasks"] if row["review_status"] == "PENDING"]
        assert [row["task_type"] for row in selected] == ["repetition"] * 3 + ["speaking"]
        assert [row["review_reason"] for row in selected] == ["SAMPLED"] * 3 + [
            "SAMPLED+MODEL_RECOMMENDED"
        ]
        for revision, row in enumerate(selected[:-1]):
            # Operation identity is scoped to this manifest, so each confirmation is unique.
            reply = teacher_decision(
                client, endpoint, row, revision, "CONFIRM", operation_id=f"confirm-{revision}"
            )
            assert not reply["final_result_created"]
        reply = teacher_decision(client, endpoint, selected[-1], 3, "OVERRIDE", override_value=4.5)
        assert reply["final_result_created"]
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.lstrip().split(None, 1)[0].upper())

    event.listen(db, "before_cursor_execute", capture)
    try:
        final_response = client.get(endpoint + "/result", headers=AUTH)
        page = ok(
            client.get("/teacher/sessions", params={"assessment_grade_level": grade}, headers=AUTH)
        )
    finally:
        event.remove(db, "before_cursor_execute", capture)
    assert set(statements) == {"SET", "SELECT"} and statements.count("SELECT") <= 10
    assert final_response.headers["cache-control"] == "no-store"
    final = ok(final_response)
    assert final["ready"] and final["status"] == "COMPLETED"
    result = final["paper_score"]["result"]["value"]
    assert final["paper_name"] == published["name"]
    assert final["assessment_grade_level"] == grade
    assert final["assessment_grade_levels"] == [grade]
    assert final["participant"]["participant_id"] == create["participant_id"]
    assert final["automatic_total_score"] == auto_total
    assert final["final_total_score"] == result["total_score"]
    assert final["final_total_score_percent"] == result["total_score_percent"]
    assert final["final_level"] == result["level"]
    stored_type_scores = {
        part["task_type"]: part["score"] for part in result["task_type_summaries"]
    }
    assert len(final["task_type_scores"]) == 5
    assert final["task_type_scores"] == {
        kind: stored_type_scores.get(kind)
        for kind in ("instruction", "repetition", "qa", "dialogue", "speaking")
    }
    session_row = next(item for item in page["items"] if item["session_id"] == sid)
    assert session_row == {key: final[key] for key in session_row}
    statistics = ok(
        client.get(
            "/teacher/sessions/statistics",
            params={"assessment_grade_level": grade},
            headers=AUTH,
        )
    )
    assert statistics["overview"]["finalized_session_count"] == 1
    assert statistics["overview"]["finalized_participant_count"] == 1
    (group,) = statistics["groups"]
    assert group["assessment_grade_level"] == grade
    assert (group["plugin_id"], group["plugin_version"]) == ("trial_2026", "1.0.0")
    assert group["final_total_score"] == {"mean": adopted_total, "sample_count": 1}
    assert group["final_total_score_percent"] == {
        "mean": result["total_score_percent"],
        "sample_count": 1,
    }
    assert group["level_counts"][level] == 1 and sum(group["level_counts"].values()) == 1
    assert group["task_type_scores"] == {
        kind: {"mean": value, "sample_count": int(value is not None)}
        for kind, value in final["task_type_scores"].items()
    }
    assert [UUID(row["submission_id"]) for row in final["tasks"]] == submitted
    assert [row["position"] for row in final["tasks"]] == list(range(1, 11))
    first = final["tasks"][0]
    evidence = ok(client.get(review_url(endpoint, flow["tasks"][0]), headers=AUTH))
    assert first["task_code"] == f"{paper}-0"
    assert first["task_revision_id"] == evidence["task_revision_id"]
    assert first["content"]["prompt_text"] == evidence["prompt_text"]
    assert first["content"]["images"] == evidence["images"]
    assert first["adoption"] == "AUTO" and first["review_decision"] is None
    assert first["adopted_score"] == expected_scores[0]
    assert final["tasks"][5]["content"]["reference_text"] == "小 猫"
    assert (result["total_score"], result["total_score_percent"], result["level"]) == (
        adopted_total,
        round(adopted_total * 20, 2),
        level,
    )
    assert [(row["task_type"], row["score"]) for row in result["task_type_summaries"]][:2] == [
        ("instruction", 2.95),
        ("repetition", 2.085),
    ]
    if grade == "中班":
        assert final["tasks"][-1]["effective_score"]["value"] == {"score": 4.5}
        assert final["tasks"][-1]["automatic_score"]["result"]["value"]["score"] == 3.75
        assert final["tasks"][5]["effective_score"]["value"]["score"] == 3.75
        override = final["tasks"][-1]
        assert override["adoption"] == "OVERRIDE" and override["adopted_score"] == 4.5
        assert (
            override["automatic_dimensions"]
            == override["automatic_score"]["result"]["value"]["dimensions"]
        )
        assert override["review_decision"]["decision_id"] == override["review_decision_id"]
        assert override["review_decision"]["revision"] == 4
        confirm = final["tasks"][5]
        assert confirm["adoption"] == "CONFIRM" and confirm["adopted_score"] == 3.75
        assert confirm["review_decision"]["revision"] == 1
    assert len(task_calls) == len(set(task_calls)) == 10
    assert paper_calls == [10] * (5 if grade == "中班" else 1)
    complete_repetition_url = assert_final_workbook(db, client, final, headers, grade=grade)
    rep_evidence = ok(client.get(review_url(endpoint, flow["tasks"][5]), headers=AUTH))
    original = client.get(rep_evidence["answer"]["recording"]["url"], headers=AUTH)
    assert client.get(complete_repetition_url, headers=AUTH).content == original.content
    assert not any(
        secret in str(final)
        for secret in ("input_refs", "reference_answer", "system_prompt", "合成语音的转写")
    )
    assert not build_evaluation_worker(db).run_once()
    assert not settlement_once(db)
    assert ok(client.get(endpoint + "/result", headers=AUTH)) == final
    assert (len(providers.http), len(providers.ise), len(providers.tts)) == external_counts
    assert len(task_calls) == 10 and len(paper_calls) == (5 if grade == "中班" else 1)
    with Session(db) as session:
        assert stored_evidence(session) == initial_evidence
        assert str(session.scalars(select(FinalScoreResult)).one().result_id) == final["result_id"]
    print(
        grade,
        len(submitted),
        8,
        auto_total,
        result["total_score"],
        final["status"],
        dict(counts),
        "ISE",
        len(providers.ise),
        "TTS",
        len(providers.tts),
    )
