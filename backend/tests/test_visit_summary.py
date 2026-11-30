from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

from fastapi.testclient import TestClient

from app.models import (
    CallRecord,
    CallState,
    ChangeSignal,
    FamilyShare,
    HealthExtraction,
    ParentProfile,
    RepeatEvent,
    SymptomNote,
)
from app.services.reports import REPORT_TIMEZONE, VISIT_DISCLAIMER
from tests.conftest import auth, create_user
from tests.test_api_flow import onboard_family
from tests.test_billing import end_trial, run_db


def today():
    return datetime.now(REPORT_TIMEZONE).date()


def day(days_ago: int) -> str:
    return (today() - timedelta(days=days_ago)).isoformat()


def at(days_ago: int, hour: int, minute: int = 0) -> datetime:
    """서울 기준 days_ago 일 전 hour:minute(UTC 로 바꿔서)."""
    return datetime.combine(
        today() - timedelta(days=days_ago), time(hour, minute), REPORT_TIMEZONE
    ).astimezone(UTC)


def noon(days_ago: int) -> datetime:
    return at(days_ago, 12)


def summary(client: TestClient, token: str, subject_id: str, query: str = ""):
    return client.get(f"/v1/parents/{subject_id}/visit-summary{query}", headers=auth(token))


def seed_call(
    client: TestClient, parent_id: str, child_id: str, ended_at: datetime, *,
    state: str = CallState.ANALYZED.value, talk_seconds: int | None = 600,
    extraction: dict | None = None, signals: tuple[dict, ...] = (), repeats: int = 0,
) -> str:
    """talk_seconds 가 None 이면 받지 않은 통화."""

    async def work(session):
        call = CallRecord(
            parent_id=parent_id, child_id=child_id, room_name=f"visit-{ended_at.timestamp()}",
            state=state, recording_enabled=state == CallState.ANALYZED.value,
            ended_at=ended_at, duration_sec=talk_seconds or 0,
            accepted_at=ended_at - timedelta(seconds=talk_seconds) if talk_seconds else None,
        )
        session.add(call)
        await session.flush()
        if extraction is not None:
            session.add(HealthExtraction(call_id=call.id, parse_status="OK", **extraction))
        for fields in signals:
            session.add(ChangeSignal(
                parent_id=parent_id, call_id=call.id, metric="PAUSE_RATIO",
                time_slot="MORNING", **({"observed_at": ended_at} | fields),
            ))
        for index in range(repeats):
            session.add(RepeatEvent(
                call_id=call.id, start_ms=index * 1000, end_ms=index * 1000 + 500,
                category="REASK", matched_text="뭐라고?", rule_id="r", confidence=0.9,
                rule_version="v1",
            ))
        return call.id

    return run_db(client, work)


