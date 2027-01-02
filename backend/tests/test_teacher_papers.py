"""Paper management through the formal teacher routes and PostgreSQL."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from auth_helpers import AUTH
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session
from test_assessment_http import create_body, issue
from test_fixed_audio import Synth, wav
from test_publication import TestPlugin, registry
from test_taskbank import CONTENT, write
from test_taskbank_import import commit, picture, xlsx

from app.api.teacher_api import get_audio_store
from app.api.teacher_auth import COOKIE_NAME, csrf_token, dummy_hash, token_digest
from app.api.teacher_review import get_scoring_registry
from app.auth.models import AuthSession, User
from app.main import app
from app.media.dashscope_tts import DashScopeSynthesizer
from app.media.fixed_audio import AudioStore, FixedAudio
from app.media.tts_worker import run_once
from app.papers.paper import EvaluationPlan, Paper
from app.scoring.registry import Registry

pytest_plugins = ("test_teacher_api",)

PAPERS = "/teacher/papers"
PLUGINS = "/teacher/scoring/plugins"
SESSIONS = "/teacher/assessment/sessions"
PLUGIN = {"plugin_id": "test-only", "implementation_version": "1"}
AUDIO_CONFIG = {
    "provider": "dashscope",
    "model": "test-model",
    "voice": "test-voice",
    "version": "cosyvoice-sdk-v2",
    "speed": 1.0,
    "format": "wav",
    "sample_rate": 16000,
}


@pytest.fixture
def api(client, monkeypatch, tmp_path):
    monkeypatch.setenv("FIXED_AUDIO_CONFIG_JSON", json.dumps(AUDIO_CONFIG))
    monkeypatch.setenv("VNEXT_AUTH_ALLOWED_ORIGINS", "http://teacher.test")
    store = AudioStore(tmp_path / "audio")
    app.dependency_overrides[get_audio_store] = lambda: store
    monkeypatch.setattr(
        DashScopeSynthesizer,
        "synthesize",
        lambda *args: pytest.fail("HTTP publication must never call the TTS provider"),
    )
    yield client, store


def request(client, method, url, status=200, **kwargs):
    response = client.request(method, url, headers=AUTH, **kwargs)
    assert response.status_code == status, response.text
    return response.json()


def draft(client, bank):
    paper = request(client, "POST", PAPERS, 201, json={"bank_id": str(bank), "name": "测试卷"})
    assert (paper["status"], paper["edit_version"], paper["entries"]) == ("DRAFT", 0, [])
    return f"{PAPERS}/{paper['paper_id']}", paper


def entry(client, url, task_id, version, position=1, status=201):
    return request(
        client,
        "POST",
        f"{url}/entries",
        status,
        json={"task_id": str(task_id), "expected_version": version, "position": position},
    )


def choose(client, url, version, status=200, **fields):
    return request(
        client,
        "PUT",
        f"{url}/scoring-plugin",
        status,
        json={"expected_version": version, **PLUGIN, **fields},
    )


def publish(client, url, version, status=200):
    return request(client, "POST", f"{url}/publish", status, json={"expected_version": version})


def test_teacher_and_admin_authorization(api, db, bank):
    client, _ = api
    paper_id = uuid4()
    url = f"{PAPERS}/{paper_id}"
    for method, path in [
        ("GET", PAPERS),
        ("GET", url),
        ("POST", PAPERS),
        ("PUT", url),
        ("POST", url + "/entries"),
        ("PUT", url + "/entries/order"),
        ("PUT", url + f"/entries/{uuid4()}"),
        ("DELETE", url + f"/entries/{uuid4()}"),
        ("POST", url + "/copy"),
        ("GET", PLUGINS),
        ("PUT", url + "/scoring-plugin"),
        ("GET", url + "/publication-preflight"),
        ("POST", url + "/publish"),
    ]:
        assert client.request(method, path).status_code == 401

    token = "test-paper-teacher-cookie"
    with Session(db) as session, session.begin():
        user = User(
            username="paper-teacher",
            display_name="测试教师",
            password_hash=dummy_hash,
            role="teacher",
            is_active=True,
        )
        session.add(user)
        session.flush()
        session.add(
            AuthSession(
                user_id=user.user_id,
                token_digest=token_digest(token),
                expires_at=datetime.now(UTC) + timedelta(days=1),
            )
        )
    body = {"bank_id": str(bank), "name": "教师草稿"}
    cookie = {"Cookie": f"{COOKIE_NAME}={token}"}
    assert client.post(PAPERS, headers=cookie, json=body).status_code == 403
    assert (
        client.post(
            "/auth/login",
            headers={"Origin": "http://other.test"},
            json={"username": "paper-teacher", "password": "test-only"},
        ).status_code
        == 403
    )
    created = client.post(PAPERS, json=body, headers={**cookie, "X-CSRF-Token": csrf_token(token)})
    assert created.status_code == 201
    assert request(client, "GET", PAPERS)[0]["paper_id"] == created.json()["paper_id"]


def test_draft_metadata_entries_and_version_conflicts(api, db, bank):
    client, _ = api
    request(client, "POST", PAPERS, 404, json={"bank_id": str(uuid4()), "name": "缺少题库"})
    request(client, "GET", f"{PAPERS}/{uuid4()}", 404)
    url, paper = draft(client, bank)
    edited = request(
        client, "PUT", url, json={"name": "新名称", "description": "新说明", "expected_version": 0}
    )
    assert (edited["name"], edited["description"], edited["edit_version"]) == (
        "新名称",
        "新说明",
        1,
    )
    assert edited["bank_id"] == str(bank) and edited["paper_id"] == paper["paper_id"]
    request(
        client,
        "PUT",
        url,
        409,
        json={"name": "过期修改", "description": None, "expected_version": 0},
    )
    first = write(db, bank)
    latest = write(db, bank, replace(CONTENT, prompt_text="较新修订"))
    second = write(db, bank, code="0002")
    other_bank = request(client, "POST", "/teacher/banks", 201, json={"name": "另一个题库"})
    other = write(db, UUID(other_bank["bank_id"]))

    entry(client, url, other.task_id, 1, status=422)
    with_a = entry(client, url, first.task_id, 1)
    a = with_a["entries"][0]
    assert a["task_revision_id"] == str(latest.task_revision_id)
    assert a["version"] == 2 and a["prompt_text"] == "较新修订"
    entry(client, url, second.task_id, 2, status=409)
    with_b = entry(client, url, second.task_id, 2, position=2)
    b = with_b["entries"][1]
    a_id, b_id = a["paper_entry_id"], b["paper_entry_id"]

    other_url, _ = draft(client, bank)
    request(client, "DELETE", f"{other_url}/entries/{a_id}", 404, params={"expected_version": 0})
    request(
        client,
        "PUT",
        f"{url}/entries/order",
        422,
        json={"expected_version": 3, "entry_ids": [b_id, b_id]},
    )
    ordered = request(
        client,
        "PUT",
        f"{url}/entries/order",
        json={"expected_version": 3, "entry_ids": [b_id, a_id]},
    )
    assert [row["paper_entry_id"] for row in ordered["entries"]] == [b_id, a_id]
    replaced = request(
        client,
        "PUT",
        f"{url}/entries/{a_id}",
        json={"expected_version": 4, "task_id": str(second.task_id)},
    )
    assert replaced["entries"][1]["task_revision_id"] == str(second.task_revision_id)
    removed = request(client, "DELETE", f"{url}/entries/{b_id}", params={"expected_version": 5})
    assert removed["entry_count"] == 1 and removed["entries"][0]["paper_entry_id"] == a_id
    assert request(client, "GET", url) == removed
    summary = next(
        row for row in request(client, "GET", PAPERS) if row["paper_id"] == paper["paper_id"]
    )
    assert summary == {key: value for key, value in removed.items() if key != "entries"}


def test_empty_registry_and_incompatible_plugin_preflight(api, db, bank):
    client, _ = api
    app.dependency_overrides[get_scoring_registry] = lambda: Registry()
    url, _ = draft(client, bank)
    task = write(db, bank)
    entry(client, url, task.task_id, 0)
    assert request(client, "GET", PLUGINS) == []
    choose(client, url, 1, status=422)
    preflight = request(client, "GET", f"{url}/publication-preflight")
    assert not preflight["valid"] and preflight["edit_version"] == 1
    assert preflight["scoring_plugin_id"] is None and preflight["blockers"]
    assert publish(client, url, 1, status=409)["detail"] == preflight

    plugin = TestPlugin()
    plugin.evaluation_requirements = {"dialogue": ()}
    app.dependency_overrides[get_scoring_registry] = lambda: registry(plugin)
    choose(client, url, 1)
    preflight = request(client, "GET", f"{url}/publication-preflight")
    assert not preflight["valid"] and not preflight["blockers"]
    assert preflight["entries"][0]["blockers"] == ["Plugin does not declare this task type"]
    assert publish(client, url, 2, status=409)["detail"] == preflight
    with Session(db) as session:
        assert session.scalars(select(EvaluationPlan)).all() == []
        assert session.scalars(select(FixedAudio)).all() == []


def test_copy_reads_original_revision_images_and_frozen_contract(
    api, db, bank, tmp_path, monkeypatch
):
    client, _ = api
    plugin = TestPlugin()
    plugin.evaluation_requirements["instruction"] = ()
    app.dependency_overrides[get_scoring_registry] = lambda: registry(plugin)
    first = commit(db, tmp_path, bank, xlsx(), "paper-red")["items"][0]
    second = write(db, bank, code="0002")
    url, _ = draft(client, bank)
    entry(client, url, first["task_id"], 0)
    entry(client, url, second.task_id, 1, position=2)
    choose(client, url, 2)
    original = publish(client, url, 3)
    plugin.evaluation_requirements["qa"] = ()
    latest = commit(db, tmp_path, bank, xlsx(prompt="新题干", color="purple"), "paper-purple")[
        "items"
    ][0]
    plugin.selectable = False
    assert request(client, "GET", PLUGINS) == []
    copied = request(client, "POST", url + "/copy", 201)
    copied_url = f"{PAPERS}/{copied['paper_id']}"
    assert copied["paper_id"] != original["paper_id"]
    assert (copied["status"], copied["edit_version"], copied["scoring_plugin_version"]) == (
        "DRAFT",
        0,
        "1",
    )
    assert copied["scoring_plugin_id"] == PLUGIN["plugin_id"]
    assert [row["task_revision_id"] for row in copied["entries"]] == [
        row["task_revision_id"] for row in original["entries"]
    ]
    copied_entry = copied["entries"][0]
    old = original["entries"][0]
    assert copied_entry["paper_entry_id"] != old["paper_entry_id"]
    revision = request(client, "GET", copied_entry["revision_url"])
    assert revision["prompt_text"] == copied_entry["prompt_text"] == "题目A"
    image = client.get(revision["images"]["option_A"]["url"], headers=AUTH)
    assert image.status_code == 200 and image.content == picture("red")
    with Session(db) as session:
        original_plan = session.get(EvaluationPlan, UUID(original["entries"][1]["paper_entry_id"]))
        copied_plan = session.get(EvaluationPlan, UUID(copied["entries"][1]["paper_entry_id"]))
        assert original_plan.requirements[0]["source"] == "fake-llm"
        assert (copied_plan.plugin_id, copied_plan.plugin_version, copied_plan.requirements) == (
            original_plan.plugin_id,
            original_plan.plugin_version,
            original_plan.requirements,
        )

    # The untouched copy can publish with its inherited settings and retired plugin version.
    monkeypatch.setenv("FIXED_AUDIO_CONFIG_JSON", "")
    assert request(client, "GET", f"{copied_url}/publication-preflight")["valid"]
    publish(client, copied_url, 0)

    editable = request(client, "POST", url + "/copy", 201)
    replaced = request(
        client,
        "PUT",
        f"{PAPERS}/{editable['paper_id']}/entries/{editable['entries'][0]['paper_entry_id']}",
        json={"expected_version": 0, "task_id": first["task_id"]},
    )
    assert replaced["entries"][0]["task_revision_id"] == latest["revision_id"]
    assert request(client, "GET", url) == original


def test_publish_preflight_rollback_concurrency_and_session(api, db, bank, monkeypatch):
    client, store = api
    app.dependency_overrides[get_scoring_registry] = registry
    url, paper = draft(client, bank)
    task = write(
        db,
        bank,
        replace(
            CONTENT,
            guide_text="固定引导",
            reference_answer="不朗读的参考",
            scoring_instruction="内部评分素材",
        ),
    )
    entry(client, url, task.task_id, 0)
    assert request(client, "GET", PLUGINS) == [{**PLUGIN, "display_name": "test"}]
    choose(client, url, 1, status=422, evaluation_plan=[])
    choose(client, url, 1)
    preflight = request(client, "GET", f"{url}/publication-preflight")
    assert preflight["valid"] and preflight["edit_version"] == 2
    assert preflight["scoring_plugin_version"] == "1"
    assert set(preflight["entries"][0]["fixed_audio_roles"]) == {"guide", "prompt"}
    assert set(preflight["entries"][0]["new_audio_roles"]) == {"guide", "prompt"}
    assert "内部评分素材" not in str(preflight) and "不朗读的参考" not in str(preflight)
    assert request(client, "GET", url)["edit_version"] == 2
    with Session(db) as session:
        assert session.scalars(select(EvaluationPlan)).all() == []
        assert session.scalars(select(FixedAudio)).all() == []

    monkeypatch.setenv("FIXED_AUDIO_CONFIG_JSON", json.dumps({**AUDIO_CONFIG, "format": "mp3"}))
    assert not request(client, "GET", f"{url}/publication-preflight")["valid"]
    publish(client, url, 2, status=503)
    monkeypatch.setenv("FIXED_AUDIO_CONFIG_JSON", json.dumps(AUDIO_CONFIG))

    def fail_after_write(mapper, connection, target):
        if target.status == "PUBLISHED":
            assert connection.scalar(select(func.count()).select_from(EvaluationPlan)) == 1
            assert connection.scalar(select(func.count()).select_from(FixedAudio)) == 2
            raise RuntimeError("simulated failure after publication writes")

    event.listen(Paper, "after_update", fail_after_write)
    try:
        with TestClient(app, raise_server_exceptions=False) as failing_client:
            assert (
                failing_client.post(
                    f"{url}/publish", headers=AUTH, json={"expected_version": 2}
                ).status_code
                == 500
            )
    finally:
        event.remove(Paper, "after_update", fail_after_write)
    with Session(db) as session:
        assert session.scalars(select(EvaluationPlan)).all() == []
        assert session.scalars(select(FixedAudio)).all() == []
        draft_paper = session.get(Paper, UUID(paper["paper_id"]))
        assert (draft_paper.status, draft_paper.edit_version) == ("DRAFT", 2)

    rendezvous = Barrier(2)

    def submit_publication():
        rendezvous.wait(timeout=10)
        return client.post(f"{url}/publish", headers=AUTH, json={"expected_version": 2})

    with ThreadPoolExecutor(2) as executor:
        responses = list(executor.map(lambda _: submit_publication(), range(2)))
    assert sorted(response.status_code for response in responses) == [200, 409]
    published = request(client, "GET", url)
    assert (published["status"], published["edit_version"]) == ("PUBLISHED", 3)
    request(
        client,
        "PUT",
        url,
        409,
        json={"name": "试图修改发布卷", "description": None, "expected_version": 3},
    )
    publish(client, url, 3, status=409)
    with Session(db) as session:
        assert len(session.scalars(select(EvaluationPlan)).all()) == 1
        rows = session.scalars(select(FixedAudio)).all()
        assert {row.role: row.source_text for row in rows} == {
            "guide": "固定引导",
            "prompt": CONTENT.prompt_text,
        }
        assert all(row.config == AUDIO_CONFIG and row.status == "PENDING" for row in rows)

    create_session = create_body(db, paper["paper_id"], "paper-api-session")
    request(client, "POST", SESSIONS, 409, json=create_session)
    request(client, "POST", f"{url}/audio/prepare", 202)
    assert not request(client, "GET", f"{url}/audio")["ready"]

    synth = Synth()
    outcome = run_once(db, store, synth, UUID(paper["paper_id"]))
    assert len(outcome) == 2 and set(outcome.values()) == {"ready"}
    assert {source for source, _ in synth.calls} == {"固定引导", CONTENT.prompt_text}
    assert all(config == AUDIO_CONFIG for _, config in synth.calls)
    audio = request(client, "GET", f"{url}/audio")
    assert audio["ready"]
    prompt = next(item for item in audio["items"] if item["role"] == "prompt")
    assert client.get(f"{url}/audio/{prompt['audio_id']}/content", headers=AUTH).content == wav()
    session = request(client, "POST", SESSIONS, json=create_session)
    assert session["paper_id"] == paper["paper_id"] and session["status"] == "IN_PROGRESS"
    token = issue(client, session["session_id"])
    assert client.get(url, headers={"Authorization": f"Bearer {token}"}).status_code == 401
