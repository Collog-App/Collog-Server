from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select

from app.models import AppleLoginChallenge, User
from app.services.apple_auth import AppleIdentityVerifier
from tests.conftest import auth, create_user


@pytest.fixture
def sign_apple(client: TestClient) -> Iterator[Callable[..., str]]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    jwk.update(kid="test-apple", alg="RS256", use="sig")
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"keys": [jwk]}))
    http = httpx.AsyncClient(transport=transport)
    container = client.app.state.container
    client.portal.call(container.apple_identity.close)
    container.apple_identity = AppleIdentityVerifier(container.settings, client=http)

    def sign(nonce: str, subject: str = "apple-user", transfer_sub: str | None = None) -> str:
        now = datetime.now(UTC)
        claims = {
            "sub": subject,
            "nonce": nonce,
            "iss": "https://appleid.apple.com",
            "aud": container.settings.apple_client_id,
            "iat": now,
            "exp": now + timedelta(minutes=5),
        }
        if transfer_sub is not None:
            claims["transfer_sub"] = transfer_sub
        return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "test-apple"})

    yield sign
    client.portal.call(http.aclose)


def apple_payload(
    client: TestClient,
    sign: Callable[..., str],
    subject: str = "apple-user",
    transfer_sub: str | None = None,
) -> dict:
    response = client.post("/v1/auth/apple/challenge")
    assert response.status_code == 200
    challenge = response.json()
    return {
        "challengeId": challenge["challengeId"],
        "identityToken": sign(challenge["nonce"], subject, transfer_sub),
        "role": "CHILD",
        "name": "Apple 사용자",
    }


def test_apple_login_without_phone_and_session_refresh(client: TestClient, sign_apple) -> None:
    response = client.post("/v1/auth/apple", json=apple_payload(client, sign_apple))
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["user"]["phone"] is None
    assert payload["user"]["appleUserId"] == "apple-user"
    assert payload["user"]["familyId"] is not None
    members = client.get(
        f"/v1/families/{payload['user']['familyId']}/members", headers=auth(payload["accessToken"])
    )
    assert members.status_code == 200
    renewed = client.post("/v1/auth/refresh", json={"refreshToken": payload["refreshToken"]})
    assert renewed.status_code == 200
    assert renewed.json()["user"]["id"] == payload["user"]["id"]


def test_apple_relogin_preserves_name_role_and_family(client: TestClient, sign_apple) -> None:
    first = client.post("/v1/auth/apple", json=apple_payload(client, sign_apple)).json()
    payload = apple_payload(client, sign_apple)
    payload["role"] = "PARENT"
    payload["name"] = None
    second = client.post("/v1/auth/apple", json=payload)
    assert second.status_code == 200
    assert second.json()["user"] == first["user"]


def test_apple_parent_can_accept_existing_sms_family_invitation(
    client: TestClient, sign_apple
) -> None:
    token, child = create_user(client, "01012345678", "CHILD", "자녀")
    invitation = client.post(
        f"/v1/families/{child['familyId']}/invitations",
        headers=auth(token),
        json={"name": "부모", "relation": "MOTHER"},
    )
    payload = apple_payload(client, sign_apple)
    payload["role"] = "PARENT"
    parent = client.post("/v1/auth/apple", json=payload).json()
    assert parent["user"]["familyId"] is None
    accepted = client.post(
        "/v1/invitations/accept",
        headers=auth(parent["accessToken"]),
        json={"code": invitation.json()["code"]},
    )
    assert accepted.status_code == 200
    assert accepted.json()["familyId"] == child["familyId"]


def test_apple_challenge_can_only_be_consumed_once(client: TestClient, sign_apple) -> None:
    payload = apple_payload(client, sign_apple)
    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(
            executor.map(lambda _: client.post("/v1/auth/apple", json=payload), range(2))
        )
    assert sorted(response.status_code for response in responses) == [200, 401]


