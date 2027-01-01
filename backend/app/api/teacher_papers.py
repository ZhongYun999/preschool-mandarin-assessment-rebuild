"""Teacher-facing paper assembly and publication."""

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Literal
from uuid import UUID

from dotenv import load_dotenv
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.db import get_db
from app.api.teacher_auth import require_teacher
from app.api.teacher_review import get_scoring_registry
from app.media.dashscope_tts import DashScopeSynthesizer, TTSError
from app.media.fixed_audio import validate_config
from app.papers.paper import (
    Paper,
    PaperEditConflict,
    PaperEntry,
    add_entry,
    copy_paper,
    create_draft,
    remove_entry,
    reorder_entries,
    replace_entry,
    update_draft,
)
from app.papers.publication import (
    PublicationAudioConfigInvalid,
    PublicationBlocked,
    PublicationPreflight,
    preflight_publication,
    publish,
    select_plugin,
)
from app.scoring.registry import Registry
from app.taskbank.models import TaskBank, TaskRevision

router = APIRouter(prefix="/teacher", dependencies=[Depends(require_teacher)])
db_dependency = Depends(get_db)
registry_dependency = Depends(get_scoring_registry)

_AUDIO_CONFIG_ERROR = "服务器固定音频配置缺失或无效"
_PAPER_ERRORS = {
    "Paper does not exist": (404, "试卷不存在"),
    "Paper entry does not exist": (404, "试卷条目不存在"),
    "Paper is not a draft": (409, "只有草稿可以编辑或发布"),
    "Task is not in the paper's bank": (422, "请选择该试卷所属题库中的题目"),
    "Task has no revision": (422, "所选题目没有可用修订"),
    "Order must contain each entry exactly once": (422, "新题序必须包含每个试卷条目且仅出现一次"),
    "Scoring plugin version is not selectable": (422, "此评分插件版本不可选"),
}


class EditVersion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(strict=True, ge=0)


class CreateDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bank_id: UUID
    name: str
    description: str | None = None


class UpdateDraft(EditVersion):
    name: str
    description: str | None


class SelectTask(EditVersion):
    task_id: UUID


class AddEntry(SelectTask):
    position: int = Field(strict=True, ge=-(2**63), le=2**63 - 1)


class ReorderEntries(EditVersion):
    entry_ids: list[UUID]


class SelectPlugin(EditVersion):
    plugin_id: str
    implementation_version: str


class PaperSummary(BaseModel):
    paper_id: UUID
    bank_id: UUID
    name: str
    description: str | None
    status: str
    edit_version: int
    scoring_plugin_id: str | None
    scoring_plugin_version: str | None
    entry_count: int


class PaperEntryView(BaseModel):
    paper_entry_id: UUID
    position: int
    task_id: UUID
    task_revision_id: UUID
    version: int
    task_type: str
    guide_text: str | None
    prompt_text: str
    revision_url: str


class PaperDetail(PaperSummary):
    entries: list[PaperEntryView]


class PluginView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    plugin_id: str
    implementation_version: str
    display_name: str


class EvaluationDependencyView(BaseModel):
    requirement_index: int
    source: str
    version: str


class EvaluationRequirementView(BaseModel):
    source: str | None
    version: str | None
    depends_on: EvaluationDependencyView | None = None
    category: Literal["read_word", "read_sentence"] | None = None


class EntryPreflightView(BaseModel):
    paper_entry_id: UUID
    task_revision_id: UUID
    position: int
    task_type: str
    requirements: list[EvaluationRequirementView]
    fixed_audio_roles: list[Literal["guide", "prompt"]]
    new_audio_roles: list[Literal["guide", "prompt"]]
    blockers: list[str]


class PreflightView(BaseModel):
    paper_id: UUID
    edit_version: int
    scoring_plugin_id: str | None
    scoring_plugin_version: str | None
    valid: bool
    blockers: list[str]
    entries: list[EntryPreflightView]


def _fixed_audio_config() -> dict | None:
    load_dotenv()
    try:
        config = validate_config(json.loads(os.environ.get("FIXED_AUDIO_CONFIG_JSON", "null")))
        DashScopeSynthesizer.validate_settings(config)
    except (ValueError, TTSError):
        return None
    return config


