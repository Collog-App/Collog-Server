from __future__ import annotations

import calendar
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    AcousticFeature,
    Baseline,
    CallRecord,
    ChangeSignal,
    HealthExtraction,
    ParentProfile,
    RepeatEvent,
    Report,
    SymptomNote,
    User,
)
from app.services.signals import signal_to_dict

DISCLAIMER = "이 리포트는 의료 진단이 아니며 건강 변화 참고용입니다."
ADVISORY = "변화가 지속되거나 불편함이 있으면 의료진과 상담해보세요."
VISIT_DISCLAIMER = (
    "이 요약은 의료 진단이 아니며, 가족 통화에서 나온 말을 날짜별로 모은 참고 자료예요."
)
# 진료 전 요약에 넣는 통화 이야기(범주마다)·직접 기록 수
VISIT_ITEMS_PER_CATEGORY = 20
VISIT_NOTES_LIMIT = 30


# 「이번 주」는 사용자가 사는 날짜 기준이다. 통화 시간대(MORNING/AFTERNOON_EVENING)도
# 같은 기준으로 판정한다(api.py). 기간 경계와 조회 범위가 서로 다른 타임존을 쓰면
# 한국처럼 UTC보다 앞선 지역에서 자정~오전 9시 사이에 이번 주 통화가 통째로 빠진다.
REPORT_TIMEZONE = ZoneInfo("Asia/Seoul")


def period_bounds(period: str, target: date | None) -> tuple[date, date]:
    target = target or datetime.now(REPORT_TIMEZONE).date()
    if period == "WEEKLY":
        start = target - timedelta(days=target.weekday())
        return start, start + timedelta(days=6)
    last_day = calendar.monthrange(target.year, target.month)[1]
    return target.replace(day=1), target.replace(day=last_day)


# 리포트에 넣는 통화. 분석에서 빠진 짧은 통화(ANALYSIS_EXCLUDED)의 응급 안내도 보인다.
REPORT_CALL_STATES = ("ANALYZED", "ANALYSIS_EXCLUDED")


async def safety_notices_for(
    session: AsyncSession, calls: Sequence[CallRecord]
) -> list[dict[str, Any]]:
    """통화들의 응급 안내 `{callId, observedAt(통화 끝난 시각), text}`, 최근 통화부터.

    응급 안내는 분석에서 빠진 짧은 통화에도 남는다(pipeline). 리포트와 응급 안내 API 가 같이 쓴다.
    """
    if not calls:
        return []
    notice_rows = list(
        await session.scalars(
            select(HealthExtraction).where(
                HealthExtraction.call_id.in_([call.id for call in calls]),
                HealthExtraction.safety_notice.is_not(None),
            )
        )
    )
    ended_at_by_call = {call.id: call.ended_at for call in calls}
    return [
        {
            "callId": row.call_id,
            "observedAt": aware_datetime(ended_at_by_call[row.call_id]).isoformat(),
            "text": row.safety_notice,
        }
        for row in sorted(
            notice_rows,
            # 스냅샷과 비교하므로 같은 시각이어도 순서가 매번 같아야 한다.
            key=lambda row: (aware_datetime(ended_at_by_call[row.call_id]), row.call_id),
            reverse=True,
        )
    ]


async def recent_safety_notices(
    session: AsyncSession, parent_id: str, since: datetime
) -> list[dict[str, Any]]:
    """since(UTC) 뒤에 끝난 통화의 응급 안내. 리포트와 같은 통화·같은 모양·같은 순서."""
    calls = (
        await session.scalars(
            select(CallRecord).where(
                CallRecord.parent_id == parent_id,
                CallRecord.ended_at >= since.astimezone(UTC),
                CallRecord.state.in_(REPORT_CALL_STATES),
            )
        )
    ).all()
    return await safety_notices_for(session, calls)


def seoul_date(value: datetime) -> date:
    return aware_datetime(value).astimezone(REPORT_TIMEZONE).date()


def call_length(call: CallRecord) -> int:
    """통화 길이(초). 통화 응답의 durationSec 과 같은 값, 비어 있으면 받은 뒤~끝."""
    if call.duration_sec is not None:
        return call.duration_sec
    elapsed = aware_datetime(call.ended_at) - aware_datetime(call.accepted_at)
    return max(0, round(elapsed.total_seconds()))