def test_summary_collects_saved_values_newest_first(client: TestClient) -> None:
    child_token, child, parent_token, parent = onboard_family(client)
    ids = (parent["id"], child["id"])

    async def profile(session):
        session.add(ParentProfile(parent_id=parent["id"], conditions=["FORGETFULNESS"]))

    run_db(client, profile)
    older = seed_call(
        client, *ids, noon(2), talk_seconds=840, repeats=2,
        extraction={"symptom": "요즘 기침이 좀 나네", "sleep": "잘 잤어"},
        signals=(
            {"promoted": True, "summary_text": "말 사이 쉼이 4주째 길어지고 있어요"},
            # 급성인데 급성 문장이 없으면 요약 문장을 쓴다. 같은 통화 안에서는 나중 신호부터.
            {"acute": True, "summary_text": "기침 횟수 2주 연속 변화",
             "observed_at": noon(2) + timedelta(minutes=5)},
        ),
    )
    newer = seed_call(
        client, *ids, noon(1), talk_seconds=420, repeats=1,
        extraction={"symptom": "머리가 아파", "safety_notice": "응급 안내 문구"},
        signals=(
            # 급성이면 급성 문장이 먼저다.
            {"acute": True, "acute_text": "말 속도가 평소와 달라요", "summary_text": "요약"},
            # 문장이 없는 신호, promoted·acute 가 아닌 신호는 빠진다.
            {"promoted": True},
            {"summary_text": "평소 범위"},
        ),
    )
    # 녹음을 끈 짧은 통화: 통화 수에는 들고, 분석 수와 이야기에는 들지 않는다. 응급 안내는 남는다.
    short_end = at(0, 0)  # 오늘 서울 0시: 언제 돌려도 지나간 오늘 시각
    seed_call(
        client, *ids, short_end, talk_seconds=30,
        state=CallState.ANALYSIS_EXCLUDED.value,
        extraction={"symptom": "빠져야 함", "safety_notice": "짧은 통화 응급 안내"},
    )
    seed_call(  # 받지 않은 통화
        client, *ids, noon(1) + timedelta(hours=1), talk_seconds=None,
        state=CallState.ANALYSIS_EXCLUDED.value,
    )
    old = seed_call(client, *ids, noon(40), talk_seconds=100, extraction={"medication": "혈압약"})
    written = client.post(
        f"/v1/parents/{parent['id']}/symptom-notes", headers=auth(child_token),
        json={"observedOn": day(3), "category": "SLEEP", "text": "밤에 두세 번 깬다고 하심"},
    )
    assert written.status_code == 201, written.text
    # 기간(30일) 바로 밖 메모는 빠진다.
    outside = client.post(
        f"/v1/parents/{parent['id']}/symptom-notes", headers=auth(child_token),
        json={"observedOn": day(30), "category": "MEMORY", "text": "기간 밖"},
    )
    assert outside.status_code == 201, outside.text

    response = summary(client, child_token, parent["id"])
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {
        "parentId", "from", "to", "days", "generatedAt", "conditions", "callStats", "signals",
        "items", "notes", "repeatCount", "safetyNotices", "disclaimer",
    }
    assert (body["parentId"], body["days"]) == (parent["id"], 30)
    assert (body["from"], body["to"]) == (day(29), day(0))
    assert datetime.fromisoformat(body["generatedAt"]).tzinfo is not None
    assert body["conditions"] == ["FORGETFULNESS"]
    assert body["callStats"] == {
        "callCount": 3, "totalDurationSec": 840 + 420 + 30, "analyzedCallCount": 2,
    }
    assert body["signals"] == [
        {"date": day(1), "text": "말 속도가 평소와 달라요", "acute": True},
        {"date": day(2), "text": "기침 횟수 2주 연속 변화", "acute": True},
        {"date": day(2), "text": "말 사이 쉼이 4주째 길어지고 있어요", "acute": False},
    ]
    assert body["items"] == {
        "symptom": [
            {"date": day(1), "text": "머리가 아파", "callId": newer},
            {"date": day(2), "text": "요즘 기침이 좀 나네", "callId": older},
        ],
        "medication": [],
        "sleep": [{"date": day(2), "text": "잘 잤어", "callId": older}],
        "activity": [],
    }
    assert body["notes"] == [
        {"date": day(3), "category": "SLEEP", "text": "밤에 두세 번 깬다고 하심",
         "authorName": "김철수"},
    ]
    assert body["repeatCount"] == 3
    assert body["safetyNotices"] == [
        {"date": day(0), "text": "짧은 통화 응급 안내"},
        {"date": day(1), "text": "응급 안내 문구"},
    ]
    assert body["disclaimer"] == VISIT_DISCLAIMER

    # 기간을 넓히면 40일 전 통화도 들어간다. 본인도 자기 요약을 본다.
    wide = summary(client, parent_token, parent["id"], "?days=90").json()
    assert (wide["from"], wide["days"]) == (day(89), 90)
    assert wide["callStats"]["callCount"] == 4
    assert wide["callStats"]["analyzedCallCount"] == 3
    assert wide["items"]["medication"] == [{"date": day(40), "text": "혈압약", "callId": old}]
    assert [note["date"] for note in wide["notes"]] == [day(3), day(30)]
    assert summary(client, child_token, parent["id"], "?days=14").json()["from"] == day(13)


def test_items_and_notes_are_capped_newest_first(client: TestClient) -> None:
    child_token, child, _, parent = onboard_family(client)
    for days_ago in range(25):
        seed_call(
            client, parent["id"], child["id"], noon(days_ago + 1),
            extraction={"activity": f"산책 {days_ago}"},
        )

    async def notes(session):
        for days_ago in range(32):
            session.add(SymptomNote(
                parent_id=parent["id"], author_id=child["id"], observed_on=today()
                - timedelta(days=days_ago), category="OTHER", text=f"메모 {days_ago}",
            ))

    run_db(client, notes)
    body = summary(client, child_token, parent["id"]).json()
    activity = body["items"]["activity"]
    assert len(activity) == 20
    assert [item["text"] for item in activity[:2]] == ["산책 0", "산책 1"]
    assert activity[-1]["text"] == "산책 19"
    # 기간(30일) 안 메모만, 최신순 최대 30개.
    assert len(body["notes"]) == 30
    assert body["notes"][0]["text"] == "메모 0"
    assert body["notes"][-1]["text"] == "메모 29"