def test_wrong_nonce_does_not_consume_challenge(client: TestClient, sign_apple) -> None:
    valid = apple_payload(client, sign_apple)
    invalid = {**valid, "identityToken": sign_apple("wrong-nonce", "apple-user")}
    assert client.post("/v1/auth/apple", json=invalid).status_code == 401
    assert client.post("/v1/auth/apple", json=valid).status_code == 200


def test_expired_challenge_is_rejected(client: TestClient, sign_apple) -> None:
    payload = apple_payload(client, sign_apple)

    async def expire() -> None:
        async with client.app.state.container.database.sessions() as session:
            challenge = await session.get(AppleLoginChallenge, payload["challengeId"])
            challenge.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()

    client.portal.call(expire)
    assert client.post("/v1/auth/apple", json=payload).status_code == 401


def test_sms_account_is_not_merged_with_apple_account(client: TestClient, sign_apple) -> None:
    _, sms = create_user(client, "01012345678", "CHILD", "Apple 사용자")
    apple = client.post("/v1/auth/apple", json=apple_payload(client, sign_apple)).json()["user"]
    assert apple["id"] != sms["id"]

    async def phones() -> list[str | None]:
        async with client.app.state.container.database.sessions() as session:
            return list(await session.scalars(select(User.phone)))

    assert set(client.portal.call(phones)) == {"01012345678", None}


def test_disabled_apple_login_preserves_sms(client: TestClient) -> None:
    client.app.state.container.settings.apple_login_enabled = False
    assert client.post("/v1/auth/apple/challenge").status_code == 503
    _, sms = create_user(client, "01012345678", "CHILD", "사용자")
    assert sms["phone"] == "01012345678"


def test_two_apple_accounts_can_both_have_no_phone(client: TestClient, sign_apple) -> None:
    users = [
        client.post("/v1/auth/apple", json=apple_payload(client, sign_apple, subject)).json()[
            "user"
        ]
        for subject in ("first-apple-user", "second-apple-user")
    ]
    assert users[0]["id"] != users[1]["id"]
    assert all(user["phone"] is None for user in users)


def set_transfer_sub(client: TestClient, user_id: str, transfer_sub: str) -> None:
    async def seed() -> None:
        async with client.app.state.container.database.sessions() as session:
            stored = await session.get(User, user_id)
            stored.apple_transfer_sub = transfer_sub
            await session.commit()

    client.portal.call(seed)


def apple_subjects(client: TestClient) -> dict[str, str | None]:
    async def read() -> dict[str, str | None]:
        async with client.app.state.container.database.sessions() as session:
            return dict((await session.execute(select(User.id, User.apple_subject))).all())

    return client.portal.call(read)


