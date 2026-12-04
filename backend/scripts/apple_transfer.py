"""앱을 다른 Apple 개발자 팀으로 옮길 때 Sign in with Apple 사용자를 옮긴다.

Apple 은 팀마다 다른 사용자 식별자(sub)를 준다. 앱 이전 전에 지금 팀 키로 사용자마다
transfer_sub 를 받아 두고(prepare), 이전 뒤 받는 팀 키로 설정을 바꾼 다음 transfer_sub 를
새 팀 sub 로 바꾼다(exchange). 이전 뒤 60일 동안은 로그인 토큰에도 transfer_sub 가 들어와
로그인하면서도 옮겨진다(auth_router.apple_login). sub·transfer_sub 값과 DB 오류 내용은
출력하지 않는다. --dry-run 은 Apple 에 똑같이 묻되 DB 에 쓰지 않는다.
절차는 docs/apple_app_transfer.md.

    python -m scripts.apple_transfer status
    python -m scripts.apple_transfer prepare --target-team <받는 팀 ID> [--dry-run]
    python -m scripts.apple_transfer exchange --team <받는 팀 ID> [--dry-run]
"""

from __future__ import annotations

import argparse
import asyncio
import re
from collections import Counter

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.config import Settings
from app.database import Database
from app.models import User
from app.services.apple_auth import AppleServiceError
from app.services.apple_oauth import apple_client_secret

TOKEN_URL = "https://appleid.apple.com/auth/token"
MIGRATION_URL = "https://appleid.apple.com/auth/usermigrationinfo"
TEAM_ID = re.compile(r"[A-Z0-9]{10}")
# Apple OAuth 오류 코드(invalid_client 등)만 사유에 붙인다. 그 밖의 응답 본문은 출력하지 않는다.
ERROR_CODE = re.compile(r"[a-z_]{1,40}")


class TransferError(RuntimeError):
    """작업을 시작할 수 없는 오류. 메시지에 사용자 식별자를 넣지 않는다."""


