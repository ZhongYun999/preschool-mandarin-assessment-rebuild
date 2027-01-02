"""Teacher result exports and item playback using synthetic fixtures."""

import os
import wave
from hashlib import sha256
from io import BytesIO
from struct import unpack
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from openpyxl import load_workbook
from sqlalchemy import event
from sqlalchemy.orm import Session
from test_assessment_http import access, create_body, issue
from test_teacher_api import AUTH

from app.media.audio_inspection import AudioError, AudioTools
from app.media.fixed_audio import AudioStore
from app.media.recording_merge import merge_recordings
from app.media.recording_store import RecordingStore
from app.sessions.assessment_session import TEACHER_MANAGEMENT_SCOPE, create_session

pytest_plugins = ("test_assessment_http",)

EXPORT = "/teacher/sessions/export.xlsx"
BASE_URL = "https://assessment.example"


def _rows(sheet):
    headers = [cell.value for cell in sheet[1]]
    return [dict(zip(headers, row, strict=True)) for row in list(sheet.rows)[1:]]


def _export(client, selection):
    response = client.post(EXPORT, json=selection, headers=AUTH)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert (
        response.headers["content-type"]
        == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    book = load_workbook(BytesIO(response.content))
    assert book.sheetnames == ["成绩总表", "单题明细"]
    return book


def test_unsealed_selection_queries_and_permissions(db, client, setup_api, two_tasks, monkeypatch):
    monkeypatch.delenv("VNEXT_RESULT_EXPORT_BASE_URL", raising=False)
    paper = setup_api["paper_id"]
    body = create_body(db, paper)
    update = client.patch(
        f"/teacher/participants/{body['participant_id']}",
        headers=AUTH,
        json={"participant_code": "0001", "name": "=1+1", "grade_level": "档案学段", "age": 5},
    )
    assert update.status_code == 200
    ids = [
        client.post(
            "/teacher/assessment/sessions",
            json={**body, "create_request_id": f"export-{i}"},
            headers=AUTH,
        ).json()["session_id"]
        for i in range(2)
    ]
    legacy = str(two_tasks[0]["session_id"])
    assert client.post(EXPORT, json={"filters": {}}).status_code == 401
    assert (
        client.post(EXPORT, json={"filters": {}}, headers={"Cookie": AUTH["Cookie"]}).status_code
        == 403
    )
    assert (
        client.post(EXPORT, json={"filters": {}, "session_ids": ids}, headers=AUTH).status_code
        == 422
    )
    assert client.post(EXPORT, json={"session_ids": []}, headers=AUTH).status_code == 422
    assert (
        client.post(EXPORT, json={"session_ids": [str(uuid4())]}, headers=AUTH).status_code == 404
    )
    assert client.post(EXPORT, json={"filters": {"limit": 1}}, headers=AUTH).status_code == 422
    assert (
        client.post(EXPORT, json={"filters": {}}, headers=access(issue(client, ids[0]))).status_code
        == 401
    )
    book = _export(client, {"session_ids": [*ids, ids[0], legacy]})
    summary = _rows(book["成绩总表"])
    assert len(summary) == 3
    for row in summary:
        assert row["最终总分"].value is None and row["自动总分"].value is None
        if row["Session ID"].value == legacy:
            assert row["儿童编号"].value is None and row["姓名"].value is None
        else:
            assert row["儿童编号"].value == "0001" and row["儿童编号"].data_type == "s"
            assert row["姓名"].value == "=1+1" and row["姓名"].data_type == "s"
            assert row["当前档案学段"].value == "档案学段" and row["年龄"].data_type == "n"
    details = _rows(book["单题明细"])
    assert len(details) == 6
    assert all(
        row["题目内容"].value and row["正式采用 Submission ID"].value is None for row in details
    )
    assert all(row["完整录音链接"].hyperlink is None for row in details)
    book.close()
    book = _export(
        client,
        {"filters": {"participant_code": "0001", "paper_id": str(paper), "status": "IN_PROGRESS"}},
    )
    assert {row["Session ID"].value for row in _rows(book["成绩总表"])} == set(ids)
    assert len(_rows(book["单题明细"])) == 4
    book.close()


def assert_final_workbook(db, client, final, child_headers, *, grade):
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.strip().split(None, 1)[0].upper())

    event.listen(db, "before_cursor_execute", capture)
    try:
        with (
            patch.object(
                RecordingStore, "read", side_effect=AssertionError("Export opened a recording")
            ),
            patch(
                "app.api.teacher_review_evidence.merge_recordings",
                side_effect=AssertionError("Export merged audio"),
            ),
        ):
            book = _export(client, {"session_ids": [final["session_id"]]})
    finally:
        event.remove(db, "before_cursor_execute", capture)
    assert set(statements) == {"SET", "SELECT"}
    assert statements.count("SELECT") <= 15
    (summary,) = _rows(book["成绩总表"])
    assert summary["实际测评学段"].value == grade
    score_fields = {
        "自动总分": "automatic_total_score",
        "最终总分": "final_total_score",
        "最终百分制成绩": "final_total_score_percent",
        "评级": "final_level",
    }
    for column, field in score_fields.items():
        assert summary[column].value == final[field]
    for label, kind in (
        ("指令题", "instruction"),
        ("跟读题", "repetition"),
        ("问答题", "qa"),
        ("对话题", "dialogue"),
        ("口语表达题", "speaking"),
    ):
        assert summary[f"{label}成绩"].value == final["task_type_scores"][kind]
    rows = _rows(book["单题明细"])
    assert len(rows) == 10
    for row, task in zip(rows, final["tasks"], strict=True):
        assert row["题序"].value == task["position"]
        assert row["TaskRevision ID"].value == task["task_revision_id"]
        assert row["正式采用 Submission ID"].value == task["submission_id"]
        assert row["自动分"].value == task["automatic_score"]["result"]["value"]["score"]
        assert row["最终采用分"].value == task["adopted_score"]
        assert row["分数采用方式"].value == task["adoption"]
        if task["review_decision_id"]:
            assert task["review_decision_id"] in row["正式采用的复核决定"].value
        if task["task_type"] in ("dialogue", "speaking", "qa"):
            assert row["LLM 各维度自动评价理由"].value
            assert row["是否建议教师复核"].data_type == "b"
            assert row["ASR 转录文本"].value
        else:
            assert row["ASR 转录文本"].value is None
        assert (row["完整录音链接"].hyperlink is not None) == (task["task_type"] != "instruction")

    assert rows[0]["实际作答内容"].value == "A"
    assert "第 2 轮" in rows[8]["实际作答内容"].value
    assert "第 2 轮" in rows[8]["ASR 转录文本"].value
    if grade == "中班":
        assert rows[-1]["自动维度：语音清晰流利度"].value == 1
        assert rows[-1]["最终采用分"].value == 4.5
        assert rows[-1]["建议复核原因"].value
    if grade != "小班":
        assert rows[-1]["ASR 转录文本"].value.count("[正式 ASR]") == 2
    links = [rows[index]["完整录音链接"].hyperlink.target for index in (5, 8, 9)]
    for link in links:
        assert link.startswith(BASE_URL + "/teacher/sessions/")
        assert urlsplit(link).query == ""
    repetition, dialogue, last = [urlsplit(link).path for link in links]
    assert client.get(repetition, headers=child_headers).status_code == 401
    assert client.get(dialogue, headers=AUTH).status_code == 200
    assert (
        client.get(dialogue.replace(final["session_id"], str(uuid4())), headers=AUTH).status_code
        == 404
    )
    assert client.get(repetition, headers=AUTH).headers["cache-control"] == "no-store"
    assert client.get(last, headers=AUTH).status_code == 200
    book.close()
    return repetition


