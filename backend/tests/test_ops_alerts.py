from __future__ import annotations

import asyncio
import hashlib
import re
import socket
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from app import ops
from app.config import Settings
from app.database import Base, Database
from app.models import CallRecord, CallState, PushResult
from app.services.livekit import (
    LiveKitError,
    LiveKitGateway,
    MockLiveKitGateway,
    RealLiveKitGateway,
)
from tests.test_api_flow import onboard_family
from tests.test_ops_dashboard import make_client

BACKEND = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 24, 3, 0, tzinfo=UTC)
# 아래 고정 장치가 바꾸기 전의 실제 함수
REAL_DISK_FREE_RATIO = ops.disk_free_ratio
REAL_MEMORY_AVAILABLE_RATIO = ops.memory_available_ratio


def digest(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


@pytest.fixture(autouse=True)
def healthy_machine(monkeypatch) -> None:
    # 시험을 돌리는 컴퓨터의 디스크·메모리 사정이 결과를 바꾸지 않게 넉넉한 값으로 고정한다
    monkeypatch.setattr(ops, "disk_free_ratio", lambda: 0.5)
    monkeypatch.setattr(ops, "memory_available_ratio", lambda: 0.5)


def test_monitor_code_opens_only_alerts(tmp_path: Path) -> None:
    codes = f"tester:{digest('operator-code')},monitor:{digest('monitor-code')}"
    with make_client(tmp_path, codes) as client:
        _, child, _, _ = onboard_family(client)
        monitor = {"X-Ops-Code": "monitor-code"}
        operator = {"X-Ops-Code": "operator-code"}
        blocked = [
            client.get("/ops/api/summary", headers=monitor),
            client.get("/ops/api/accounts", headers=monitor),
            client.put(f"/ops/api/accounts/{child['id']}/internal", headers=monitor,
                       json={"internal": True}),
            client.put(f"/ops/api/accounts/{child['id']}/cohort", headers=monitor,
                       json={"cohort": "AWARE"}),
            client.put(f"/ops/api/accounts/{child['id']}/billing-preview", headers=monitor,
                       json={"billingPreview": True}),
        ]
        assert [response.status_code for response in blocked] == [403] * 5
        assert all(child["id"] not in response.text for response in blocked)

        for headers in (monitor, operator):
            response = client.get("/ops/api/alerts", headers=headers)
            assert response.status_code == 200
            assert response.json() == {"ok": True, "problems": []}
        assert client.get("/ops/api/alerts").status_code == 401
        assert client.get("/ops/api/alerts", headers={"X-Ops-Code": "wrong"}).status_code == 401
        assert client.get("/ops/api/summary", headers=operator).status_code == 200


def test_default_access_codes_include_the_monitor_label() -> None:
    compose = (BACKEND / "docker-compose.yml").read_text()
    default = re.search(r"OPS_ACCESS_CODES: \$\{OPS_ACCESS_CODES-([^}]*)\}", compose)
    assert default is not None
    entries = Settings(ops_access_codes=default.group(1)).ops_access_code_hashes
    assert [label for label, _ in entries] == ["yongjin", "team", "monitor"]
    assert dict(entries)["monitor"] == (
        "2b3af1564542e940656ce245ee1f0140e4def5d0506c98cbc5323786d14f53cb"
    )


@pytest.fixture
async def database(tmp_path: Path) -> AsyncIterator[Database]:
    created = Database(f"sqlite+aiosqlite:///{tmp_path / 'alerts.db'}")
    async with created.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        yield created
    finally:
        await created.close()


async def add_calls(database: Database, *calls: tuple[str, bool, timedelta]) -> None:
    async with database.sessions() as session:
        for state, recorded, ended_ago in calls:
            session.add(CallRecord(
                parent_id="parent",
                child_id="child",
                state=state,
                room_name=f"room-{uuid4()}",
                recording_enabled=recorded,
                ended_at=NOW - ended_ago,
            ))
        await session.commit()


async def problems(database: Database, livekit: LiveKitGateway | None = None) -> list[dict]:
    async with database.sessions() as session:
        return await ops.find_problems(session, livekit or MockLiveKitGateway(), NOW)


class SlowLiveKit(MockLiveKitGateway):
    async def check_reachable(self) -> None:
        await asyncio.sleep(1)


class BrokenLiveKit(MockLiveKitGateway):
    async def check_reachable(self) -> None:
        raise LiveKitError("down")


async def test_unreachable_livekit_is_a_problem(database: Database, monkeypatch) -> None:
    monkeypatch.setattr(ops, "LIVEKIT_TIMEOUT_SECONDS", 0.05)
    assert await problems(database) == []
    for livekit in (SlowLiveKit(), BrokenLiveKit()):
        found = await problems(database, livekit)
        assert [p["code"] for p in found] == ["LIVEKIT_UNREACHABLE"]
        assert "LiveKit" in found[0]["message"]


async def test_analysis_backlog_counts_recorded_calls_waiting_too_long(database: Database) -> None:
    minutes = timedelta(minutes=1)
    await add_calls(
        database,
        (CallState.PROCESSING.value, True, 35 * minutes),
        (CallState.ENDED.value, True, 30 * minutes),
        (CallState.ENDED.value, True, 25 * minutes),  # 아직 30분이 안 됨
        (CallState.ENDED.value, False, 60 * minutes),  # 녹음 안 한 통화
        (CallState.ANALYZED.value, True, 60 * minutes),
    )
    found = await problems(database)
    assert [p["code"] for p in found] == ["ANALYSIS_BACKLOG"]
    assert "2건" in found[0]["message"]


@pytest.mark.parametrize(
    "history,expected",
    [
        # (상태, 몇 시간 전에 끝났나) — 위가 최근
        ([("F", 1), ("F", 2), ("F", 3)], True),
        ([("F", 1), ("X", 2), ("F", 3), ("F", 4)], True),  # 분석 제외는 건너뜀
        ([("F", 25), ("F", 26), ("F", 27)], False),  # 마지막이 24시간보다 전
        ([("F", 1), ("F", 2), ("A", 3), ("F", 4)], False),
        ([("F", 1), ("F", 2)], False),
    ],
)
async def test_three_failed_analyses_in_a_row_are_a_problem(
    database: Database, history: list[tuple[str, int]], expected: bool
) -> None:
    states = {
        "F": CallState.ANALYSIS_FAILED.value,
        "A": CallState.ANALYZED.value,
        "X": CallState.ANALYSIS_EXCLUDED.value,
    }
    await add_calls(
        database, *((states[s], True, timedelta(hours=hours)) for s, hours in history)
    )
    found = await problems(database)
    assert [p["code"] for p in found] == (["ANALYSIS_FAILING"] if expected else [])


async def test_real_livekit_check_reports_a_closed_server() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    settings = Settings(
        _env_file=None,
        livekit_url=f"ws://127.0.0.1:{port}",
        livekit_api_key="key",
        livekit_api_secret="secret-with-more-than-thirty-two-characters",
        storage_backend="s3",
    )
    with pytest.raises(LiveKitError):
        await RealLiveKitGateway(settings).check_reachable()


async def test_livekit_client_setup_error_is_an_unreachable_problem(
    database: Database, monkeypatch
) -> None:
    gateway = RealLiveKitGateway(Settings(
        _env_file=None,
        livekit_api_key="key",
        livekit_api_secret="secret-with-more-than-thirty-two-characters",
        storage_backend="s3",
    ))

    def broken_client():
        raise ValueError("bad LiveKit settings")

    monkeypatch.setattr(gateway, "_client", broken_client)
    with pytest.raises(LiveKitError):
        await gateway.check_reachable()
    found = await problems(database, gateway)
    assert [p["code"] for p in found] == ["LIVEKIT_UNREACHABLE"]


def test_backlog_threshold_covers_upload_wait_and_processing_limit() -> None:
    settings = Settings(_env_file=None)
    waits = timedelta(seconds=settings.upload_url_ttl_seconds + settings.processing_timeout_seconds)
    assert ops.ANALYSIS_BACKLOG_AFTER == timedelta(minutes=30)
    assert ops.ANALYSIS_BACKLOG_AFTER > waits


async def add_pushes(database: Database, *pushes: tuple[str | None, int, str]) -> None:
    """(알림 결과, 몇 시간 전에 시작했나, 받는 사람). 결과가 None 이면 칸을 넣지 않는다(SQL NULL,
    운영에서 알림 기록이 없는 통화와 같음). 오래된 것부터 넣어 넣은 순서가 답과 겹치지 않게 한다."""
    async with database.sessions() as session:
        for result, hours, callee in sorted(pushes, key=lambda push: -push[1]):
            extra = {"incoming_push": {"result": result, "devices": []}} if result else {}
            session.add(CallRecord(
                parent_id="parent",
                child_id=callee,
                caller_id="parent",
                state=CallState.ENDED.value,
                room_name=f"room-{uuid4()}",
                started_at=NOW - timedelta(hours=hours),
                **extra,
            ))
        await session.commit()


F, S = PushResult.FAILED.value, PushResult.SENT.value


@pytest.mark.parametrize(
    "history,expected",
    [
        # (알림 결과, 몇 시간 전에 시작했나, 받는 사람) — 위가 최근
        ([(F, 1, "a"), (F, 2, "b"), (F, 3, "a")], True),
        ([(F, 1, "a"), (None, 2, "b"), (F, 3, "b"), (F, 4, "a")], True),  # 기록 없는 통화는 건너뜀
        ([(F, 1, "a"), (F, 2, "b"), (F, 3, "a"), (S, 4, "b")], True),  # 가장 최근 3건만 봄
        ([(S, 1, "a"), (F, 2, "b"), (F, 3, "a"), (F, 4, "b")], False),
        ([(F, 1, "a"), (F, 2, "b"), (S, 3, "a"), (F, 4, "b")], False),
        ([(F, 1, "a"), (PushResult.TOKEN_INVALID.value, 2, "b"), (F, 3, "a")], False),
        ([(F, 1, "a"), (PushResult.NO_DEVICE.value, 2, "b"), (F, 3, "a")], False),
        ([(F, 1, "a"), (F, 2, "a"), (F, 3, "a")], False),  # 한 사람에게만 거듭 실패
        ([(F, 25, "a"), (F, 26, "b"), (F, 27, "a")], False),  # 마지막이 24시간보다 전
        ([(F, 1, "a"), (F, 2, "b")], False),
        # 알림 기록 없는 최근 통화가 많아도(조회 여유분보다 많음) 그 뒤 기록을 찾아 본다
        ([(None, h, "a") for h in range(1, 14)] + [(F, 14, "a"), (F, 15, "b"), (F, 16, "a")], True),
    ],
)
async def test_failed_call_pushes_to_two_or_more_people_are_a_problem(
    database: Database, history: list[tuple[str | None, int, str]], expected: bool
) -> None:
    await add_pushes(database, *history)
    found = await problems(database)
    assert [p["code"] for p in found] == (["PUSH_FAILING"] if expected else [])
    if expected:
        assert "받는 사람 2명" in found[0]["message"]


async def test_low_disk_and_memory_are_problems(database: Database, monkeypatch) -> None:
    monkeypatch.setattr(ops, "disk_free_ratio", lambda: 0.149)
    monkeypatch.setattr(ops, "memory_available_ratio", lambda: 0.099)
    found = await problems(database)
    assert [p["code"] for p in found] == ["DISK_LOW", "MEMORY_HIGH"]
    assert found[0]["message"] == "서버 디스크 남은 공간이 14% 입니다(기준 15%)"
    assert found[1]["message"] == "서버 메모리 여유가 9% 입니다(기준 10%)"

    monkeypatch.setattr(ops, "disk_free_ratio", lambda: 0.15)
    monkeypatch.setattr(ops, "memory_available_ratio", lambda: None)  # 읽지 못하면 넘어감
    assert await problems(database) == []


def test_memory_available_ratio_reads_meminfo(tmp_path: Path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        "MemTotal:        4000000 kB\nMemFree:          100000 kB\n"
        "MemAvailable:     300000 kB\nBuffers:            1000 kB\n"
    )
    assert REAL_MEMORY_AVAILABLE_RATIO(meminfo) == 0.075
    meminfo.write_text("MemTotal:        4000000 kB\n")  # 옛 커널처럼 MemAvailable 이 없음
    assert REAL_MEMORY_AVAILABLE_RATIO(meminfo) is None
    assert REAL_MEMORY_AVAILABLE_RATIO(tmp_path / "missing") is None


def test_disk_free_ratio_reads_the_filesystem(tmp_path: Path) -> None:
    ratio = REAL_DISK_FREE_RATIO(str(tmp_path))
    assert ratio is not None and 0 <= ratio <= 1
    assert REAL_DISK_FREE_RATIO(str(tmp_path / "missing")) is None
