from __future__ import annotations

import argparse
import asyncio
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, update

from app.config import Settings
from app.models import User
from scripts.apple_transfer import TransferError, exchange, prepare, status
from scripts.apple_transfer import run as run_command

TEAM_A = "AAAAAAAAAA"
TEAM_B = "BBBBBBBBBB"


def seed(client: TestClient, *rows: tuple[str | None, str | None]) -> list[str]:
    """(apple_subject, apple_transfer_sub) 마다 사용자를 만들고 내부 ID 를 돌려준다."""

    async def insert() -> list[str]:
        async with client.app.state.container.database.sessions() as session:
            users = [
                User(
                    role="CHILD", name="사용자", apple_subject=subject, apple_transfer_sub=transfer
                )
                for subject, transfer in rows
            ]
            session.add_all(users)
            await session.commit()
            return [user.id for user in users]

    return client.portal.call(insert)


def stored(client: TestClient) -> dict[str, tuple[str | None, str | None]]:
    async def read() -> dict[str, tuple[str | None, str | None]]:
        async with client.app.state.container.database.sessions() as session:
            rows = await session.execute(
                select(User.id, User.apple_subject, User.apple_transfer_sub)
            )
            return {user_id: (subject, transfer) for user_id, subject, transfer in rows}

    return client.portal.call(read)


def fake_apple(answers: dict[str, httpx.Response], requests: list[dict[str, str]]):
    """토큰 주소는 접근 토큰을, 이전 주소는 sub·transfer_sub 에 맞는 답을 준다."""

    def respond(request: httpx.Request) -> httpx.Response:
        form = {key: values[0] for key, values in parse_qs(request.content.decode()).items()}
        if request.url.path == "/auth/token":
            assert form["grant_type"] == "client_credentials"
            assert form["scope"] == "user.migration"
            assert form["client_secret"] == "secret"
            return httpx.Response(
                200, json={"access_token": "access", "token_type": "Bearer", "expires_in": 3600}
            )
        assert request.url.path == "/auth/usermigrationinfo"
        assert request.headers["authorization"] == "Bearer access"
        assert form["client_secret"] == "secret"
        requests.append(form)
        return answers[form.get("sub") or form["transfer_sub"]]

    return respond


def run(client: TestClient, command, respond, settings: Settings, **kwargs) -> int:
    async def go() -> int:
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            return await command(settings, client.app.state.container.database, http, **kwargs)

    return client.portal.call(go)


@pytest.fixture
def team_a(client: TestClient, monkeypatch) -> Settings:
    monkeypatch.setattr("scripts.apple_transfer.apple_client_secret", lambda settings: "secret")
    return client.app.state.container.settings.model_copy(update={"apple_team_id": TEAM_A})


def test_prepare_saves_transfer_subs_reports_failures_and_reruns_safely(
    client: TestClient, team_a: Settings, capsys
) -> None:
    first, second, failing, _sms = seed(
        client, ("sub-1", None), ("sub-2", None), ("sub-4", None), (None, None)
    )
    answers = {
        "sub-1": httpx.Response(200, json={"transfer_sub": "transfer-1"}),
        "sub-2": httpx.Response(200, json={"transfer_sub": "transfer-2"}),
        "sub-4": httpx.Response(400, json={"error": "invalid_request"}),
    }
    requests: list[dict[str, str]] = []
    respond = fake_apple(answers, requests)

    assert run(client, prepare, respond, team_a, target_team=TEAM_B, dry_run=True) == 1
    assert all(transfer is None for _, transfer in stored(client).values())

    assert run(client, prepare, respond, team_a, target_team=TEAM_B, dry_run=False) == 1
    saved = stored(client)
    assert saved[first] == ("sub-1", "transfer-1")
    assert saved[second] == ("sub-2", "transfer-2")
    assert saved[failing] == ("sub-4", None)
    assert {form["sub"] for form in requests} == {"sub-1", "sub-2", "sub-4"}
    assert all(
        form["target"] == TEAM_B and form["client_id"] == team_a.apple_client_id
        for form in requests
    )

    answers["sub-4"] = httpx.Response(200, json={"transfer_sub": "transfer-4"})
    assert run(client, prepare, respond, team_a, target_team=TEAM_B, dry_run=False) == 0
    assert stored(client)[failing] == ("sub-4", "transfer-4")

    output = capsys.readouterr().out
    assert "새로 저장 2 · 같은 값 0" in output
    assert f"{failing} HTTP 400 invalid_request" in output
    assert "새로 저장 1 · 같은 값 2 · 다른 값으로 바꿈 0" in output
    assert "sub-" not in output and "transfer-" not in output