def test_period_starts_at_seoul_midnight(client: TestClient) -> None:
    # 기간 첫날 서울 0시 30분(UTC 로는 전날)에 끝난 통화는 들고, 그 전날 23시 30분 통화는 빠진다.
    child_token, child, _, parent = onboard_family(client)
    first = seed_call(
        client, parent["id"], child["id"], at(29, 0, 30), talk_seconds=60,
        extraction={"symptom": "첫날 이야기"},
    )
    seed_call(
        client, parent["id"], child["id"], at(30, 23, 30), talk_seconds=60,
        extraction={"symptom": "전날 이야기"},
    )
    body = summary(client, child_token, parent["id"]).json()
    assert body["from"] == day(29)
    assert body["callStats"] == {"callCount": 1, "totalDurationSec": 60, "analyzedCallCount": 1}
    assert body["items"]["symptom"] == [{"date": day(29), "text": "첫날 이야기", "callId": first}]


def test_empty_summary(client: TestClient) -> None:
    token, user = create_user(client, "01044445555", "PARENT", "혼자")
    body = summary(client, token, user["id"]).json()
    assert body["conditions"] == []
    assert body["callStats"] == {"callCount": 0, "totalDurationSec": 0, "analyzedCallCount": 0}
    assert body["signals"] == body["notes"] == body["safetyNotices"] == []
    assert body["items"] == {"symptom": [], "medication": [], "sleep": [], "activity": []}
    assert body["repeatCount"] == 0


def test_days_must_be_two_weeks_a_month_or_three_months(client: TestClient) -> None:
    child_token, _, _, parent = onboard_family(client)
    for query in ("?days=7", "?days=31", "?days=0", "?days=abc"):
        response = summary(client, child_token, parent["id"], query)
        assert (response.status_code, response.json()["code"]) == (422, "VALIDATION_ERROR"), query
    for days in (14, 30, 90):
        assert summary(client, child_token, parent["id"], f"?days={days}").status_code == 200


def test_access_follows_report_sharing_and_premium(client: TestClient) -> None:
    child_token, child, parent_token, parent = onboard_family(client)
    outsider_token, _ = create_user(client, "01066667777", "CHILD", "남")
    path = f"/v1/parents/{parent['id']}/visit-summary"
    assert client.get(path).status_code == 401
    assert summary(client, outsider_token, parent["id"]).status_code == 403
    written = client.post(
        f"/v1/parents/{parent['id']}/symptom-notes", headers=auth(parent_token),
        json={"observedOn": day(0), "category": "MEAL", "text": "입맛이 없어요"},
    )
    assert written.status_code == 201, written.text
    assert len(summary(client, child_token, parent["id"]).json()["notes"]) == 1

    async def hide_timeline(session):
        session.add(FamilyShare(owner_id=parent["id"], viewer_id=child["id"], timeline=False))

    run_db(client, hide_timeline)
    # 요약은 리포트 공유 범위를 따르고(타임라인만 끄면 200), 가족이 적은 메모만
    # 타임라인 범위로 가린다.
    hidden_notes = summary(client, child_token, parent["id"])
    assert hidden_notes.status_code == 200
    assert hidden_notes.json()["notes"] == []
    # 본인은 언제나 자기 메모를 본다.
    assert len(summary(client, parent_token, parent["id"]).json()["notes"]) == 1

    async def hide_report(session):
        share = await session.get(FamilyShare, (parent["id"], child["id"]))
        share.report = False

    run_db(client, hide_report)
    hidden = summary(client, child_token, parent["id"])
    assert (hidden.status_code, hidden.json()["code"]) == (403, "SCOPE_DENIED")

    # 결제가 켜지고 체험이 끝난 무료 가족은 402.
    end_trial(client, child["id"], parent["id"])
    locked = summary(client, parent_token, parent["id"])
    assert locked.status_code == 402
    assert locked.json()["code"] == "PREMIUM_REQUIRED"