async def connected_calls(
    session: AsyncSession, parent_id: str, start_dt: datetime, end_dt: datetime
) -> list[CallRecord]:
    """받은(연결된) 통화 중 [start_dt, end_dt) 에 끝난 것. 녹음·분석 여부와 상관없이 센다."""
    return list(
        await session.scalars(
            select(CallRecord).where(
                CallRecord.parent_id == parent_id,
                CallRecord.accepted_at.is_not(None),
                CallRecord.ended_at >= start_dt,
                CallRecord.ended_at < end_dt,
            )
        )
    )


def call_stats(calls: Sequence[CallRecord]) -> dict[str, int]:
    return {
        "callCount": len(calls),
        "totalDurationSec": sum(call_length(call) for call in calls),
    }


async def call_days(session: AsyncSession, calls: Sequence[CallRecord]) -> list[dict[str, Any]]:
    """통화가 끝난 서울 날짜별 통화 수·길이와 그날 통화에 promoted·acute 신호가 있었는지.

    통화가 없는 날은 넣지 않고, 날짜 오름차순.
    """
    signal_call_ids: set[str] = set()
    if calls:
        signal_call_ids = set(
            await session.scalars(
                select(ChangeSignal.call_id).where(
                    ChangeSignal.call_id.in_([call.id for call in calls]),
                    or_(ChangeSignal.promoted.is_(True), ChangeSignal.acute.is_(True)),
                )
            )
        )
    days: dict[str, dict[str, Any]] = {}
    for call in calls:
        day = seoul_date(call.ended_at).isoformat()
        entry = days.setdefault(
            day, {"date": day, "callCount": 0, "durationSec": 0, "signal": False}
        )
        entry["callCount"] += 1
        entry["durationSec"] += call_length(call)
        entry["signal"] = entry["signal"] or call.id in signal_call_ids
    return [days[day] for day in sorted(days)]


async def visit_summary(
    session: AsyncSession, parent_id: str, days: int, *, include_notes: bool = True
) -> dict[str, Any]:
    """진료 전 1페이지 요약. 오늘(서울)까지 days 일 동안 이미 저장된 값만 모은다(LLM 호출 없음).

    통화는 리포트와 같은 기준(REPORT_CALL_STATES, 통화 수는 받은 통화 전부)이다. 목록은 모두 최신순.
    """
    to_date = datetime.now(REPORT_TIMEZONE).date()
    from_date = to_date - timedelta(days=days - 1)
    start_dt = datetime.combine(
        from_date, datetime.min.time(), tzinfo=REPORT_TIMEZONE
    ).astimezone(UTC)
    end_dt = datetime.combine(
        to_date + timedelta(days=1), datetime.min.time(), tzinfo=REPORT_TIMEZONE
    ).astimezone(UTC)
    connected = await connected_calls(session, parent_id, start_dt, end_dt)
    calls = sorted(
        await session.scalars(
            select(CallRecord).where(
                CallRecord.parent_id == parent_id,
                CallRecord.ended_at >= start_dt,
                CallRecord.ended_at < end_dt,
                CallRecord.state.in_(REPORT_CALL_STATES),
            )
        ),
        # 같은 시각이어도 순서가 매번 같게 ID 로 가른다.
        key=lambda call: (aware_datetime(call.ended_at), call.id),
        reverse=True,
    )
    order = {call.id: index for index, call in enumerate(calls)}
    day_of = {call.id: seoul_date(call.ended_at).isoformat() for call in calls}
    analyzed_ids = [call.id for call in calls if call.state == "ANALYZED"]
    extractions = []
    signals = []
    repeat_count = 0
    if analyzed_ids:
        extractions = sorted(
            await session.scalars(
                select(HealthExtraction).where(HealthExtraction.call_id.in_(analyzed_ids))
            ),
            key=lambda row: order[row.call_id],
        )
        signals = sorted(
            await session.scalars(
                select(ChangeSignal).where(
                    ChangeSignal.call_id.in_(analyzed_ids),
                    or_(ChangeSignal.promoted.is_(True), ChangeSignal.acute.is_(True)),
                )
            ),
            # 최근 통화부터, 한 통화 안에서는 나중 신호부터(같은 시각이면 ID 로 가른다).
            key=lambda row: (-order[row.call_id], aware_datetime(row.observed_at), row.id),
            reverse=True,
        )
        repeat_count = await session.scalar(
            select(func.count())
            .select_from(RepeatEvent)
            .where(RepeatEvent.call_id.in_(analyzed_ids))
        )
    note_rows = []
    if include_notes:
        note_rows = (
            await session.execute(
                select(SymptomNote, User)
                .join(User, User.id == SymptomNote.author_id)
                .where(
                    SymptomNote.parent_id == parent_id,
                    SymptomNote.observed_on >= from_date,
                    SymptomNote.observed_on <= to_date,
                )
                .order_by(SymptomNote.observed_on.desc(), SymptomNote.created_at.desc())
                .limit(VISIT_NOTES_LIMIT)
            )
        ).all()
    profile = await session.get(ParentProfile, parent_id)
    return {
        "parentId": parent_id,
        "from": from_date.isoformat(),
        "to": to_date.isoformat(),
        "days": days,
        "generatedAt": datetime.now(UTC).isoformat(),
        "conditions": profile.conditions if profile else [],
        "callStats": {**call_stats(connected), "analyzedCallCount": len(analyzed_ids)},
        "signals": [
            {"date": day_of[row.call_id], "text": text, "acute": row.acute}
            for row in signals
            if (text := (row.acute and row.acute_text) or row.summary_text)
        ],
        "items": {
            field: [
                {"date": day_of[row.call_id], "text": value, "callId": row.call_id}
                for row in extractions
                if (value := getattr(row, field))
            ][:VISIT_ITEMS_PER_CATEGORY]
            for field in ("symptom", "medication", "sleep", "activity")
        },
        "notes": [
            {
                "date": note.observed_on.isoformat(),
                "category": note.category,
                "text": note.text,
                "authorName": author.display_name,
            }
            for note, author in note_rows
        ],
        "repeatCount": repeat_count,
        "safetyNotices": [
            {"date": day_of[notice["callId"]], "text": notice["text"]}
            for notice in await safety_notices_for(session, calls)
        ],
        "disclaimer": VISIT_DISCLAIMER,
    }


