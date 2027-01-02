"""Participant XLSX endpoints with real PostgreSQL and synthetic profiles."""

from io import BytesIO

import pytest
from openpyxl import Workbook, load_workbook
from sqlalchemy import delete, event, func, select
from sqlalchemy.orm import Session
from test_teacher_api import AUTH

from app.auth.models import User
from app.participants.models import Participant
from app.sessions.assessment_session import AssessmentSession

pytest_plugins = ("test_teacher_api",)

ROOT = "/teacher/participants"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
HEADERS = ("儿童编号", "姓名", "学段", "幼儿园", "班级", "年龄", "性别", "备注")


def _bytes(book):
    output = BytesIO()
    book.save(output)
    book.close()
    return output.getvalue()


def _workbook(rows=(), *, header=HEADERS, second_sheet=False):
    book = Workbook()
    book.active.append(header)
    for row in rows:
        book.active.append(row)
    if second_sheet:
        book.create_sheet("额外工作表")
    return _bytes(book)


def _upload(client, data, headers=AUTH):
    return client.post(
        ROOT + "/import.xlsx", headers=headers, files={"file": ("input.xlsx", data, XLSX)}
    )


def _export(client, **params):
    response = client.get(ROOT + "/export.xlsx", headers=AUTH, params=params)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == XLSX
    assert response.headers["cache-control"] == "no-store"
    assert "attachment" in response.headers["content-disposition"]
    return response.content


def _create(client, code, name, **fields):
    response = client.post(
        ROOT, headers=AUTH, json={"participant_code": code, "name": name, **fields}
    )
    assert response.status_code == 201, response.text


def test_template_and_xlsx_round_trip(db, client):
    response = client.get(ROOT + "/template.xlsx", headers=AUTH)
    assert response.status_code == 200
    assert response.headers["content-type"] == XLSX
    assert response.headers["cache-control"] == "no-store"
    book = load_workbook(BytesIO(response.content))
    assert book.sheetnames == ["受测者档案"]
    assert list(book.active.values) == [HEADERS]
    assert book.active.column_dimensions["A"].number_format == "@"
    assert _upload(client, response.content).json() == {"created_count": 0}

    rows = [
        ("00017", "测试同名", "自定义学段", "示例幼儿园", "青苗班", 5, "自填", "中文备注"),
        ("00018", "测试同名", None, None, None, None, None, None),
    ]
    book.active.append(rows[0])
    book.active.append([None] * len(HEADERS))
    book.active.append(rows[1])
    imported = _upload(client, _bytes(book))
    assert imported.status_code == 201
    assert imported.json() == {"created_count": 2}
    assert client.get(ROOT, headers=AUTH).json()["total"] == 2

    exported = _export(client)
    copy = load_workbook(BytesIO(exported))
    assert list(copy.active.values) == [HEADERS, *rows]
    assert copy.active["A2"].data_type == copy.active["A3"].data_type == "s"
    copy.close()

    # Re-import the exported workbook into an empty disposable test database.
    with db.begin() as connection:
        assert connection.scalar(select(func.count()).select_from(AssessmentSession)) == 0
        connection.execute(delete(Participant))
    assert _upload(client, exported).json() == {"created_count": 2}
    latest = client.get(ROOT, headers=AUTH).json()["items"]
    assert [item["participant_code"] for item in latest] == ["00017", "00018"]
    assert latest[1]["notes"] is None


def test_report_all_invalid_rows_and_keep_database_unchanged(client):
    _create(client, "EXISTING", "原档案", notes="原备注")
    content = _workbook(
        [
            ("clean", "本批有效数据"),
            (" DUP ", "同名"),
            (None,) * len(HEADERS),
            ("DUP", "同名"),
            ("EXISTING", "不得覆盖"),
            ("EXISTING", None),
            (7, "数字编号"),
            ("formula", "=1+1"),
            ("fraction", "年龄错误", None, None, None, 4.5),
            ("extra", "多余数据", None, None, None, None, None, None, "列外数据"),
        ]
    )
    response = _upload(client, content)
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "invalid_excel"
    assert {
        issue["message"] for issue in detail["issues"] if issue["code"] == "already_exists"
    } == {"儿童编号已存在"}
    assert {(issue["row"], issue["field"], issue["code"]) for issue in detail["issues"]} == {
        (3, "participant_code", "duplicate_in_file"),
        (5, "participant_code", "duplicate_in_file"),
        (6, "participant_code", "duplicate_in_file"),
        (7, "participant_code", "duplicate_in_file"),
        (6, "participant_code", "already_exists"),
        (7, "participant_code", "already_exists"),
        (7, "name", "invalid_field"),
        (8, "participant_code", "code_not_text"),
        (9, "name", "invalid_cell"),
        (10, "age", "invalid_field"),
        (11, None, "unexpected_column"),
    }
    page = client.get(ROOT, headers=AUTH).json()
    assert page["total"] == 1
    assert page["items"][0]["name"] == "原档案"
    assert page["items"][0]["notes"] == "原备注"