@pytest.mark.parametrize("case", ["unconfigured", "bad_target", "same_team", "token_rejected"])
def test_prepare_stops_with_a_clear_error(client: TestClient, monkeypatch, case: str) -> None:
    seed(client, ("sub-1", None))
    settings = client.app.state.container.settings
    if case != "unconfigured":
        monkeypatch.setattr("scripts.apple_transfer.apple_client_secret", lambda settings: "secret")
        settings = settings.model_copy(update={"apple_team_id": TEAM_A})

    def respond(request: httpx.Request) -> httpx.Response:
        if case != "token_rejected":
            pytest.fail("Apple must not be called before the settings are valid")
        assert request.url.path == "/auth/token"
        return httpx.Response(400, json={"error": "invalid_client"})

    target = {"bad_target": "team-b", "same_team": TEAM_A}.get(case, TEAM_B)
    with pytest.raises(TransferError) as error:
        run(client, prepare, respond, settings, target_team=target, dry_run=False)
    expected = {
        "unconfigured": "APPLE_TEAM_ID·APPLE_KEY_ID·APPLE_PRIVATE_KEY_PATH",
        "bad_target": "--target-team 은 Apple Team ID",
        "same_team": "APPLE_TEAM_ID 와 같습니다",
        "token_rejected": "HTTP 400 invalid_client",
    }
    assert expected[case] in str(error.value)
    assert all(transfer is None for _, transfer in stored(client).values())


def test_exchange_moves_users_who_have_not_logged_in_since_the_transfer(
    client: TestClient, team_a: Settings, capsys
) -> None:
    moved, logged_in, conflicted, untouched, holder, failing = seed(
        client,
        ("old-1", "t-1"),
        ("new-2", "t-2"),
        ("old-3", "t-3"),
        ("old-4", None),
        ("new-3", None),
        ("old-6", "t-6"),
    )
    answers = {
        # 사설 릴레이 email 이 같이 와도 Apple 로그인 email 은 저장하지 않으므로 쓰지 않는다.
        "t-1": httpx.Response(
            200,
            json={"sub": "new-1", "email": "a@privaterelay.appleid.com", "is_private_email": True},
        ),
        "t-2": httpx.Response(200, json={"sub": "new-2"}),
        "t-3": httpx.Response(200, json={"sub": "new-3"}),
        "t-6": httpx.Response(400, json={"error": "invalid_grant"}),
    }
    requests: list[dict[str, str]] = []
    respond = fake_apple(answers, requests)
    team_b = team_a.model_copy(update={"apple_team_id": TEAM_B})
    before = stored(client)

    assert run(client, exchange, respond, team_b, team=TEAM_B, dry_run=True) == 1
    assert stored(client) == before

    assert run(client, exchange, respond, team_b, team=TEAM_B, dry_run=False) == 1
    after = stored(client)
    assert after[moved] == ("new-1", "t-1")
    assert after[logged_in] == ("new-2", "t-2")
    assert after[conflicted] == ("old-3", "t-3")
    assert after[untouched] == ("old-4", None)
    assert after[holder] == ("new-3", None)
    assert after[failing] == ("old-6", "t-6")
    assert {form["transfer_sub"] for form in requests} == {"t-1", "t-2", "t-3", "t-6"}
    assert all("sub" not in form and "target" not in form for form in requests)

    assert run(client, exchange, respond, team_b, team=TEAM_B, dry_run=False) == 1
    output = capsys.readouterr().out
    assert "바꿈 1 · 이미 바뀜 1" in output
    assert "바꿈 0 · 이미 바뀜 2" in output
    assert f"{conflicted} 새 팀 식별자를 다른 계정 {holder} 가 이미 씀" in output
    assert f"{failing} HTTP 400 invalid_grant" in output
    assert "old-" not in output and "new-" not in output and "t-1" not in output


def test_status_prints_counts_only(client: TestClient, capsys) -> None:
    seed(client, ("sub-1", "transfer-1"), ("sub-2", None), (None, None))
    settings = client.app.state.container.settings.model_copy(update={"apple_team_id": TEAM_A})
    assert client.portal.call(status, settings, client.app.state.container.database) == 0
    output = capsys.readouterr().out
    assert f"지금 설정 APPLE_TEAM_ID: {TEAM_A}" in output
    assert "Apple 사용자 2명 · transfer_sub 있음 1명 · 없음 1명" in output
    assert "sub-" not in output and "transfer-" not in output