def _requirement_view(requirement) -> EvaluationRequirementView:
    if not isinstance(requirement, dict):
        # Preserve positions because dependencies reference the original list.
        return EvaluationRequirementView(source=None, version=None)
    source, version = requirement.get("source"), requirement.get("version")
    dependency = requirement.get("depends_on")
    depends_on = None
    if (
        isinstance(dependency, dict)
        and type(dependency.get("requirement_index")) is int
        and isinstance(dependency.get("source"), str)
        and isinstance(dependency.get("version"), str)
    ):
        depends_on = EvaluationDependencyView(
            requirement_index=dependency["requirement_index"],
            source=dependency["source"],
            version=dependency["version"],
        )
    parameters = requirement.get("parameters")
    category = None
    if (source, version) == ("iflytek-ise", "1") and isinstance(parameters, dict):
        candidate = parameters.get("category")
        if candidate in ("read_word", "read_sentence"):
            category = candidate
    return EvaluationRequirementView(
        source=source if isinstance(source, str) else None,
        version=version if isinstance(version, str) else None,
        depends_on=depends_on,
        category=category,
    )


def _preflight_view(
    paper: Paper, result: PublicationPreflight, audio_config: dict | None
) -> PreflightView:
    blockers = list(result.blockers)
    if audio_config is None and any(entry.new_audio_roles for entry in result.entries):
        blockers.append(_AUDIO_CONFIG_ERROR)
    return PreflightView(
        paper_id=result.paper_id,
        edit_version=result.edit_version,
        scoring_plugin_id=paper.scoring_plugin_id,
        scoring_plugin_version=paper.scoring_plugin_version,
        valid=result.valid and not blockers,
        blockers=blockers,
        entries=[
            EntryPreflightView(
                paper_entry_id=entry.entry_id,
                task_revision_id=entry.revision_id,
                position=entry.position,
                task_type=entry.task_type,
                requirements=[_requirement_view(requirement) for requirement in entry.requirements],
                fixed_audio_roles=list(entry.fixed_audio),
                new_audio_roles=list(entry.new_audio_roles),
                blockers=entry.blockers,
            )
            for entry in result.entries
        ],
    )


@contextmanager
def _paper_transaction(db: Session) -> Iterator[None]:
    try:
        with db.begin():
            yield
    except PaperEditConflict:
        raise HTTPException(409, "试卷已修改，请重新读取后再编辑") from None
    except PublicationAudioConfigInvalid:
        raise HTTPException(503, _AUDIO_CONFIG_ERROR) from None
    except ValueError as exc:
        error = _PAPER_ERRORS.get(str(exc))
        if error is None:
            raise
        raise HTTPException(*error) from None
    except IntegrityError as exc:
        constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
        if constraint == "uq_paper_entry_position":
            raise HTTPException(409, "该题序位置已被占用") from None
        raise


@router.get("/papers", response_model=list[PaperSummary])
def list_papers(db: Session = db_dependency):
    entry_count = (
        select(func.count(PaperEntry.paper_entry_id))
        .where(PaperEntry.paper_id == Paper.paper_id)
        .scalar_subquery()
    )
    query = select(Paper.__table__, entry_count.label("entry_count")).order_by(
        Paper.created_at.desc(), Paper.paper_id
    )
    return [PaperSummary.model_validate(row) for row in db.execute(query).mappings()]


@router.get("/papers/{paper_id}", response_model=PaperDetail)
def get_paper(paper_id: UUID, db: Session = db_dependency):
    return _paper_detail(db, paper_id)


def _paper_detail(db: Session, paper_id: UUID) -> PaperDetail:
    query = (
        select(
            Paper.__table__,
            PaperEntry.paper_entry_id,
            PaperEntry.position,
            TaskRevision.task_id,
            TaskRevision.task_revision_id,
            TaskRevision.version,
            TaskRevision.task_type,
            TaskRevision.guide_text,
            TaskRevision.prompt_text,
        )
        .outerjoin(PaperEntry, PaperEntry.paper_id == Paper.paper_id)
        .outerjoin(TaskRevision, TaskRevision.task_revision_id == PaperEntry.task_revision_id)
        .where(Paper.paper_id == paper_id)
        .order_by(PaperEntry.position)
    )
    rows = db.execute(query).mappings().all()
    if not rows:
        raise HTTPException(404, "试卷不存在")
    paper = rows[0]
    entries = [
        PaperEntryView.model_validate(
            {
                **row,
                "revision_url": (
                    f"/teacher/banks/{paper.bank_id}/tasks/{row.task_id}"
                    f"/revisions/{row.task_revision_id}"
                ),
            }
        )
        for row in rows
        if row.paper_entry_id is not None
    ]
    return PaperDetail.model_validate({**paper, "entry_count": len(entries), "entries": entries})