def assert_pending_workbook(client, session_id, *, source="过程 ASR"):
    book = _export(client, {"session_ids": [session_id]})
    (summary,) = _rows(book["成绩总表"])
    assert summary["场次状态"].value == "INPUT_CLOSED"
    assert summary["自动总分"].value is None and summary["最终总分"].value is None
    task = _rows(book["单题明细"])[-1]
    assert task["正式采用 Submission ID"].value
    assert task["ASR 转录文本"].value.count(f"[{source}]") == 2
    assert task["完整录音链接"].hyperlink is not None
    assert task["自动分"].value is None and task["分数采用方式"].value is None
    book.close()


def test_filtered_export_crosses_read_batches_with_stable_order(db, client, setup_api, tmp_path):
    paper = setup_api["paper_id"]
    with Session(db) as session, session.begin():
        ids = {
            str(
                create_session(
                    session,
                    paper_id=paper,
                    scope=TEACHER_MANAGEMENT_SCOPE,
                    create_request_id=f"batch-{index}",
                    review_policy={"version": "v1", "default_ratio": 0},
                    store=AudioStore(tmp_path),
                    registry=setup_api["registry"],
                ).session_id
            )
            for index in range(101)
        }

    book = _export(client, {"filters": {"paper_id": str(paper), "status": "IN_PROGRESS"}})
    rows = _rows(book["成绩总表"])
    matching = [row["Session ID"].value for row in rows if row["Session ID"].value in ids]
    assert matching == sorted(ids, reverse=True)
    assert len(_rows(book["单题明细"])) == len(rows) * 2
    book.close()
    statistics = client.get(
        "/teacher/sessions/statistics",
        headers=AUTH,
        params={"paper_id": str(paper), "status": "IN_PROGRESS", "limit": 1, "offset": 100},
    )
    assert statistics.status_code == 200
    assert statistics.json()["overview"]["session_count"] == len(rows)
    assert statistics.json()["overview"]["unlinked_session_count"] == len(rows)