class AppleRequestFailed(Exception):
    def __init__(self, reason: str, status: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status


def client_secret(settings: Settings) -> str:
    # apple_client_secret 은 5분짜리라 오래 걸리는 실행에서도 만료되지 않도록 요청마다 만든다.
    if not settings.apple_client_id:
        raise TransferError("APPLE_CLIENT_ID 가 비어 있습니다")
    try:
        return apple_client_secret(settings)
    except AppleServiceError as exc:
        raise TransferError(
            "APPLE_TEAM_ID·APPLE_KEY_ID·APPLE_PRIVATE_KEY_PATH 로 client secret 을 만들 수 없습니다"
        ) from exc


def require_team_id(value: str, option: str) -> None:
    if not TEAM_ID.fullmatch(value):
        raise TransferError(f"{option} 은 Apple Team ID(영문 대문자·숫자 10자리)여야 합니다")


async def post_form(
    client: httpx.AsyncClient, url: str, data: dict[str, str], token: str | None = None
) -> dict:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        response = await client.post(url, data=data, headers=headers)
    except httpx.HTTPError as exc:
        raise AppleRequestFailed("연결 실패") from exc
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if response.status_code != 200:
        code = payload.get("error") if isinstance(payload, dict) else None
        suffix = f" {code}" if isinstance(code, str) and ERROR_CODE.fullmatch(code) else ""
        raise AppleRequestFailed(f"HTTP {response.status_code}{suffix}", response.status_code)
    if not isinstance(payload, dict):
        raise AppleRequestFailed("응답 형식 오류")
    return payload


def text_field(payload: dict, name: str) -> str | None:
    value = payload.get(name)
    return value if isinstance(value, str) and value and len(value) <= 255 else None


async def access_token(client: httpx.AsyncClient, settings: Settings) -> str:
    try:
        payload = await post_form(
            client,
            TOKEN_URL,
            {
                "grant_type": "client_credentials",
                "scope": "user.migration",
                "client_id": settings.apple_client_id,
                "client_secret": client_secret(settings),
            },
        )
    except AppleRequestFailed as exc:
        raise TransferError(f"Apple 접근 토큰을 받지 못했습니다({exc.reason})") from exc
    token = payload.get("access_token")
    if not isinstance(token, str) or not token:
        raise TransferError("Apple 접근 토큰 응답에 access_token 이 없습니다")
    return token


class MigrationApi:
    """Apple 사용자 이전 주소. 접근 토큰은 1시간짜리라 401 이 오면 한 번 다시 받는다."""

    def __init__(self, client: httpx.AsyncClient, settings: Settings, token: str) -> None:
        self.client = client
        self.settings = settings
        self.token = token

    @classmethod
    async def connect(cls, client: httpx.AsyncClient, settings: Settings) -> MigrationApi:
        return cls(client, settings, await access_token(client, settings))

    async def _post(self, form: dict[str, str]) -> dict:
        data = {
            **form,
            "client_id": self.settings.apple_client_id,
            "client_secret": client_secret(self.settings),
        }
        return await post_form(self.client, MIGRATION_URL, data, self.token)

    async def post(self, form: dict[str, str]) -> dict:
        try:
            return await self._post(form)
        except AppleRequestFailed as exc:
            if exc.status != 401:
                raise
        self.token = await access_token(self.client, self.settings)
        return await self._post(form)


def report(title: str, total: int, counts: Counter[str], failures: list[tuple[str, str]]) -> int:
    print(f"{title}: 대상 {total}명")
    print(" · ".join(f"{label} {count}" for label, count in counts.items()) or "처리한 사용자 없음")
    if failures:
        print(f"실패 {len(failures)}명(내부 사용자 ID 와 사유):")
        for user_id, reason in failures:
            print(f"  {user_id} {reason}")
        return 1
    return 0


async def prepare(
    settings: Settings,
    database: Database,
    client: httpx.AsyncClient,
    *,
    target_team: str,
    dry_run: bool,
) -> int:
    """지금 팀(보내는 팀) 키로 Apple 사용자마다 받는 팀 기준 transfer_sub 를 받아 저장한다."""
    require_team_id(target_team, "--target-team")
    if target_team == settings.apple_team_id:
        raise TransferError(
            "--target-team 이 지금 설정의 APPLE_TEAM_ID 와 같습니다. 받는 팀 ID 를 넣으세요"
        )
    apple = await MigrationApi.connect(client, settings)
    counts: Counter[str] = Counter({"새로 저장": 0, "같은 값": 0, "다른 값으로 바꿈": 0})
    failures: list[tuple[str, str]] = []
    async with database.sessions() as session:
        rows = (
            await session.execute(
                select(User.id, User.apple_subject, User.apple_transfer_sub)
                .where(User.apple_subject.is_not(None))
                .order_by(User.created_at, User.id)
            )
        ).all()
        # Apple 을 부르는 동안 읽기 트랜잭션을 열어 두지 않는다.
        await session.rollback()
        for user_id, subject, stored in rows:
            try:
                payload = await apple.post({"sub": subject, "target": target_team})
            except AppleRequestFailed as exc:
                failures.append((user_id, exc.reason))
                continue
            transfer_sub = text_field(payload, "transfer_sub")
            if transfer_sub is None:
                failures.append((user_id, "응답에 transfer_sub 없음"))
                continue
            if transfer_sub == stored:
                counts["같은 값"] += 1
                continue
            if not dry_run:
                try:
                    # 그 사이 계정이 지워졌거나 Apple 식별자가 바뀌었으면 아무 행도 바뀌지 않는다.
                    changed = await session.scalar(
                        update(User)
                        .where(User.id == user_id, User.apple_subject == subject)
                        .values(apple_transfer_sub=transfer_sub)
                        .execution_options(synchronize_session=False)
                        .returning(User.id)
                    )
                    await session.commit()
                except IntegrityError:
                    await session.rollback()
                    failures.append((user_id, "다른 계정에 같은 transfer_sub 가 있음"))
                    continue
                except SQLAlchemyError as exc:
                    await session.rollback()
                    failures.append((user_id, f"DB 오류 {type(exc).__name__}"))
                    continue
                if changed is None:
                    counts["그 사이 바뀌거나 지워짐"] += 1
                    continue
            counts["다른 값으로 바꿈" if stored else "새로 저장"] += 1
    note = ", dry-run 이라 저장 안 함" if dry_run else ""
    return report(f"prepare(받는 팀 {target_team}{note})", len(rows), counts, failures)


async def exchange(
    settings: Settings,
    database: Database,
    client: httpx.AsyncClient,
    *,
    team: str,
    dry_run: bool,
) -> int:
    """이전 뒤 받는 팀 키로 transfer_sub 를 새 팀 sub 로 바꿔 apple_subject 에 넣는다."""
    require_team_id(team, "--team")
    if team != settings.apple_team_id:
        raise TransferError(
            "지금 설정의 APPLE_TEAM_ID 가 --team 과 다릅니다. 받는 팀 키로 바꾼 뒤 돌리세요"
        )
    apple = await MigrationApi.connect(client, settings)
    counts: Counter[str] = Counter({"바꿈": 0, "이미 바뀜": 0})
    failures: list[tuple[str, str]] = []
    async with database.sessions() as session:
        rows = (
            await session.execute(
                select(User.id, User.apple_subject, User.apple_transfer_sub)
                .where(User.apple_transfer_sub.is_not(None))
                .order_by(User.created_at, User.id)
            )
        ).all()
        await session.rollback()
        for user_id, subject, transfer_sub in rows:
            try:
                payload = await apple.post({"transfer_sub": transfer_sub})
            except AppleRequestFailed as exc:
                failures.append((user_id, exc.reason))
                continue
            new_subject = text_field(payload, "sub")
            if new_subject is None:
                failures.append((user_id, "응답에 sub 없음"))
                continue
            # 이전 뒤 이미 로그인한 사람은 로그인 때 옮겨져 있다.
            if new_subject == subject:
                counts["이미 바뀜"] += 1
                continue
            # Apple 로그인 email 은 저장하지 않으므로 응답의 email 은 쓰지 않는다.
            owner = await session.scalar(
                select(User.id).where(User.apple_subject == new_subject, User.id != user_id)
            )
            await session.rollback()
            if owner is not None:
                failures.append((user_id, f"새 팀 식별자를 다른 계정 {owner} 가 이미 씀"))
                continue
            if dry_run:
                counts["바꿈"] += 1
                continue
            try:
                # 목록을 읽은 뒤 로그인으로 옮겨졌으면 apple_subject 가 달라
                # 아무 행도 바뀌지 않는다.
                changed = await session.scalar(
                    update(User)
                    .where(
                        User.id == user_id,
                        User.apple_subject == subject,
                        User.apple_transfer_sub == transfer_sub,
                    )
                    .values(apple_subject=new_subject)
                    .execution_options(synchronize_session=False)
                    .returning(User.id)
                )
                await session.commit()
            except IntegrityError:
                await session.rollback()
                failures.append((user_id, "새 팀 식별자를 다른 계정이 이미 씀"))
                continue
            except SQLAlchemyError as exc:
                await session.rollback()
                failures.append((user_id, f"DB 오류 {type(exc).__name__}"))
                continue
            counts["바꿈" if changed else "이미 바뀜"] += 1
    note = ", dry-run 이라 저장 안 함" if dry_run else ""
    return report(f"exchange(받는 팀 {team}{note})", len(rows), counts, failures)


async def status(settings: Settings, database: Database) -> int:
    async with database.sessions() as session:
        apple_users = await session.scalar(
            select(func.count()).select_from(User).where(User.apple_subject.is_not(None))
        )
        prepared = await session.scalar(
            select(func.count())
            .select_from(User)
            .where(User.apple_subject.is_not(None), User.apple_transfer_sub.is_not(None))
        )
    print(f"지금 설정 APPLE_TEAM_ID: {settings.apple_team_id or '(비어 있음)'}")
    print(
        f"Apple 사용자 {apple_users}명 · transfer_sub 있음 {prepared}명"
        f" · 없음 {(apple_users or 0) - (prepared or 0)}명"
    )
    return 0


async def run(args: argparse.Namespace) -> int:
    settings = Settings()
    database = Database(settings.database_url)
    try:
        if args.command == "status":
            return await status(settings, database)
        async with httpx.AsyncClient(timeout=15) as client:
            if args.command == "prepare":
                return await prepare(
                    settings, database, client, target_team=args.target_team, dry_run=args.dry_run
                )
            return await exchange(
                settings, database, client, team=args.team, dry_run=args.dry_run
            )
    except TransferError as exc:
        print(f"오류: {exc}")
        return 2
    except SQLAlchemyError as exc:
        # 예외 문자열에는 SQL 매개변수(sub 값)가 들어 있을 수 있어 종류만 출력한다.
        print(f"오류: DB 작업이 실패했습니다({type(exc).__name__})")
        return 2
    finally:
        await database.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="앱을 다른 Apple 개발자 팀으로 옮길 때 Sign in with Apple 사용자를 옮긴다"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="Apple 사용자 수와 transfer_sub 를 받아 둔 수")
    prepared = commands.add_parser(
        "prepare", help="보내는 팀 키로 사용자마다 transfer_sub 를 받아 저장"
    )
    prepared.add_argument("--target-team", required=True, help="받는 팀의 Apple Team ID")
    prepared.add_argument("--dry-run", action="store_true", help="Apple 에 묻기만 하고 저장 안 함")
    exchanged = commands.add_parser(
        "exchange", help="이전 뒤, 받는 팀 키로 transfer_sub 를 새 팀 sub 로 바꿈"
    )
    exchanged.add_argument(
        "--team", required=True, help="받는 팀의 Apple Team ID(지금 설정과 같아야 함)"
    )
    exchanged.add_argument(
        "--dry-run", action="store_true", help="Apple 에 묻기만 하고 저장 안 함"
    )
    raise SystemExit(asyncio.run(run(parser.parse_args())))


if __name__ == "__main__":
    main()
