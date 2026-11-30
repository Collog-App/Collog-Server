from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.database import Database
from app.models import CallRecord, CallState, ChangeSignal, Report, User
from app.services.reports import REPORT_TIMEZONE, ReportService, aware_datetime, period_bounds
from tests.conftest import auth
from tests.test_api_flow import onboard_family

AUGUST = date(2026, 8, 15)


@pytest.fixture
async def database(tmp_path: Path) -> AsyncIterator[Database]:
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'calendar.db'}")
    await database.ensure_schema(auto_reset=True)
    yield database
    await database.close()


async def seed_family(database: Database) -> tuple[str, str]:
    async with database.sessions() as session:
        parent = User(phone="01012345678", name="Parent", role="PARENT")
        child = User(phone="01087654321", name="Child", role="CHILD")
        session.add_all([parent, child])
        await session.commit()
        return parent.id, child.id


async def seed_call(
    database: Database, parent_id: str, child_id: str, ended_at: datetime, *,
    talk_seconds: int | None = 600, state: str = CallState.ANALYZED.value,
    duration_sec: int | None = None, recording: bool = True,
) -> str:
    """talk_seconds 가 None 이면 받지 않은 통화."""
    async with database.sessions() as session:
        call = CallRecord(
            parent_id=parent_id, child_id=child_id, room_name=f"room-{uuid.uuid4()}",
            state=state, recording_enabled=recording, ended_at=ended_at,
            accepted_at=ended_at - timedelta(seconds=talk_seconds) if talk_seconds else None,
            duration_sec=duration_sec if duration_sec is not None else talk_seconds,
        )
        session.add(call)
        await session.commit()
        return call.id


async def seed_signal(
    database: Database, parent_id: str, call_id: str, *, promoted: bool, acute: bool
) -> None:
    async with database.sessions() as session:
        session.add(ChangeSignal(
            parent_id=parent_id, call_id=call_id, metric="SPEECH_RATE",
            time_slot="MORNING", promoted=promoted, acute=acute,
        ))
        await session.commit()


async def report(database: Database, parent_id: str, period: str, target: date | None) -> dict:
    async with database.sessions() as session:
        return await ReportService().get_or_issue(session, parent_id, period, target)


def kst(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=REPORT_TIMEZONE).astimezone(UTC)


@pytest.mark.asyncio
async def test_monthly_calendar_follows_seoul_days(database: Database) -> None:
    # 서울 0~9시에 끝난 통화는 UTC 로는 전날이다. 달력과 통화 수는 서울 날짜를 따른다.
    parent_id, child_id = await seed_family(database)
    await seed_call(database, parent_id, child_id, kst(2026, 8, 1, 1, 30), talk_seconds=840)
    await seed_call(database, parent_id, child_id, kst(2026, 8, 31, 23), talk_seconds=420)
    await seed_call(database, parent_id, child_id, kst(2026, 9, 1, 0, 30))
    await seed_call(database, parent_id, child_id, kst(2026, 7, 31, 23, 30))

    body = await report(database, parent_id, "MONTHLY", AUGUST)
    assert (body["from"], body["to"]) == ("2026-08-01", "2026-08-31")
    assert body["callStats"] == {"callCount": 2, "totalDurationSec": 1260}
    assert body["callDays"] == [
        {"date": "2026-08-01", "callCount": 1, "durationSec": 840, "signal": False},
        {"date": "2026-08-31", "callCount": 1, "durationSec": 420, "signal": False},
    ]


@pytest.mark.asyncio
async def test_unrecorded_and_unanalyzed_calls_are_call_days(database: Database) -> None:
    parent_id, child_id = await seed_family(database)
    # 녹음을 끈 통화도, 분석에 실패한 통화도 받았으면 통화한 날이다.
    await seed_call(
        database, parent_id, child_id, kst(2026, 8, 4, 10), talk_seconds=300,
        state=CallState.ANALYSIS_EXCLUDED.value, recording=False,
    )
    await seed_call(
        database, parent_id, child_id, kst(2026, 8, 4, 20), talk_seconds=200,
        state=CallState.ANALYSIS_FAILED.value,
    )
    # 길이가 비어 있으면 받은 뒤~끝으로 센다.
    no_length = await seed_call(
        database, parent_id, child_id, kst(2026, 8, 12, 9), talk_seconds=90,
        state=CallState.ENDED.value,
    )
    async with database.sessions() as session:
        call = await session.get(CallRecord, no_length)
        call.duration_sec = None
        await session.commit()
    # 받지 않은 통화는 세지 않는다.
    await seed_call(
        database, parent_id, child_id, kst(2026, 8, 20, 9), talk_seconds=None,
        state=CallState.ANALYSIS_EXCLUDED.value, recording=False,
    )

    body = await report(database, parent_id, "MONTHLY", AUGUST)
    assert body["analyzedCallCount"] == 0
    assert body["callStats"] == {"callCount": 3, "totalDurationSec": 590}
    assert body["callDays"] == [
        {"date": "2026-08-04", "callCount": 2, "durationSec": 500, "signal": False},
        {"date": "2026-08-12", "callCount": 1, "durationSec": 90, "signal": False},
    ]


