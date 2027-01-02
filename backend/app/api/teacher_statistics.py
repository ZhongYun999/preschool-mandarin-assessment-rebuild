"""Teacher statistics over the same filtered, persisted results as the result list."""

from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.db import get_db
from app.api.teacher_auth import require_scoring_access
from app.api.teacher_scoring import (
    RESULT_LEVELS,
    RESULT_TASK_TYPES,
    SessionQueryFilters,
    SessionSummary,
    readonly_snapshot,
    session_summary,
)
from app.scoring.result_query import frozen_paper_grades, session_result_batches

router = APIRouter(prefix="/teacher/sessions", dependencies=[Depends(require_scoring_access)])
db_dependency = Depends(get_db)


class Overview(BaseModel):
    participant_count: int
    session_count: int
    status_counts: dict[str, int]
    finalized_session_count: int
    finalized_participant_count: int
    progress_counts: dict[str, int]
    unlinked_session_count: int
    valid_session_count: int
    invalid_session_count: int
    valid_finalized_session_count: int
    valid_finalized_participant_count: int


class Average(BaseModel):
    mean: float | None
    sample_count: int


class GradeStatistics(BaseModel):
    assessment_grade_kind: Literal["SINGLE", "MIXED", "UNKNOWN"]
    assessment_grade_level: str | None
    assessment_grade_levels: list[str]
    plugin_id: str | None
    plugin_version: str | None
    finalized_session_count: int
    final_total_score: Average
    final_total_score_percent: Average
    level_counts: dict[str, int]
    task_type_scores: dict[str, Average]


class StatisticsView(BaseModel):
    overview: Overview
    groups: list[GradeStatistics]


@dataclass
class _Average:
    total: Decimal = Decimal(0)
    count: int = 0

    def add(self, value: float | None) -> None:
        if value is not None:
            self.total += Decimal(str(value))
            self.count += 1

    def view(self) -> Average:
        return Average(
            mean=float(self.total / self.count) if self.count else None, sample_count=self.count
        )


@dataclass
class _Group:
    count: int = 0
    total: _Average = field(default_factory=_Average)
    percent: _Average = field(default_factory=_Average)
    levels: Counter[str] = field(default_factory=Counter)
    task_types: dict[str, _Average] = field(
        default_factory=lambda: {kind: _Average() for kind in RESULT_TASK_TYPES}
    )

    def add(self, view: SessionSummary) -> None:
        self.count += 1
        self.total.add(view.final_total_score)
        self.percent.add(view.final_total_score_percent)
        if view.final_level is not None:
            self.levels[view.final_level] += 1
        for kind, value in view.task_type_scores.items():
            self.task_types[kind].add(value)

    def view(
        self, grades: tuple[str, ...], plugin_id: str | None, version: str | None
    ) -> GradeStatistics:
        return GradeStatistics(
            assessment_grade_kind="UNKNOWN"
            if not grades
            else "SINGLE"
            if len(grades) == 1
            else "MIXED",
            assessment_grade_level=grades[0] if len(grades) == 1 else None,
            assessment_grade_levels=list(grades),
            plugin_id=plugin_id,
            plugin_version=version,
            finalized_session_count=self.count,
            final_total_score=self.total.view(),
            final_total_score_percent=self.percent.view(),
            level_counts={level: self.levels[level] for level in RESULT_LEVELS},
            task_type_scores={kind: value.view() for kind, value in self.task_types.items()},
        )


@router.get("/statistics", response_model=StatisticsView)
def session_statistics(
    response: Response,
    filters: Annotated[SessionQueryFilters, Query()],
    db: Session = db_dependency,
):
    conditions = filters.conditions()
    readonly_snapshot(db)
    response.headers["Cache-Control"] = "no-store"

    participants, finalized_participants, valid_finalized_participants = set(), set(), set()
    statuses = Counter(dict.fromkeys(("IN_PROGRESS", "INPUT_CLOSED", "COMPLETED", "TERMINATED"), 0))
    progress = Counter(
        dict.fromkeys(("IN_PROGRESS", "PROCESSING", "WAITING_REVIEW", "COMPLETED", "TERMINATED"), 0)
    )
    groups: dict[tuple[tuple[str, ...], str | None, str | None], _Group] = {}
    unlinked = finalized_count = invalid_count = valid_finalized_count = 0
    for batch in session_result_batches(db, conditions):
        grades = frozen_paper_grades(db, {row.Paper.paper_id for row in batch})
        for row in batch:
            view = session_summary(row, grades.get(row.Paper.paper_id, []))
            statuses[view.status] += 1
            progress[view.progress] += 1
            if view.participant is None:
                unlinked += 1
            else:
                participants.add(view.participant.participant_id)
            invalid_count += not view.valid
            if view.ready:
                finalized_count += 1
                if view.participant is not None:
                    finalized_participants.add(view.participant.participant_id)
                if not view.valid:
                    continue
                valid_finalized_count += 1
                if view.participant is not None:
                    valid_finalized_participants.add(view.participant.participant_id)
                key = (tuple(view.assessment_grade_levels), view.plugin_id, view.plugin_version)
                if key not in groups:
                    groups[key] = _Group()
                groups[key].add(view)
    return StatisticsView(
        overview=Overview(
            participant_count=len(participants),
            session_count=statuses.total(),
            status_counts=dict(statuses),
            finalized_session_count=finalized_count,
            finalized_participant_count=len(finalized_participants),
            progress_counts=dict(progress),
            unlinked_session_count=unlinked,
            valid_session_count=statuses.total() - invalid_count,
            invalid_session_count=invalid_count,
            valid_finalized_session_count=valid_finalized_count,
            valid_finalized_participant_count=len(valid_finalized_participants),
        ),
        groups=[
            groups[key].view(*key)
            for key in sorted(groups, key=lambda key: (key[0], key[1] or "", key[2] or ""))
        ],
    )
