"""One teacher workbook for session results and the selected task evidence."""

import os
from collections import defaultdict
from contextlib import closing
from io import BytesIO
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from openpyxl import Workbook
from openpyxl.styles import Alignment
from openpyxl.utils import get_column_letter
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Uuid, any_, bindparam, func, select, tuple_
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Session

from app.api.db import get_db
from app.api.teacher_auth import require_scoring_access
from app.api.teacher_result_evidence import TaskEvidence, frozen_task_rows, load_task_evidence
from app.api.teacher_scoring import SessionFilters, readonly_snapshot, result_task, session_summary
from app.scoring.result_query import (
    formal_task_references,
    frozen_paper_grades,
    referenced_task_rows,
    session_result_query,
)
from app.sessions.assessment_session import AssessmentSession
from app.spreadsheets import XLSX_MEDIA_TYPE, UnrepresentableCell, write_cell

router = APIRouter(prefix="/teacher/sessions", dependencies=[Depends(require_scoring_access)])
db_dependency = Depends(get_db)

_TASK_TYPES = {
    "instruction": "指令题",
    "repetition": "跟读题",
    "qa": "问答题",
    "dialogue": "对话题",
    "speaking": "口语表达题",
}
_DIMENSIONS = {
    "speech_clarity_fluency_score": "语音清晰流利度",
    "grammar_score": "语法",
    "semantic_score": "语义",
    "pragmatic_score": "语用",
    "completeness_score": "完整性",
    "content_coherence_score": "内容连贯性",
    "vocabulary_grammar_score": "词汇语法",
    "expression_naturalness_independence_score": "表达自然独立性",
    "participation_interaction_score": "参与互动",
    "relevance_pragmatics_score": "关联语用",
    "accuracy": "准确度",
    "fluency": "流利度",
    "completeness": "完整性指标",
    "grammar": "语法指标",
    "semantic": "语义指标",
    "pragmatic": "语用指标",
}
_SUMMARY_HEADERS = (
    "儿童编号",
    "姓名",
    "当前档案学段",
    "年龄",
    "性别",
    "幼儿园",
    "班级",
    "Session ID",
    "场次创建时间",
    "试卷名称",
    "实际测评学段",
    "场次状态",
    *(f"{label}成绩" for label in _TASK_TYPES.values()),
    "自动总分",
    "最终总分",
    "最终百分制成绩",
    "评级",
    "评分插件",
    "评分插件版本",
)
_TASK_HEADERS = (
    "儿童编号",
    "姓名",
    "Session ID",
    "题序",
    "题目编号",
    "TaskRevision ID",
    "题型",
    "题目内容",
    "正式采用 Submission ID",
    "实际作答内容",
    "ASR 转录文本",
    "完整录音链接",
    "自动分",
    *(f"自动维度：{label}" for label in _DIMENSIONS.values()),
    "最终采用分",
    "分数采用方式",
    "LLM 各维度自动评价理由",
    "是否建议教师复核",
    "建议复核原因",
    "正式采用的复核决定",
)
_WRAP = Alignment(wrap_text=True, vertical="top")


class ExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_ids: set[UUID] | None = Field(default=None, min_length=1)
    filters: SessionFilters | None = None

    @model_validator(mode="after")
    def one_selection(self):
        if (self.session_ids is None) == (self.filters is None):
            raise ValueError("Select sessions by either session_ids or filters")
        return self


def _public_base_url() -> str:
    value = os.environ.get("VNEXT_RESULT_EXPORT_BASE_URL", "").strip()
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        url = None
    if (
        url is None
        or url.scheme not in ("http", "https")
        or not url.hostname
        or port == 0
        or url.username is not None
        or url.password is not None
        or any(char.isspace() or char in "\\?#" for char in value)
    ):
        raise HTTPException(503, "Result recording base URL is unavailable")
    return value.rstrip("/")


def _selection(db: Session, body: ExportRequest):
    if body.filters is not None:
        return body.filters.conditions()
    ids = bindparam("session_ids", list(body.session_ids), type_=ARRAY(Uuid))
    selected = AssessmentSession.session_id == any_(ids)
    count = db.scalar(select(func.count()).select_from(AssessmentSession).where(selected))
    if count != len(body.session_ids):
        raise HTTPException(404, "One or more selected sessions were not found")
    return [selected]


def _session_batches(db: Session, filters):
    query = (
        session_result_query()
        .where(*filters)
        .order_by(AssessmentSession.created_at.desc(), AssessmentSession.session_id.desc())
        .limit(100)
    )
    rows = db.execute(query).all()
    key = tuple_(AssessmentSession.created_at, AssessmentSession.session_id)
    while rows:
        yield rows
        last = rows[-1].AssessmentSession
        rows = db.execute(query.where(key < (last.created_at, last.session_id))).all()


def _sheet(workbook, name, headers):
    sheet = workbook.create_sheet(name)
    sheet.append(headers)
    sheet.freeze_panes = "A2"
    for column, label in enumerate(headers, start=1):
        sheet.column_dimensions[get_column_letter(column)].width = (
            42
            if label
            in (
                "题目内容",
                "实际作答内容",
                "ASR 转录文本",
                "LLM 各维度自动评价理由",
                "建议复核原因",
            )
            else 19
        )
    return sheet