class ReportService:
    async def get_or_issue(
        self, session: AsyncSession, parent_id: str, period: str, target: date | None
    ) -> dict[str, Any]:
        from_date, to_date = period_bounds(period, target)
        # 경계는 사용자 기준 날짜로 잡고, 조회는 UTC로 바꿔서 한다. `ended_at`이 UTC로
        # 저장되기도 하고, SQLite 드라이버는 바인딩된 값의 오프셋을 변환하지 않고 버리므로
        # 여기서 직접 맞춰두지 않으면 개발용 SQLite에서 하루치가 어긋난다.
        start_dt = datetime.combine(
            from_date, datetime.min.time(), tzinfo=REPORT_TIMEZONE
        ).astimezone(UTC)
        end_dt = datetime.combine(
            to_date + timedelta(days=1), datetime.min.time(), tzinfo=REPORT_TIMEZONE
        ).astimezone(UTC)
        calls = (
            await session.scalars(
                select(CallRecord).where(
                    CallRecord.parent_id == parent_id,
                    CallRecord.ended_at >= start_dt,
                    CallRecord.ended_at < end_dt,
                    CallRecord.state.in_(REPORT_CALL_STATES),
                )
            )
        ).all()
        existing = await session.scalar(
            select(Report)
            .where(
                Report.parent_id == parent_id,
                Report.period == period,
                Report.from_date == from_date,
                Report.to_date == to_date,
            )
            .order_by(Report.issued_at.desc())
            .limit(1)
        )
        latest_call_at = max(
            (aware_datetime(call.ended_at) for call in calls if call.ended_at), default=None
        )
        analyzed_ids = [call.id for call in calls if call.state == "ANALYZED"]
        safety_notices = await safety_notices_for(session, calls)
        # 통화 수·달력은 분석 여부와 상관없이 받은 통화를 모두 센다(녹음을 끈 통화도 통화한 날).
        connected = await connected_calls(session, parent_id, start_dt, end_dt)
        stats = call_stats(connected)
        days = await call_days(session, connected)
        # 분석은 통화가 끝나고 몇 분 뒤에 끝난다. 그 사이에 만든 스냅샷은 종료 시각만 보면
        # 최신으로 보이므로, 분석된 통화 수나 응급 안내가 달라졌으면(지난 기간도) 다시 만든다.
        # 통화 수·달력이 없거나(그 칸이 생기기 전 스냅샷) 달라졌을 때도 다시 만든다.
        if (
            existing
            and existing.snapshot.get("analyzedCallCount") == len(analyzed_ids)
            and existing.snapshot.get("safetyNotices", []) == safety_notices
            and existing.snapshot.get("callStats") == stats
            and existing.snapshot.get("callDays") == days
            and (
                to_date < date.today()
                or latest_call_at is None
                or latest_call_at <= aware_datetime(existing.issued_at)
            )
        ):
            # safetyNotices가 생기기 전에 만든 스냅샷도 같은 모양으로 준다.
            return {"safetyNotices": [], **existing.snapshot, "issuedAt": existing.issued_at}
        extractions = []
        features = []
        signals = []
        repeat_events = []
        if analyzed_ids:
            extractions = list(
                await session.scalars(
                    select(HealthExtraction).where(HealthExtraction.call_id.in_(analyzed_ids))
                )
            )
            features = list(
                await session.scalars(
                    select(AcousticFeature)
                    .where(
                        AcousticFeature.call_id.in_(analyzed_ids), AcousticFeature.status == "OK"
                    )
                    # 추이 그래프는 이 순서 그대로 선을 잇는다. 정렬하지 않으면 DB가 주는
                    # 순서를 따라가면서 선이 시간을 거슬러 꺾인다.
                    .order_by(AcousticFeature.observed_at)
                )
            )
            signals = list(
                await session.scalars(
                    select(ChangeSignal).where(ChangeSignal.call_id.in_(analyzed_ids))
                )
            )
            repeat_events = list(
                await session.scalars(
                    select(RepeatEvent).where(RepeatEvent.call_id.in_(analyzed_ids))
                )
            )
        # 기준선 행은 지표 × 시간대 × 종류로 항상 만들어지지만(signals.rebuild_baselines),
        # 그중에는 통화를 아무리 쌓아도 채워질 수 없는 것이 섞인다. 부모가 한 번도 통화하지
        # 않은 시간대, 그리고 측정 자체가 불가능한 지표(예: 감지기 미검증인 기침)가 그렇다.
        # 그런 행까지 "수집 중"으로 세면 리포트가 영영 READY가 되지 않으므로, 표본이 실제로
        # 들어오고 있는 기준선만 남은 수집 대상으로 본다.
        fillable = (
            select(AcousticFeature.metric, CallRecord.time_slot)
            .join(CallRecord, CallRecord.id == AcousticFeature.call_id)
            .where(
                CallRecord.parent_id == parent_id,
                AcousticFeature.status == "OK",
                AcousticFeature.value.is_not(None),
            )
            .distinct()
            .subquery()
        )
        collecting = await session.scalar(
            select(Baseline)
            .join(
                fillable,
                (Baseline.metric == fillable.c.metric)
                & (Baseline.time_slot == fillable.c.time_slot),
            )
            .where(Baseline.parent_id == parent_id, Baseline.status == "COLLECTING")
            .limit(1)
        )
        state = "EMPTY" if not calls else "BASELINE_COLLECTING" if collecting else "READY"
        conversation_items = {
            field: [value for row in extractions if (value := getattr(row, field))]
            for field in ("symptom", "medication", "activity", "sleep")
        }
        trends: dict[str, list[dict[str, Any]]] = {}
        for feature in features:
            trends.setdefault(feature.metric, []).append(
                {"date": feature.observed_at.date().isoformat(), "value": feature.value}
            )
        promoted = [signal_to_dict(item) for item in signals if item.promoted]
        acute = [signal_to_dict(item) for item in signals if item.acute]
        issued_at = datetime.now(UTC)
        snapshot = {
            "parentId": parent_id,
            "period": period,
            "from": from_date.isoformat(),
            "to": to_date.isoformat(),
            "state": state,
            "emptyMessage": "이번 기간에 분석된 통화가 없어요" if state == "EMPTY" else None,
            "disclaimer": DISCLAIMER,
            "advisory": ADVISORY if promoted else None,
            "promotedSignals": promoted,
            "acuteSignals": acute,
            "conversationItems": conversation_items,
            "repeatObservation": {
                "count": len(repeat_events),
                "callsWithRepeat": len({item.call_id for item in repeat_events}),
                "label": f"되묻는 표현 {len(repeat_events)}회",
                "ruleVersion": repeat_events[0].rule_version if repeat_events else None,
            },
            "acousticTrends": [
                {"metric": metric, "points": points} for metric, points in trends.items()
            ],
            "analyzedCallCount": len(analyzed_ids),
            "safetyNotices": safety_notices,
            "callStats": stats,
            "callDays": days,
        }
        session.add(
            Report(
                parent_id=parent_id,
                period=period,
                from_date=from_date,
                to_date=to_date,
                state=state,
                snapshot=snapshot,
                issued_at=issued_at,
            )
        )
        await session.commit()
        return {**snapshot, "issuedAt": issued_at}


def aware_datetime(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)
