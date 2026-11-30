from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.models import FamilyShare, SymptomNote
from app.routes.symptom_notes import LIST_LIMIT, one_year_before
from app.services.reports import REPORT_TIMEZONE
from tests.conftest import auth, create_user
from tests.test_api_flow import onboard_family
from tests.test_family_symmetric import accept, invite

CONSENT_MESSAGE = "통화 분석에 동의한 가족만 건강 메모를 남길 수 있어요"


def today():
    return datetime.now(REPORT_TIMEZONE).date()


def post_note(client: TestClient, token: str, subject_id: str, **fields):
    body = {"observedOn": today().isoformat(), "category": "SYMPTOM", "text": "기침을 하셨어요"}
    return client.post(
        f"/v1/parents/{subject_id}/symptom-notes", headers=auth(token), json=body | fields
    )


def notes(client: TestClient, token: str, subject_id: str, query: str = "") -> list[dict]:
    response = client.get(f"/v1/parents/{subject_id}/symptom-notes{query}", headers=auth(token))
    assert response.status_code == 200, response.text
    return response.json()["notes"]


def run_db(client: TestClient, work):
    async def runner():
        async with client.app.state.container.database.sessions() as session:
            result = await work(session)
            await session.commit()
            return result

    return client.portal.call(runner)


def stored(client: TestClient) -> list[SymptomNote]:
    async def work(session):
        return list(await session.scalars(select(SymptomNote)))

    return run_db(client, work)


def test_family_member_writes_and_everyone_reads_in_date_order(client: TestClient) -> None:
    child_token, child, parent_token, parent = onboard_family(client)
    created = post_note(client, child_token, parent["id"], text="  무릎이 아프다고 하셨어요  ")
    assert created.status_code == 201, created.text
    note = created.json()
    assert set(note) == {
        "id", "parentId", "authorId", "authorName", "observedOn", "category", "text",
        "createdAt", "mine",
    }
    assert (note["parentId"], note["authorId"], note["authorName"]) == (
        parent["id"], child["id"], "김철수",
    )
    assert (note["observedOn"], note["category"], note["text"], note["mine"]) == (
        today().isoformat(), "SYMPTOM", "무릎이 아프다고 하셨어요", True,
    )
    assert datetime.fromisoformat(note["createdAt"]).tzinfo is not None

    older = post_note(
        client, parent_token, parent["id"], category="SLEEP", text="밤에 두 번 깼어요",
        observedOn=(today() - timedelta(days=3)).isoformat(),
    ).json()
    latest_today = post_note(client, parent_token, parent["id"], category="MEAL", text="죽").json()

    # 일이 있었던 날 내림차순, 같은 날이면 나중에 쓴 것이 먼저.
    seen_by_parent = notes(client, parent_token, parent["id"])
    assert [item["id"] for item in seen_by_parent] == [latest_today["id"], note["id"], older["id"]]
    assert [item["mine"] for item in seen_by_parent] == [True, False, True]
    seen_by_child = notes(client, child_token, parent["id"])
    assert [item["mine"] for item in seen_by_child] == [False, True, False]
    assert seen_by_child[0]["authorName"] == "김순자"

    since = (today() - timedelta(days=1)).isoformat()
    until = (today() - timedelta(days=2)).isoformat()
    assert [item["id"] for item in notes(client, child_token, parent["id"], f"?from={since}")] == [
        latest_today["id"], note["id"],
    ]
    assert [item["id"] for item in notes(client, child_token, parent["id"], f"?to={until}")] == [
        older["id"],
    ]
    # 다른 사람의 메모 목록에는 섞이지 않는다.
    assert notes(client, child_token, child["id"]) == []


def test_access_follows_family_and_timeline_sharing(client: TestClient) -> None:
    child_token, child, parent_token, parent = onboard_family(client)
    outsider_token, _ = create_user(client, "01055556666", "CHILD", "남")
    path = f"/v1/parents/{parent['id']}/symptom-notes"

    assert client.get(path).status_code == 401
    assert client.get(path, headers=auth(outsider_token)).status_code == 403
    assert post_note(client, outsider_token, parent["id"]).status_code == 403

    async def hide_report(session):
        session.add(FamilyShare(owner_id=parent["id"], viewer_id=child["id"], report=False))

    run_db(client, hide_report)
    # 리포트 공유만 끄면 직접 기록은 그대로다.
    assert client.get(path, headers=auth(child_token)).status_code == 200
    assert post_note(client, child_token, parent["id"]).status_code == 201

    async def hide_timeline(session):
        share = await session.get(FamilyShare, (parent["id"], child["id"]))
        share.timeline = False

    run_db(client, hide_timeline)
    hidden = client.get(path, headers=auth(child_token))
    assert (hidden.status_code, hidden.json()["code"]) == (403, "SCOPE_DENIED")
    assert post_note(client, child_token, parent["id"]).status_code == 403
    # 본인은 언제나 본다.
    assert len(notes(client, parent_token, parent["id"])) == 1


def test_both_subject_and_author_must_have_consented(client: TestClient) -> None:
    child_token, child, parent_token, parent = onboard_family(client)
    newcomer_token, newcomer = create_user(client, "01077778888", "CHILD", "막내")
    assert accept(client, newcomer_token, invite(client, child_token, child["familyId"])["code"]
                  ).status_code == 200

    # 동의하지 않은 사람이 쓰거나, 동의하지 않은 사람에 대해 쓰면 409.
    for token, subject_id in (
        (newcomer_token, parent["id"]),
        (child_token, newcomer["id"]),
        (newcomer_token, newcomer["id"]),
    ):
        refused = post_note(client, token, subject_id)
        assert refused.status_code == 409, refused.text
        assert refused.json() == {"code": "CONFLICT", "message": CONSENT_MESSAGE}
    assert stored(client) == []
    # 읽기는 동의와 상관없다.
    assert notes(client, newcomer_token, parent["id"]) == []
    assert post_note(client, parent_token, parent["id"]).status_code == 201