def _write_row(sheet, headers, values, *, link=None):
    row = sheet.max_row + 1
    for column, (field, value) in enumerate(zip(headers, values, strict=True), start=1):
        cell = write_cell(sheet, row, column, field, value)
        if cell is not None and isinstance(value, str) and "\n" in value:
            cell.alignment = _WRAP
        if cell is not None and field == "完整录音链接" and link is not None:
            cell.hyperlink = link
            cell.style = "Hyperlink"


def _summary_values(view):
    participant = view.participant
    return (
        *(
            getattr(participant, key, None)
            for key in (
                "participant_code",
                "name",
                "grade_level",
                "age",
                "gender",
                "kindergarten",
                "class_name",
            )
        ),
        str(view.session_id),
        view.created_at.isoformat(),
        view.paper_name,
        "、".join(view.assessment_grade_levels) or None,
        view.status,
        *(view.task_type_scores[kind] for kind in _TASK_TYPES),
        view.automatic_total_score,
        view.final_total_score,
        view.final_total_score_percent,
        view.final_level,
        view.plugin_id,
        view.plugin_version,
    )


def _task_values(owner, task, adopted, evidence, link):
    submission, revision = task.Submission, task.TaskRevision
    content_lines = [revision.guide_text, revision.prompt_text, revision.material_description]
    if revision.task_type == "repetition" and revision.reference_answer != revision.prompt_text:
        content_lines.append(revision.reference_answer)
    submission_id = (
        adopted.submission_id if adopted else submission.submission_id if submission else None
    )
    automatic = adopted.automatic_score.result.value if adopted else None
    if isinstance(automatic, dict):
        automatic = automatic.get("score")
    dimensions = adopted.automatic_dimensions or {} if adopted else {}
    decision = adopted.review_decision if adopted else None
    return (
        getattr(owner.participant, "participant_code", None),
        getattr(owner.participant, "name", None),
        str(owner.session_id),
        task.PaperEntry.position,
        task.TaskIdentity.task_code,
        str(revision.task_revision_id),
        _TASK_TYPES.get(revision.task_type, revision.task_type),
        "\n".join(text for text in content_lines if text),
        str(submission_id) if submission_id else None,
        evidence.answer,
        evidence.transcript,
        "播放录音" if link else None,
        automatic if type(automatic) in (int, float) else None,
        *(dimensions.get(key) for key in _DIMENSIONS),
        adopted.adopted_score if adopted else None,
        adopted.adoption if adopted else None,
        evidence.dimension_reasons,
        evidence.review_recommended,
        evidence.review_reasons,
        f"{decision.action} / {decision.revision} / {decision.decision_id}" if decision else None,
    )


def _workbook(db: Session, filters, request: Request) -> bytes:
    base_url = None
    with closing(Workbook()) as workbook:
        workbook.remove(workbook.active)
        summaries = _sheet(workbook, "成绩总表", _SUMMARY_HEADERS)
        details = _sheet(workbook, "单题明细", _TASK_HEADERS)
        for batch in _session_batches(db, filters):
            grades = frozen_paper_grades(db, {row.Paper.paper_id for row in batch})
            tasks = frozen_task_rows(db, batch)
            by_session = defaultdict(list)
            for row in tasks:
                by_session[row.SessionTask.session_id].append(row)
            finalized = set()
            references = {}
            for row in batch:
                if row.FinalScoreResult is not None:
                    finalized.add(row.AssessmentSession.session_id)
                    references.update(
                        formal_task_references(row.AutomaticPaperScore, row.ReviewedPaperScore)
                    )
            scores, adopted = {}, {}
            for raw, entry, revision, identity, decision in referenced_task_rows(db, references):
                scores[raw.session_task_id] = raw
                adopted[raw.session_task_id] = result_task(raw, entry, revision, identity, decision)
            evidence = load_task_evidence(db, tasks, finalized, scores)

            for row in batch:
                view = session_summary(row, grades.get(row.Paper.paper_id, []))
                _write_row(summaries, _SUMMARY_HEADERS, _summary_values(view))
                for task in by_session[view.session_id]:
                    task_id = task.SessionTask.session_task_id
                    facts = evidence.get(task_id, TaskEvidence())
                    link = None
                    if facts.has_recording:
                        if base_url is None:
                            base_url = _public_base_url()
                        path = request.app.url_path_for(
                            "complete_review_recording",
                            session_id=str(view.session_id),
                            task_id=str(task_id),
                        )
                        link = base_url + str(path)
                    _write_row(
                        details,
                        _TASK_HEADERS,
                        _task_values(view, task, adopted.get(task_id), facts, link),
                        link=link,
                    )
        with BytesIO() as output:
            workbook.save(output)
            return output.getvalue()


@router.post("/export.xlsx")
def export_results(body: ExportRequest, request: Request, db: Session = db_dependency):
    readonly_snapshot(db)
    filters = _selection(db, body)
    try:
        content = _workbook(db, filters, request)
    except UnrepresentableCell as exc:
        raise HTTPException(
            422,
            detail={"code": "unrepresentable_cell", "row": exc.row, "field": exc.field},
        ) from None
    return Response(
        content,
        media_type=XLSX_MEDIA_TYPE,
        headers={
            "Content-Disposition": 'attachment; filename="assessment-results.xlsx"',
            "Cache-Control": "no-store",
        },
    )