def form_of(request: httpx.Request) -> dict[str, str]:
    return {key: values[0] for key, values in parse_qs(request.content.decode()).items()}


def test_prepare_replaces_a_different_value_and_skips_users_removed_meanwhile(
    client: TestClient, team_a: Settings, capsys
) -> None:
    replaced, removed = seed(client, ("sub-1", "transfer-old"), ("sub-2", None))

    async def respond(request: httpx.Request) -> httpx.Response:
        form = form_of(request)
        if request.url.path == "/auth/token":
            return httpx.Response(200, json={"access_token": "access"})
        if form["sub"] == "sub-2":
            # Apple 에 묻는 사이 계정이 지워졌다.
            async with client.app.state.container.database.sessions() as session:
                await session.execute(delete(User).where(User.id == removed))
                await session.commit()
        return httpx.Response(200, json={"transfer_sub": f"transfer-new-{form['sub']}"})

    assert run(client, prepare, respond, team_a, target_team=TEAM_B, dry_run=False) == 0
    assert stored(client) == {replaced: ("sub-1", "transfer-new-sub-1")}
    output = capsys.readouterr().out
    assert "새로 저장 0 · 같은 값 0 · 다른 값으로 바꿈 1 · 그 사이 바뀌거나 지워짐 1" in output
    assert "sub-" not in output and "transfer-" not in output


def test_exchange_counts_a_login_during_the_run_as_already_moved(
    client: TestClient, team_a: Settings, capsys
) -> None:
    (user_id,) = seed(client, ("old-1", "t-1"))
    team_b = team_a.model_copy(update={"apple_team_id": TEAM_B})

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth/token":
            return httpx.Response(200, json={"access_token": "access"})
        # Apple 에 묻는 사이 그 사람이 로그인해 transfer_sub 로 옮겨졌다.
        async with client.app.state.container.database.sessions() as session:
            await session.execute(
                update(User).where(User.id == user_id).values(apple_subject="new-1")
            )
            await session.commit()
        return httpx.Response(200, json={"sub": "new-1"})

    assert run(client, exchange, respond, team_b, team=TEAM_B, dry_run=False) == 0
    assert stored(client) == {user_id: ("new-1", "t-1")}
    assert "바꿈 0 · 이미 바뀜 1" in capsys.readouterr().out


def test_expired_access_token_is_fetched_again_once(client: TestClient, team_a: Settings) -> None:
    (user_id,) = seed(client, ("sub-1", None))
    issued: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth/token":
            issued.append(f"access-{len(issued) + 1}")
            return httpx.Response(200, json={"access_token": issued[-1]})
        if request.headers["authorization"] != "Bearer access-2":
            return httpx.Response(401, json={"error": "invalid_token"})
        return httpx.Response(200, json={"transfer_sub": "transfer-1"})

    assert run(client, prepare, respond, team_a, target_team=TEAM_B, dry_run=False) == 0
    assert issued == ["access-1", "access-2"]
    assert stored(client) == {user_id: ("sub-1", "transfer-1")}


@pytest.mark.parametrize(("team", "message"), [
    ("team-b", "--team 은 Apple Team ID"),
    (TEAM_B, "APPLE_TEAM_ID 가 --team 과 다릅니다"),
])
def test_exchange_refuses_unless_the_receiving_team_key_is_configured(
    client: TestClient, team_a: Settings, team: str, message: str
) -> None:
    seed(client, ("old-1", "t-1"))

    def respond(request: httpx.Request) -> httpx.Response:
        pytest.fail("Apple must not be called with the wrong team key")

    with pytest.raises(TransferError) as error:
        run(client, exchange, respond, team_a, team=team, dry_run=False)
    assert message in str(error.value)


def test_database_errors_print_only_the_exception_type(
    tmp_path, monkeypatch, capsys
) -> None:
    missing = tmp_path / "missing" / "collog.db"
    settings = Settings(_env_file=None, database_url=f"sqlite+aiosqlite:///{missing}")
    monkeypatch.setattr("scripts.apple_transfer.Settings", lambda: settings)
    assert asyncio.run(run_command(argparse.Namespace(command="status"))) == 2
    assert capsys.readouterr().out.strip() == "오류: DB 작업이 실패했습니다(OperationalError)"
