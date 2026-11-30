from __future__ import annotations

from datetime import UTC, date, datetime, time
from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response, status
from sqlalchemy import func, select

from app.models import SymptomNote, User
from app.routes.shared import aware, settings_from
from app.schemas import SymptomNoteCreate
from app.security import CurrentUser, SessionDep
from app.services.domain import ensure_subject_access, has_consent
from app.services.reports import REPORT_TIMEZONE

router = APIRouter()

# 대상 한 사람에게 하루(서울 날짜, 남긴 날 기준)에 남길 수 있는 메모 수
MAX_NOTES_PER_DAY = 50
# 목록에 한 번에 주는 메모 수(최신순)
LIST_LIMIT = 200


def note_view(note: SymptomNote, author: User, viewer_id: str) -> dict:
    return {
        "id": note.id,
        "parentId": note.parent_id,
        "authorId": note.author_id,
        "authorName": author.display_name,
        "observedOn": note.observed_on,
        "category": note.category,
        "text": note.text,
        "createdAt": aware(note.created_at),
        "mine": note.author_id == viewer_id,
    }


def one_year_before(day: date) -> date:
    try:
        return day.replace(year=day.year - 1)
    except ValueError:  # 2월 29일
        return day.replace(year=day.year - 1, day=28)


@router.get("/parents/{parentId}/symptom-notes", tags=["SymptomNote"])
async def list_symptom_notes(
    parent_id: Annotated[str, Path(alias="parentId")],
    user: CurrentUser,
    session: SessionDep,
    from_: Annotated[date | None, Query(alias="from")] = None,
    to: date | None = None,
) -> dict:
    await ensure_subject_access(session, user, parent_id, "timeline")
    statement = (
        select(SymptomNote, User)
        .join(User, User.id == SymptomNote.author_id)
        .where(SymptomNote.parent_id == parent_id)
    )
    if from_ is not None:
        statement = statement.where(SymptomNote.observed_on >= from_)
    if to is not None:
        statement = statement.where(SymptomNote.observed_on <= to)
    rows = await session.execute(
        statement.order_by(SymptomNote.observed_on.desc(), SymptomNote.created_at.desc())
        .limit(LIST_LIMIT)
    )
    return {"notes": [note_view(note, author, user.id) for note, author in rows.all()]}


@router.post("/parents/{parentId}/symptom-notes", status_code=201, tags=["SymptomNote"])
async def create_symptom_note(
    parent_id: Annotated[str, Path(alias="parentId")],
    payload: SymptomNoteCreate,
    request: Request,
    user: CurrentUser,
    session: SessionDep,
) -> dict:
    await ensure_subject_access(session, user, parent_id, "timeline")
    # 프로필 저장과 같은 409. 대상과 쓰는 사람 모두 현재 판 동의를 마쳐야 한다.
    version = settings_from(request).consent_document_version
    for person_id in dict.fromkeys((parent_id, user.id)):
        if not await has_consent(session, person_id, version):
            raise HTTPException(
                status.HTTP_409_CONFLICT, "통화 분석에 동의한 가족만 건강 메모를 남길 수 있어요"
            )
    today = datetime.now(REPORT_TIMEZONE).date()
    if not one_year_before(today) <= payload.observed_on <= today:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "기록 날짜는 1년 전부터 오늘까지 고를 수 있어요"
        )
    # SQLite 드라이버는 바인딩한 값의 오프셋을 버리므로 UTC 로 바꿔서 비교한다(reports 참고).
    start_of_today = datetime.combine(today, time.min, REPORT_TIMEZONE).astimezone(UTC)
    written_today = await session.scalar(
        select(func.count()).select_from(SymptomNote).where(
            SymptomNote.parent_id == parent_id, SymptomNote.created_at >= start_of_today
        )
    )
    if written_today >= MAX_NOTES_PER_DAY:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "건강 메모는 하루 50개까지 남길 수 있어요"
        )
    note = SymptomNote(
        parent_id=parent_id,
        author_id=user.id,
        observed_on=payload.observed_on,
        category=payload.category,
        text=payload.text,
        created_at=datetime.now(UTC),
    )
    session.add(note)
    await session.commit()
    return note_view(note, user, user.id)


@router.delete("/symptom-notes/{noteId}", status_code=204, tags=["SymptomNote"])
async def delete_symptom_note(
    note_id: Annotated[str, Path(alias="noteId", max_length=36)],
    user: CurrentUser,
    session: SessionDep,
) -> Response:
    note = await session.get(SymptomNote, note_id)
    # 남이 쓴 메모는 있는지도 알리지 않는다.
    if note is None or note.author_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "기록을 찾을 수 없어요")
    await session.delete(note)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