@router.post("/papers", response_model=PaperDetail, status_code=201)
def create_paper(body: CreateDraft, db: Session = db_dependency):
    with _paper_transaction(db):
        bank = db.scalar(
            select(TaskBank.bank_id)
            .where(TaskBank.bank_id == body.bank_id)
            .with_for_update(read=True, key_share=True)
        )
        if bank is None:
            raise HTTPException(404, "题库不存在")
        paper = create_draft(db, **body.model_dump())
        return _paper_detail(db, paper.paper_id)


@router.put("/papers/{paper_id}", response_model=PaperDetail)
def edit_paper(paper_id: UUID, body: UpdateDraft, db: Session = db_dependency):
    with _paper_transaction(db):
        update_draft(db, paper_id=paper_id, **body.model_dump())
        return _paper_detail(db, paper_id)


@router.post("/papers/{paper_id}/entries", response_model=PaperDetail, status_code=201)
def add_paper_entry(paper_id: UUID, body: AddEntry, db: Session = db_dependency):
    with _paper_transaction(db):
        add_entry(db, paper_id=paper_id, **body.model_dump())
        return _paper_detail(db, paper_id)


@router.put("/papers/{paper_id}/entries/order", response_model=PaperDetail)
def reorder_paper_entries(paper_id: UUID, body: ReorderEntries, db: Session = db_dependency):
    with _paper_transaction(db):
        reorder_entries(db, paper_id=paper_id, **body.model_dump())
        return _paper_detail(db, paper_id)


@router.put("/papers/{paper_id}/entries/{entry_id}", response_model=PaperDetail)
def replace_paper_entry(
    paper_id: UUID, entry_id: UUID, body: SelectTask, db: Session = db_dependency
):
    with _paper_transaction(db):
        replace_entry(db, paper_id=paper_id, entry_id=entry_id, **body.model_dump())
        return _paper_detail(db, paper_id)


@router.delete("/papers/{paper_id}/entries/{entry_id}", response_model=PaperDetail)
def remove_paper_entry(
    paper_id: UUID, entry_id: UUID, expected_version: int = Query(ge=0), db: Session = db_dependency
):
    with _paper_transaction(db):
        remove_entry(db, paper_id=paper_id, entry_id=entry_id, expected_version=expected_version)
        return _paper_detail(db, paper_id)


@router.post("/papers/{paper_id}/copy", response_model=PaperDetail, status_code=201)
def copy_teacher_paper(paper_id: UUID, db: Session = db_dependency):
    with _paper_transaction(db):
        copied = copy_paper(db, source_id=paper_id)
        return _paper_detail(db, copied.paper_id)


@router.get("/scoring/plugins", response_model=list[PluginView])
def list_scoring_plugins(registry: Registry = registry_dependency):
    return registry.selectable_plugins()


@router.put("/papers/{paper_id}/scoring-plugin", response_model=PaperDetail)
def set_scoring_plugin(
    paper_id: UUID,
    body: SelectPlugin,
    db: Session = db_dependency,
    registry: Registry = registry_dependency,
):
    with _paper_transaction(db):
        select_plugin(
            db,
            paper_id=paper_id,
            expected_version=body.expected_version,
            plugin_id=body.plugin_id,
            version=body.implementation_version,
            registry=registry,
        )
        return _paper_detail(db, paper_id)


@router.get("/papers/{paper_id}/publication-preflight", response_model=PreflightView)
def publication_preflight(
    paper_id: UUID,
    db: Session = db_dependency,
    registry: Registry = registry_dependency,
):
    # Keep the version and its entries consistent with concurrent draft edits.
    paper = db.scalar(select(Paper).where(Paper.paper_id == paper_id).with_for_update(read=True))
    if paper is None:
        raise HTTPException(404, "试卷不存在")
    result = preflight_publication(db, paper_id, registry)
    return _preflight_view(paper, result, _fixed_audio_config())


@router.post("/papers/{paper_id}/publish", response_model=PaperDetail)
def publish_paper(
    paper_id: UUID,
    body: EditVersion,
    db: Session = db_dependency,
    registry: Registry = registry_dependency,
):
    audio_config = _fixed_audio_config()
    with _paper_transaction(db):
        try:
            publish(
                db,
                paper_id=paper_id,
                expected_version=body.expected_version,
                registry=registry,
                audio_config=audio_config,
            )
        except PublicationBlocked as exc:
            paper = db.get(Paper, paper_id)
            detail = _preflight_view(paper, exc.result, audio_config).model_dump(mode="json")
            raise HTTPException(409, detail) from None
        return _paper_detail(db, paper_id)