def test_export_matches_list_filters_without_paging_and_keeps_literals(client):
    _create(client, "a", "示例%_名", grade_level="学段", kindergarten="园", class_name="班")
    _create(client, "b", "示例%_同名", grade_level="学段", kindergarten="园", class_name="班")
    _create(client, "c", "示例AB名", grade_level="学段", kindergarten="园", class_name="班")
    _create(client, "d", "示例%_名", grade_level="学段", kindergarten="其他园", class_name="班")
    literals = ("=编号", "+姓名", "-学段", "@幼儿园", "=班级", -3, "#N/A", "=SUM(1,2)")
    _create(
        client,
        literals[0],
        literals[1],
        grade_level=literals[2],
        kindergarten=literals[3],
        class_name=literals[4],
        age=literals[5],
        gender=literals[6],
        notes=literals[7],
    )
    filters = {"name": "%_", "grade_level": "学段", "kindergarten": "园", "class_name": "班"}
    page = client.get(ROOT, headers=AUTH, params={**filters, "limit": 1, "offset": 1}).json()
    assert page["total"] == 2 and page["items"][0]["participant_code"] == "b"
    data = load_workbook(BytesIO(_export(client, **filters, limit=1, offset=1)))
    assert [row[0] for row in list(data.active.values)[1:]] == ["a", "b"]
    data.close()

    data = load_workbook(BytesIO(_export(client)))
    assert len(list(data.active.values)) == 6
    data.close()

    data = load_workbook(BytesIO(_export(client, participant_code="=编号")))
    assert list(data.active.values) == [HEADERS, literals]
    assert [cell.data_type for cell in data.active[2]] == ["s", "s", "s", "s", "s", "n", "s", "s"]
    data.close()


def test_permissions_and_csrf(db, client):
    data = _workbook([("0001", "样例")])
    assert _upload(client, data, headers={}).status_code == 401
    assert client.get(ROOT + "/export.xlsx").status_code == 401
    assert client.get(ROOT + "/template.xlsx").status_code == 401

    with Session(db) as session, session.begin():
        session.scalar(select(User)).role = "teacher"
    cookie = {"Cookie": AUTH["Cookie"]}
    assert _upload(client, data, headers=cookie).status_code == 403
    assert client.get(ROOT + "/export.xlsx", headers=cookie).status_code == 200
    assert client.get(ROOT + "/template.xlsx", headers=cookie).status_code == 200
    assert _upload(client, data).status_code == 201


@pytest.mark.parametrize(
    "kind, expected_row, expected_code",
    [
        ("not_xlsx", None, "invalid_workbook"),
        ("extra_sheet", None, "invalid_sheet_count"),
        ("wrong_header", 1, "invalid_header"),
    ],
)
def test_rejects_invalid_workbook(client, kind, expected_row, expected_code):
    if kind == "not_xlsx":
        data = b"not a workbook"
    elif kind == "extra_sheet":
        data = _workbook(second_sheet=True)
    else:
        data = _workbook(header=HEADERS[::-1])
    response = _upload(client, data)
    assert response.status_code == 422
    (issue,) = response.json()["detail"]["issues"]
    assert issue["row"] == expected_row
    assert issue["code"] == expected_code
    assert client.get(ROOT, headers=AUTH).json()["total"] == 0


def test_concurrent_conflict_rolls_back_every_insert(db, client):
    def concurrent_writer(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO participants") and "ON CONFLICT" in statement:
            with Session(db) as session, session.begin():
                session.add(Participant(participant_code="Z", name="并发建档"))

    event.listen(db, "before_cursor_execute", concurrent_writer)
    try:
        response = _upload(client, _workbook([("A", "应回滚"), ("Z", "冲突")]))
    finally:
        event.remove(db, "before_cursor_execute", concurrent_writer)

    assert response.status_code == 422
    (issue,) = response.json()["detail"]["issues"]
    assert (issue["row"], issue["code"]) == (3, "already_exists")
    page = client.get(ROOT, headers=AUTH).json()
    assert [(row["participant_code"], row["name"]) for row in page["items"]] == [("Z", "并发建档")]


def test_export_rejects_values_that_cannot_be_written_losslessly(client):
    _create(client, "long-notes", "样例", notes="字" * 32768)
    response = client.get(ROOT + "/export.xlsx", headers=AUTH)
    assert response.status_code == 422
    (issue,) = response.json()["detail"]["issues"]
    assert (issue["row"], issue["field"], issue["code"]) == (2, "notes", "unrepresentable_cell")