def _recording(path, rate, channels, sample):
    with wave.open(str(path), "wb") as sound:
        sound.setparams((channels, 2, rate, 0, "NONE", "not compressed"))
        sound.writeframes(sample.to_bytes(2, "little", signed=True) * (rate // 10) * channels)


def test_merge_decodes_mixed_formats_and_preserves_order(tmp_path):
    first = tmp_path / "first.wav"
    second = tmp_path / "second.wav"
    flac = tmp_path / "second.flac"
    _recording(first, 16000, 1, 2000)
    _recording(second, 24000, 2, -4000)
    tools = AudioTools()
    with flac.open("wb") as output:
        assert (
            tools.run(
                [tools.ffmpeg, "-v", "error", "-i", "pipe:0", "-f", "flac", "pipe:1"],
                source=second,
                output=output,
            ).returncode
            == 0
        )
    store = RecordingStore(tmp_path / "recordings")
    sources = []
    for item in (first, flac):
        digest = sha256(item.read_bytes()).hexdigest()
        sources.append((store.commit(item, digest), digest))
    with wave.open(BytesIO(merge_recordings(store, sources))) as merged:
        assert (merged.getframerate(), merged.getnchannels(), merged.getsampwidth()) == (
            48000,
            2,
            2,
        )
        assert merged.getnframes() == 9600
        merged.setpos(2200)
        assert min(unpack("<200h", merged.readframes(100))) > 500
        merged.setpos(7000)
        assert max(unpack("<200h", merged.readframes(100))) < -2000


@pytest.mark.parametrize(
    ("parts", "budget", "expected_limits"),
    [
        (1, 8192, [8192]),
        (3, 27392, [27392, 8192]),
        (1, 19200, [19200]),
    ],
    ids=["single-part-over-limit", "cumulative-over-limit", "exact-limit"],
)
def test_merge_rejects_decode_capacity_limit(tmp_path, parts, budget, expected_limits):
    source = tmp_path / "source.wav"
    _recording(source, 48000, 2, 1000)
    digest = sha256(source.read_bytes()).hexdigest()
    store = RecordingStore(tmp_path / "recordings")
    ref = store.commit(source, digest)
    decoded = []

    class ObservedTools(AudioTools):
        def run(self, command, *, source, output):
            result = super().run(command, source=source, output=output)
            decoded.append(
                (int(command[command.index("-fs") + 1]), os.fstat(output.fileno()).st_size)
            )
            return result

    with (
        patch(
            "app.media.recording_merge.AudioTools",
            return_value=ObservedTools(max_decoded_bytes=budget),
        ),
        pytest.raises(AudioError, match="AUDIO_RESOURCE_LIMIT") as error,
    ):
        merge_recordings(store, [(ref, digest)] * parts)
    assert error.value.code == "AUDIO_RESOURCE_LIMIT"
    assert [limit for limit, _ in decoded] == expected_limits
    _, last_size = decoded[-1]
    if budget == 19200:
        assert last_size == budget
    else:
        assert 8192 <= last_size < 19200