def test_invalid_input_is_422(client: TestClient) -> None:
    child_token, _, _, parent = onboard_family(client)
    year_ago = one_year_before(today())
    for fields in (
        {"text": "   "},
        {"text": "가" * 201},
        {"category": "DIAGNOSIS"},
        {"observedOn": "2026-13-01"},
        {"observedOn": (today() + timedelta(days=1)).isoformat()},
        {"observedOn": (year_ago - timedelta(days=1)).isoformat()},
    ):
        response = post_note(client, child_token, parent["id"], **fields)
        assert response.status_code == 422, fields
        assert response.json()["code"] == "VALIDATION_ERROR"
    assert stored(client) == []
    for fields in ({"observedOn": year_ago.isoformat()}, {"text": "가" * 200}):
        assert post_note(client, child_token, parent["id"], **fields).status_code == 201
    # 길이는 앞뒤 공백을 지운 뒤 잰다.
    padded = post_note(client, child_token, parent["id"], text="  " + "가" * 200 + "\n ")
    assert padded.status_code == 201, padded.text
    assert padded.json()["text"] == "가" * 200
    too_long = post_note(client, child_token, parent["id"], text=" " + "가" * 201 + " ")
    assert too_long.status_code == 422
    for category in ("MEDICATION", "SLEEP", "MEAL", "MEMORY", "OTHER"):
        assert post_note(client, child_token, parent["id"], category=category).status_code == 201


def test_one_year_before_handles_leap_day() -> None:
    assert one_year_before(date(2028, 2, 29)) == date(2027, 2, 28)
    assert one_year_before(date(2026, 11, 30)) == date(2025, 11, 30)


def test_fifty_notes_a_day_per_subject(client: TestClient) -> None:
    child_token, child, parent_token, parent = onboard_family(client)
    # 하루는 서울 날짜다. 서울 0~9시는 UTC 로 전날이어도 오늘로 센다.
    start_of_today = datetime.combine(today(), time.min, REPORT_TIMEZONE).astimezone(UTC)

    async def fill(session):
        # 서울 어제 밤(오늘 0시 1분 전)에 남긴 메모는 오늘 상한에 들지 않는다.
        session.add(SymptomNote(
            parent_id=parent["id"], author_id=child["id"], observed_on=today(),
            category="OTHER", text="어제",
            created_at=start_of_today - timedelta(minutes=1),
        ))
        for index in range(49):
            session.add(SymptomNote(
                parent_id=parent["id"], author_id=child["id"], observed_on=today(),
                category="OTHER", text=f"메모 {index}",
                created_at=start_of_today + timedelta(seconds=index),
            ))

    run_db(client, fill)
    assert post_note(client, parent_token, parent["id"]).status_code == 201
    # 쓴 사람이 달라도 대상 한 사람 기준으로 센다.
    over = post_note(client, child_token, parent["id"])
    assert over.status_code == 429
    assert over.json() == {
        "code": "TOO_MANY_REQUESTS", "message": "건강 메모는 하루 50개까지 남길 수 있어요",
    }
    # 다른 대상은 따로 센다.
    assert post_note(client, child_token, child["id"]).status_code == 201


def test_only_the_author_can_delete(client: TestClient) -> None:
    child_token, _, parent_token, parent = onboard_family(client)
    note = post_note(client, child_token, parent["id"]).json()
    path = f"/v1/symptom-notes/{note['id']}"

    # 대상 본인이어도 남이 쓴 메모는 없는 것처럼 404.
    refused = client.delete(path, headers=auth(parent_token))
    assert (refused.status_code, refused.json()["code"]) == (404, "NOT_FOUND")
    assert client.delete("/v1/symptom-notes/missing", headers=auth(child_token)).status_code == 404
    assert client.delete(path).status_code == 401

    assert client.delete(path, headers=auth(child_token)).status_code == 204
    assert notes(client, parent_token, parent["id"]) == []
    assert client.delete(path, headers=auth(child_token)).status_code == 404


def test_account_deletion_removes_notes_about_and_by_the_person(client: TestClient) -> None:
    child_token, child, parent_token, parent = onboard_family(client)
    post_note(client, child_token, parent["id"], text="자녀가 부모에 대해")
    post_note(client, child_token, child["id"], text="자녀가 자기에 대해")
    post_note(client, parent_token, child["id"], text="부모가 자녀에 대해")
    kept = post_note(client, parent_token, parent["id"], text="부모가 자기에 대해").json()

    assert client.delete("/v1/account", headers=auth(child_token)).status_code == 204
    assert [note.id for note in stored(client)] == [kept["id"]]
    assert [item["text"] for item in notes(client, parent_token, parent["id"])] == [
        "부모가 자기에 대해"
    ]


def test_list_returns_the_newest_two_hundred(client: TestClient) -> None:
    child_token, child, _, parent = onboard_family(client)
    created = datetime.combine(today(), time.min, REPORT_TIMEZONE).astimezone(UTC)

    async def fill(session):
        for index in range(LIST_LIMIT + 5):
            session.add(SymptomNote(
                parent_id=parent["id"], author_id=child["id"],
                observed_on=today() - timedelta(days=index), category="OTHER",
                text=f"메모 {index}", created_at=created,
            ))

    run_db(client, fill)
    listed = notes(client, child_token, parent["id"])
    assert len(listed) == LIST_LIMIT == 200
    assert (listed[0]["text"], listed[-1]["text"]) == ("메모 0", "메모 199")