@pytest.mark.asyncio
async def test_days_with_promoted_or_acute_signals_are_marked(database: Database) -> None:
    parent_id, child_id = await seed_family(database)
    promoted = await seed_call(database, parent_id, child_id, kst(2026, 8, 3, 10))
    acute = await seed_call(database, parent_id, child_id, kst(2026, 8, 5, 10))
    quiet = await seed_call(database, parent_id, child_id, kst(2026, 8, 7, 10))
    await seed_signal(database, parent_id, promoted, promoted=True, acute=False)
    await seed_signal(database, parent_id, acute, promoted=False, acute=True)
    await seed_signal(database, parent_id, quiet, promoted=False, acute=False)

    body = await report(database, parent_id, "MONTHLY", AUGUST)
    assert [(day["date"], day["signal"]) for day in body["callDays"]] == [
        ("2026-08-03", True), ("2026-08-05", True), ("2026-08-07", False),
    ]
    # 주간 리포트도 같은 칸을 준다.
    weekly = await report(database, parent_id, "WEEKLY", date(2026, 8, 5))
    assert weekly["callStats"] == {"callCount": 3, "totalDurationSec": 1800}
    assert [day["signal"] for day in weekly["callDays"]] == [True, True, False]


@pytest.mark.asyncio
async def test_empty_period_has_no_call_days(database: Database) -> None:
    parent_id, _ = await seed_family(database)
    for period in ("WEEKLY", "MONTHLY"):
        body = await report(database, parent_id, period, AUGUST)
        assert body["callStats"] == {"callCount": 0, "totalDurationSec": 0}
        assert body["callDays"] == []


@pytest.mark.asyncio
async def test_old_snapshot_without_calendar_is_issued_again(database: Database) -> None:
    parent_id, child_id = await seed_family(database)
    await seed_call(
        database, parent_id, child_id, kst(2026, 8, 4, 10), talk_seconds=300,
        state=CallState.ANALYSIS_EXCLUDED.value, recording=False,
    )
    # 통화 수·달력 칸이 생기기 전에 만든 스냅샷. 나머지는 지금 계산과 같다.
    old_issued = kst(2026, 9, 1, 9)
    async with database.sessions() as session:
        session.add(Report(
            parent_id=parent_id, period="MONTHLY", from_date=date(2026, 8, 1),
            to_date=date(2026, 8, 31), state="EMPTY", issued_at=old_issued,
            snapshot={"parentId": parent_id, "analyzedCallCount": 0, "safetyNotices": []},
        ))
        await session.commit()

    fresh = await report(database, parent_id, "MONTHLY", AUGUST)
    assert aware_datetime(fresh["issuedAt"]) > old_issued
    assert fresh["callStats"] == {"callCount": 1, "totalDurationSec": 300}

    # 바뀐 것이 없으면 새 스냅샷을 그대로 준다.
    cached = await report(database, parent_id, "MONTHLY", AUGUST)
    assert aware_datetime(cached["issuedAt"]) == aware_datetime(fresh["issuedAt"])

    # 분석하지 않는 통화가 지난 기간에 늦게 들어와도 통화 수가 달라졌으니 다시 만든다.
    await seed_call(
        database, parent_id, child_id, kst(2026, 8, 9, 10), talk_seconds=60,
        state=CallState.ANALYSIS_EXCLUDED.value, recording=False,
    )
    again = await report(database, parent_id, "MONTHLY", AUGUST)
    assert aware_datetime(again["issuedAt"]) > aware_datetime(fresh["issuedAt"])
    assert again["callStats"] == {"callCount": 2, "totalDurationSec": 360}
    assert [day["date"] for day in again["callDays"]] == ["2026-08-04", "2026-08-09"]


@pytest.mark.asyncio
async def test_current_period_snapshot_is_reused_until_a_new_call_ends(database: Database) -> None:
    parent_id, child_id = await seed_family(database)
    week_start, _ = period_bounds("WEEKLY", None)
    # 이번 주 월요일 서울 0시: 언제 돌려도 이번 주 안의 지나간 시각.
    monday = datetime.combine(week_start, time.min, REPORT_TIMEZONE).astimezone(UTC)
    await seed_call(
        database, parent_id, child_id, monday, talk_seconds=300,
        state=CallState.ANALYSIS_EXCLUDED.value, recording=False,
    )
    first = await report(database, parent_id, "WEEKLY", None)
    assert first["callStats"] == {"callCount": 1, "totalDurationSec": 300}
    same = await report(database, parent_id, "WEEKLY", None)
    assert aware_datetime(same["issuedAt"]) == aware_datetime(first["issuedAt"])

    # 새로 끝난 통화가 아직 분석 중(리포트 통화 상태가 아님)이어도 통화 수가 바뀌었으니 다시 만든다.
    await seed_call(
        database, parent_id, child_id, monday, talk_seconds=120,
        state=CallState.PROCESSING.value,
    )
    again = await report(database, parent_id, "WEEKLY", None)
    assert aware_datetime(again["issuedAt"]) > aware_datetime(first["issuedAt"])
    assert again["analyzedCallCount"] == 0
    assert again["callDays"] == [
        {"date": week_start.isoformat(), "callCount": 2, "durationSec": 420, "signal": False}
    ]


def test_report_api_returns_call_stats_for_both_periods(client: TestClient) -> None:
    child_token, child, _, parent = onboard_family(client)
    ended = kst(2026, 8, 12, 0, 30)  # 서울 0~9시(UTC 로는 전날)

    async def seed() -> None:
        async with client.app.state.container.database.sessions() as session:
            session.add(CallRecord(
                parent_id=parent["id"], child_id=child["id"], room_name="api-calendar",
                state=CallState.ANALYSIS_EXCLUDED.value, recording_enabled=False,
                accepted_at=ended - timedelta(seconds=120), ended_at=ended, duration_sec=120,
            ))
            await session.commit()

    client.portal.call(seed)
    for period in ("WEEKLY", "MONTHLY"):
        response = client.get(
            f"/v1/parents/{parent['id']}/reports?period={period}&date=2026-08-15",
            headers=auth(child_token),
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["callStats"] == {"callCount": 1, "totalDurationSec": 120}
        assert body["callDays"] == [
            {"date": "2026-08-12", "callCount": 1, "durationSec": 120, "signal": False}
        ]