def test_transfer_sub_links_the_account_from_the_previous_team(
    client: TestClient, sign_apple
) -> None:
    # 앱을 다른 개발자 팀으로 옮기면 같은 사람의 sub 가 바뀐다. 이전 전에 받아 둔
    # transfer_sub 가 토큰에 같이 오면 새 계정을 만들지 않고 기존 계정으로 로그인한다.
    old = client.post("/v1/auth/apple", json=apple_payload(client, sign_apple, "old-sub")).json()
    set_transfer_sub(client, old["user"]["id"], "transfer-1")
    moved = client.post(
        "/v1/auth/apple", json=apple_payload(client, sign_apple, "new-sub", "transfer-1")
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["user"] == {**old["user"], "appleUserId": "new-sub"}
    assert apple_subjects(client) == {old["user"]["id"]: "new-sub"}
    again = client.post(
        "/v1/auth/apple", json=apple_payload(client, sign_apple, "new-sub", "transfer-1")
    )
    assert again.json()["user"]["id"] == old["user"]["id"]


@pytest.mark.parametrize("transfer_sub", [None, "unknown-transfer"])
def test_missing_or_unknown_transfer_sub_keeps_creating_new_accounts(
    client: TestClient, sign_apple, caplog, transfer_sub: str | None
) -> None:
    old = client.post("/v1/auth/apple", json=apple_payload(client, sign_apple, "old-sub")).json()
    set_transfer_sub(client, old["user"]["id"], "transfer-1")
    with caplog.at_level(logging.INFO, logger="app.auth_router"):
        other = client.post(
            "/v1/auth/apple", json=apple_payload(client, sign_apple, "new-sub", transfer_sub)
        )
    assert other.status_code == 200, other.text
    assert other.json()["user"]["id"] != old["user"]["id"]
    assert apple_subjects(client) == {
        old["user"]["id"]: "old-sub", other.json()["user"]["id"]: "new-sub"
    }
    # 앱 이전으로 왔는데 맞는 계정이 없으면 새 계정의 내부 ID 만 경고로 남긴다.
    warnings = [record.getMessage() for record in caplog.records if record.levelname == "WARNING"]
    if transfer_sub is None:
        assert warnings == []
    else:
        new_id = other.json()["user"]["id"]
        assert warnings == [
            f"Apple 앱 이전: 맞는 기존 계정이 없어 새 계정 {new_id} 를 만들었습니다"
        ]


def test_transfer_sub_does_not_take_over_an_account_that_already_has_the_new_subject(
    client: TestClient, sign_apple
) -> None:
    # 연결 기능이 배포되기 전에 새 sub 로 이미 계정이 생겼다면 그 계정으로 로그인하고
    # 옛 계정은 건드리지 않는다(exchange 가 충돌로 보고한다).
    old = client.post("/v1/auth/apple", json=apple_payload(client, sign_apple, "old-sub")).json()
    set_transfer_sub(client, old["user"]["id"], "transfer-1")
    newer = client.post("/v1/auth/apple", json=apple_payload(client, sign_apple, "new-sub")).json()
    login = client.post(
        "/v1/auth/apple", json=apple_payload(client, sign_apple, "new-sub", "transfer-1")
    )
    assert login.json()["user"]["id"] == newer["user"]["id"]
    assert apple_subjects(client) == {old["user"]["id"]: "old-sub", newer["user"]["id"]: "new-sub"}


def test_concurrent_transferred_logins_land_on_the_same_account(
    client: TestClient, sign_apple
) -> None:
    old = client.post("/v1/auth/apple", json=apple_payload(client, sign_apple, "old-sub")).json()
    set_transfer_sub(client, old["user"]["id"], "transfer-1")
    payloads = [apple_payload(client, sign_apple, "new-sub", "transfer-1") for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(
            executor.map(lambda body: client.post("/v1/auth/apple", json=body), payloads)
        )
    assert [response.status_code for response in responses] == [200, 200]
    assert {response.json()["user"]["id"] for response in responses} == {old["user"]["id"]}
    assert apple_subjects(client) == {old["user"]["id"]: "new-sub"}


def test_account_deletion_reauthenticates_with_the_new_team_subject(
    client: TestClient, sign_apple, monkeypatch
) -> None:
    old = client.post("/v1/auth/apple", json=apple_payload(client, sign_apple, "old-sub")).json()
    set_transfer_sub(client, old["user"]["id"], "transfer-1")
    moved = client.post(
        "/v1/auth/apple", json=apple_payload(client, sign_apple, "new-sub", "transfer-1")
    ).json()
    revoked = []

    async def revoke(*args, **kwargs):
        revoked.append(kwargs["subject"])

    monkeypatch.setattr("app.account_router.apple_client_secret", lambda settings: "secret")
    monkeypatch.setattr("app.account_router.revoke_apple_authorization", revoke)
    body = apple_payload(client, sign_apple, "new-sub", "transfer-1")
    response = client.request(
        "DELETE",
        "/v1/account",
        headers=auth(moved["accessToken"]),
        json={
            "challengeId": body["challengeId"],
            "identityToken": body["identityToken"],
            "authorizationCode": "code",
        },
    )
    assert response.status_code == 204, response.text
    assert revoked == ["new-sub"]
    assert apple_subjects(client) == {}


def test_new_subject_taken_between_lookup_and_move_logs_into_that_account(
    client: TestClient, sign_apple, monkeypatch
) -> None:
    # 첫 subject 조회 뒤에 다른 요청이 새 sub 로 계정을 만든 경우를 흉내 낸다. 옮기기는 고유 제약에
    # 걸려 되돌려지고, 다시 조회한 그 계정으로 로그인한다.
    old = client.post("/v1/auth/apple", json=apple_payload(client, sign_apple, "old-sub")).json()
    set_transfer_sub(client, old["user"]["id"], "transfer-1")
    newer = client.post("/v1/auth/apple", json=apple_payload(client, sign_apple, "new-sub")).json()
    payload = apple_payload(client, sign_apple, "new-sub", "transfer-1")
    original = AsyncSession.scalar
    skipped: list[bool] = []

    async def scalar(self, statement, *args, **kwargs):
        if (
            not skipped
            and isinstance(statement, Select)
            and "apple_subject" in str(statement.whereclause)
        ):
            skipped.append(True)
            return None
        return await original(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "scalar", scalar)
    login = client.post("/v1/auth/apple", json=payload)
    assert login.status_code == 200, login.text
    assert skipped == [True]
    assert login.json()["user"]["id"] == newer["user"]["id"]
    assert apple_subjects(client) == {old["user"]["id"]: "old-sub", newer["user"]["id"]: "new-sub"}


@pytest.mark.parametrize("case", ["wrong_nonce", "consumed"])
def test_transfer_sub_in_a_rejected_login_does_not_move_the_account(
    client: TestClient, sign_apple, case: str
) -> None:
    old = client.post("/v1/auth/apple", json=apple_payload(client, sign_apple, "old-sub")).json()
    set_transfer_sub(client, old["user"]["id"], "transfer-1")
    payload = apple_payload(client, sign_apple, "new-sub", "transfer-1")
    if case == "wrong_nonce":
        payload["identityToken"] = sign_apple("wrong-nonce", "new-sub", "transfer-1")
    else:

        async def consume() -> None:
            async with client.app.state.container.database.sessions() as session:
                challenge = await session.get(AppleLoginChallenge, payload["challengeId"])
                challenge.consumed_at = datetime.now(UTC)
                await session.commit()

        client.portal.call(consume)
    assert client.post("/v1/auth/apple", json=payload).status_code == 401
    assert apple_subjects(client) == {old["user"]["id"]: "old-sub"}


@pytest.mark.parametrize(
    ("transfer_sub", "expected"), [("transfer-1", 204), ("other-transfer", 401), (None, 401)]
)
def test_account_deletion_before_the_move_accepts_only_the_stored_transfer_sub(
    client: TestClient, sign_apple, monkeypatch, transfer_sub: str | None, expected: int
) -> None:
    # 받는 팀 키로 바꾼 뒤 아직 옮겨지지 않은 계정은 새 팀 sub 로 재인증한다.
    old = client.post("/v1/auth/apple", json=apple_payload(client, sign_apple, "old-sub")).json()
    set_transfer_sub(client, old["user"]["id"], "transfer-1")
    revoked = []

    async def revoke(*args, **kwargs):
        revoked.append(kwargs["subject"])

    monkeypatch.setattr("app.account_router.apple_client_secret", lambda settings: "secret")
    monkeypatch.setattr("app.account_router.revoke_apple_authorization", revoke)
    body = apple_payload(client, sign_apple, "new-sub", transfer_sub)
    response = client.request(
        "DELETE",
        "/v1/account",
        headers=auth(old["accessToken"]),
        json={
            "challengeId": body["challengeId"],
            "identityToken": body["identityToken"],
            "authorizationCode": "code",
        },
    )
    assert response.status_code == expected, response.text
    assert revoked == (["new-sub"] if expected == 204 else [])
    assert apple_subjects(client) == ({} if expected == 204 else {old["user"]["id"]: "old-sub"})
