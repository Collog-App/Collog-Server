from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    false,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


def new_id() -> str:
    return str(uuid.uuid4())


def utcnow() -> datetime:
    return datetime.now(UTC)


class UserRole(StrEnum):
    CHILD = "CHILD"
    PARENT = "PARENT"


class MemberRelation(StrEnum):
    MOTHER = "MOTHER"
    FATHER = "FATHER"


class ConsentDecision(StrEnum):
    GRANTED = "GRANTED"
    DENIED = "DENIED"


class HealthLinkDecision(StrEnum):
    GRANTED = "GRANTED"
    REVOKED = "REVOKED"


class CallState(StrEnum):
    CREATED = "CREATED"
    RINGING = "RINGING"
    ACTIVE = "ACTIVE"
    ENDED = "ENDED"
    PROCESSING = "PROCESSING"
    ANALYZED = "ANALYZED"
    ANALYSIS_EXCLUDED = "ANALYSIS_EXCLUDED"
    ANALYSIS_FAILED = "ANALYSIS_FAILED"


class TimeSlot(StrEnum):
    MORNING = "MORNING"
    AFTERNOON_EVENING = "AFTERNOON_EVENING"


class AssetKind(StrEnum):
    DEVICE_RAW = "DEVICE_RAW"
    WEBRTC_EGRESS_PARENT = "WEBRTC_EGRESS_PARENT"
    WEBRTC_EGRESS_CHILD = "WEBRTC_EGRESS_CHILD"


class AssetStatus(StrEnum):
    PENDING = "PENDING"
    UPLOADED = "UPLOADED"
    PURGED = "PURGED"
    FAILED = "FAILED"


class PushResult(StrEnum):
    """통화 알림을 받는 사람 기기로 보낸 결과."""

    SENT = "SENT"
    TOKEN_INVALID = "TOKEN_INVALID"
    FAILED = "FAILED"
    NO_DEVICE = "NO_DEVICE"


class OpsCohort(StrEnum):
    """운영자가 정하는 테스트 그룹. 표시가 없으면 미정이다."""

    AWARE = "AWARE"
    UNAWARE = "UNAWARE"


class Metric(StrEnum):
    COUGH_EVENTS = "COUGH_EVENTS"
    SPEECH_RATE = "SPEECH_RATE"
    PAUSE_RATIO = "PAUSE_RATIO"
    F0_VARIATION = "F0_VARIATION"


class BaselineKind(StrEnum):
    ANCHOR = "ANCHOR"
    ROLLING = "ROLLING"


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    role: Mapped[str] = mapped_column(String(16), index=True)
    name: Mapped[str] = mapped_column(String(80))
    phone: Mapped[str | None] = mapped_column(String(20), unique=True, index=True, nullable=True)
    apple_subject: Mapped[str | None] = mapped_column(
        String(255), unique=True, index=True, nullable=True
    )
    # 앱을 다른 Apple 개발자 팀으로 옮길 때 받는 팀 기준으로 Apple 이 주는 이전용 식별자.
    # 이전 전에 `scripts.apple_transfer prepare` 가 채우고, 이전 뒤 로그인·exchange 가 이 값으로
    # 새 팀 sub 를 찾아 apple_subject 를 바꾼다.
    apple_transfer_sub: Mapped[str | None] = mapped_column(
        String(255), unique=True, index=True, nullable=True
    )
    google_subject: Mapped[str | None] = mapped_column(
        String(255), unique=True, index=True, nullable=True
    )
    kakao_subject: Mapped[str | None] = mapped_column(
        String(255), unique=True, index=True, nullable=True
    )
    # 가입 정보. 기존 사용자를 위해 비울 수 있고, 닉네임이 있으면 가입을 마친 것으로 본다.
    nickname: Mapped[str | None] = mapped_column(
        String(10), unique=True, index=True, nullable=True
    )
    gender: Mapped[str | None] = mapped_column(String(8), nullable=True)
    birth_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    marketing_opt_in: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    @property
    def display_name(self) -> str:
        """다른 가족에게 보이는 이름. 가입 때 정한 닉네임이 있으면 로그인 계정 이름 대신 쓴다."""
        return self.nickname or self.name


class OtpChallenge(Base):
    __tablename__ = "otp_challenges"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    phone: Mapped[str] = mapped_column(String(20), index=True)
    code_hash: Mapped[str] = mapped_column(String(64))
    requested_role: Mapped[str] = mapped_column(String(16), default=UserRole.CHILD.value)
    requested_name: Mapped[str] = mapped_column(String(80), default="사용자")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AppleLoginChallenge(Base):
    __tablename__ = "apple_login_challenges"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    nonce_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class GoogleLoginChallenge(Base):
    __tablename__ = "google_login_challenges"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    nonce_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class KakaoLoginChallenge(Base):
    __tablename__ = "kakao_login_challenges"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    nonce_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Device(Base):
    __tablename__ = "devices"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    auth_session_id: Mapped[str | None] = mapped_column(
        ForeignKey("refresh_sessions.id"), nullable=True, index=True
    )
    platform: Mapped[str] = mapped_column(String(16))
    token: Mapped[str] = mapped_column(Text)
    voip_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    apns_environment: Mapped[str | None] = mapped_column(String(16), nullable=True)
    call_notifications_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    push_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    report_notifications_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RefreshSession(Base):
    __tablename__ = "refresh_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Family(Base):
    __tablename__ = "families"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    created_by: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class FamilyMember(Base):
    __tablename__ = "family_members"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    family_id: Mapped[str] = mapped_column(ForeignKey("families.id"), index=True)
    user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(80))
    relation: Mapped[str] = mapped_column(String(24))
    invited_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Invitation(Base):
    __tablename__ = "invitations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    member_id: Mapped[str] = mapped_column(ForeignKey("family_members.id"), index=True)
    code: Mapped[str] = mapped_column(String(6), unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class FamilyShare(Base):
    """구성원 각자가 자기 기록을 다른 구성원에게 보일지. 행이 없으면 모두 보인다."""

    __tablename__ = "family_shares"

    owner_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True)
    viewer_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True, index=True)
    report: Mapped[bool] = mapped_column(Boolean, default=True)
    timeline: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ConsentRecord(Base):
    __tablename__ = "consent_records"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    document_version: Mapped[str] = mapped_column(String(40))
    decision: Mapped[str] = mapped_column(String(16))
    agreed_items: Mapped[list[str]] = mapped_column(JSON, default=list)
    agreed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class HealthLinkConsent(Base):
    """건강 앱 연결 선택 동의 이력. 필수 동의(ConsentRecord)와 따로 남긴다."""

    __tablename__ = "health_link_consents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    document_version: Mapped[str] = mapped_column(String(40))
    decision: Mapped[str] = mapped_column(String(16))
    platform: Mapped[str] = mapped_column(String(16))
    agreed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    # 한 사람의 기록 순서(1부터). 같은 시각에 남은 GRANTED/REVOKED의 앞뒤를 가른다.
    seq: Mapped[int] = mapped_column(Integer)
    ip: Mapped[str | None] = mapped_column(String(45), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(255), nullable=True)


class HealthDailySummary(Base):
    """휴대폰 건강 앱에서 올린 하루 요약. 분 단위 원본은 받지 않는다. 날짜는 Asia/Seoul 기준."""

    __tablename__ = "health_daily_summaries"

    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    platform: Mapped[str] = mapped_column(String(16))
    sleep_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    steps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    resting_heart_rate: Mapped[int | None] = mapped_column(Integer, nullable=True)
    blood_pressure_systolic: Mapped[int | None] = mapped_column(Integer, nullable=True)
    blood_pressure_diastolic: Mapped[int | None] = mapped_column(Integer, nullable=True)
    blood_glucose_mg_dl: Mapped[float | None] = mapped_column(Float, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TodoItem(Base):
    """개인 할 일. 가족에게 보이지 않는다.

    USER = 본인이 쓴 할 일(완료하거나 지울 때까지 남는다). SUGGESTED = 그날(Asia/Seoul) 처음 열 때
    질환·걸음 수로 골라 둔 추천 활동. 추천을 지우면 그날 다시 만들지 않도록 dismissed 로 남긴다.
    """

    __tablename__ = "todo_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    title: Mapped[str] = mapped_column(String(100))
    source: Mapped[str] = mapped_column(String(16))
    suggestion_key: Mapped[str | None] = mapped_column(String(40), nullable=True)
    day: Mapped[date | None] = mapped_column(Date, nullable=True)
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dismissed: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ParentProfile(Base):
    __tablename__ = "parent_profiles"

    parent_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True)
    conditions: Mapped[list[str]] = mapped_column(JSON, default=list)
    concerns: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CallRecord(Base):
    __tablename__ = "calls"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    parent_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    child_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    caller_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"), index=True, nullable=True)
    state: Mapped[str] = mapped_column(String(32), default=CallState.CREATED.value, index=True)
    room_name: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    recording_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    recording_disabled_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    accepted_request_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    time_slot: Mapped[str | None] = mapped_column(String(32), nullable=True)
    duration_sec: Mapped[int | None] = mapped_column(Integer, nullable=True)
    parent_speech_sec: Mapped[int | None] = mapped_column(Integer, nullable=True)
    asked_question_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    raw_audio_purged_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    processing_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    processing_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    processing_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    processing_claimed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    room_closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    report_notified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # 분석이 어디서 오래 걸리는지 보려고 남기는 단계별 초: waitSec(통화 끝 → 분석 시작),
    # sttSec, analysisSec(추출·요약·음향), totalSec(통화 끝 → 분석 끝).
    analysis_timing: Mapped[dict[str, float] | None] = mapped_column(JSON, nullable=True)
    # 받는 사람에게 보낸 전화 알림 결과: result(PushResult, 기기 하나라도 SENT 면 SENT),
    # at(보낸 시각), devices([{platform, result}] 기기마다). 이 기록이 생기기 전 통화는 비어 있다.
    incoming_push: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    # 이 통화에 쓴 외부 AI 사용량(공급자 응답이 알려 준 값의 합, services/usage.py 의 칸 이름).
    # 칸이 없으면 그 공급자를 부르지 않았고, null 이면 불렀지만 응답에 값이 없었다.
    ai_usage: Mapped[dict[str, float | None] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    @property
    def effective_caller_id(self) -> str:
        return self.caller_id or self.child_id

    @property
    def callee_id(self) -> str:
        return self.child_id if self.effective_caller_id == self.parent_id else self.parent_id


class QuestionTtsGrant(Base):
    __tablename__ = "question_tts_grants"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    call_id: Mapped[str] = mapped_column(ForeignKey("calls.id"), index=True)
    question_id: Mapped[str] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )


class AudioAsset(Base):
    __tablename__ = "audio_assets"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    call_id: Mapped[str] = mapped_column(ForeignKey("calls.id"), index=True)
    kind: Mapped[str] = mapped_column(String(32), index=True)
    uri: Mapped[str] = mapped_column(Text)
    content_type: Mapped[str] = mapped_column(String(80), default="audio/ogg")
    duration_sec: Mapped[float | None] = mapped_column(Float, nullable=True)
    sample_rate: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default=AssetStatus.PENDING.value)
    egress_id: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    track_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    uploaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Transcript(Base):
    __tablename__ = "transcripts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    call_id: Mapped[str] = mapped_column(ForeignKey("calls.id"), unique=True, index=True)
    provider: Mapped[str] = mapped_column(String(80))
    excluded: Mapped[bool] = mapped_column(Boolean, default=False)
    exclusion_reason: Mapped[str | None] = mapped_column(String(48), nullable=True)
    parent_speech_sec: Mapped[int] = mapped_column(Integer, default=0)
    segments: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RepeatEvent(Base):
    __tablename__ = "repeat_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    call_id: Mapped[str] = mapped_column(ForeignKey("calls.id"), index=True)
    speaker: Mapped[str] = mapped_column(String(16), default=UserRole.PARENT.value)
    start_ms: Mapped[int] = mapped_column(Integer)
    end_ms: Mapped[int] = mapped_column(Integer)
    category: Mapped[str] = mapped_column(String(32))
    matched_text: Mapped[str] = mapped_column(Text)
    rule_id: Mapped[str] = mapped_column(String(64))
    confidence: Mapped[float] = mapped_column(Float)
    rule_version: Mapped[str] = mapped_column(String(24))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class HealthExtraction(Base):
    __tablename__ = "health_extractions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    call_id: Mapped[str] = mapped_column(ForeignKey("calls.id"), unique=True, index=True)
    parse_status: Mapped[str] = mapped_column(String(16))
    symptom: Mapped[str | None] = mapped_column(Text, nullable=True)
    medication: Mapped[str | None] = mapped_column(Text, nullable=True)
    activity: Mapped[str | None] = mapped_column(Text, nullable=True)
    sleep: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_transcript: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 부모 발화에 응급 표현이 있을 때 저장하는 고정 안내 문구(guardrail.SAFETY_NOTICE).
    safety_notice: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 통화에서 오간 이야기 한두 문장. 분석에서 빠진 짧은 통화(parse_status EXCLUDED)에도 남긴다.
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ExtractionEvidence(Base):
    __tablename__ = "extraction_evidence"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    call_id: Mapped[str] = mapped_column(ForeignKey("calls.id"), unique=True, index=True)
    facts: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    schema_version: Mapped[str] = mapped_column(String(24), default="v2")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AcousticFeature(Base):
    __tablename__ = "acoustic_features"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    call_id: Mapped[str] = mapped_column(ForeignKey("calls.id"), index=True)
    audio_source: Mapped[str] = mapped_column(String(24))
    metric: Mapped[str] = mapped_column(String(32), index=True)
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    unit: Mapped[str] = mapped_column(String(24))
    status: Mapped[str] = mapped_column(String(24))
    unmeasurable_reason: Mapped[str | None] = mapped_column(String(48), nullable=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AcousticAnalysisRun(Base):
    __tablename__ = "acoustic_analysis_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    call_id: Mapped[str] = mapped_column(ForeignKey("calls.id"), unique=True, index=True)
    analyzer_version: Mapped[str] = mapped_column(String(48))
    cough_detector_version: Mapped[str] = mapped_column(String(48))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Baseline(Base):
    __tablename__ = "baselines"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    parent_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    metric: Mapped[str] = mapped_column(String(32), index=True)
    time_slot: Mapped[str] = mapped_column(String(32))
    kind: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16))
    sample_count: Mapped[int] = mapped_column(Integer)
    required_count: Mapped[int] = mapped_column(Integer)
    median: Mapped[float | None] = mapped_column(Float, nullable=True)
    mad: Mapped[float | None] = mapped_column(Float, nullable=True)
    window_from: Mapped[date] = mapped_column(Date)
    window_to: Mapped[date] = mapped_column(Date)
    anchor_set_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ChangeSignal(Base):
    __tablename__ = "change_signals"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    parent_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    call_id: Mapped[str] = mapped_column(ForeignKey("calls.id"), index=True)
    metric: Mapped[str] = mapped_column(String(32))
    time_slot: Mapped[str] = mapped_column(String(32))
    vs_anchor: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    vs_rolling: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    consecutive_weeks: Mapped[int] = mapped_column(Integer, default=0)
    promoted: Mapped[bool] = mapped_column(Boolean, default=False)
    acute: Mapped[bool] = mapped_column(Boolean, default=False)
    summary_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    acute_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Report(Base):
    __tablename__ = "reports"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    parent_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    period: Mapped[str] = mapped_column(String(16))
    from_date: Mapped[date] = mapped_column(Date)
    to_date: Mapped[date] = mapped_column(Date)
    state: Mapped[str] = mapped_column(String(32))
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSON)
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OpsAccountFlag(Base):
    """운영 지표에서 뺄 팀·시험 계정 표시.

    계정 삭제 흐름을 건드리지 않도록 users 에 외래 키를 걸지 않는다. 지워진 계정의 줄은
    지표 계산에서 그냥 매칭되지 않는다.
    """

    __tablename__ = "ops_account_flags"

    user_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    internal: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    # 테스트 그룹(OpsCohort). 비어 있으면 미정. 운영 화면에서만 쓰고 앱에는 보이지 않는다.
    cohort: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # 결제 미리 켜기. 전체 결제(BILLING_LAUNCH_AT)를 켜기 전에 이 계정의 가족만 결제가 켜진 것으로
    # 본다(App Store 심사·팀 시험). 지표 계산에는 쓰지 않는다.
    billing_preview: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AppEvent(Base):
    """앱이 보낸 이용 기록. 정해진 이름·코드값과 ID·시각·플랫폼·앱 버전만 담는다.

    질환·리포트 문장·통화 내용·전화번호 같은 값은 어떤 칸에도 넣지 않는다. 계정 삭제 흐름을
    건드리지 않도록 외래 키를 걸지 않고, 계정·통화를 지울 때 이 표의 줄도 같이 정리한다.
    """

    __tablename__ = "app_events"
    __table_args__ = (
        # 사용자별 하루 상한을 셀 때(user_id, received_at) 쓰고, user_id 만으로 찾을 때도 쓴다.
        Index("ix_app_events_user_id_received_at", "user_id", "received_at"),
        # 계정·통화를 지울 때 다른 사람 줄의 대상·통화 ID 를 비우는 UPDATE 가 표를 훑지 않게.
        # 대부분의 줄은 두 칸이 비어 있으므로 값이 있는 줄만 색인한다.
        Index(
            "ix_app_events_subject_id",
            "subject_id",
            postgresql_where=text("subject_id IS NOT NULL"),
            sqlite_where=text("subject_id IS NOT NULL"),
        ),
        Index(
            "ix_app_events_call_id",
            "call_id",
            postgresql_where=text("call_id IS NOT NULL"),
            sqlite_where=text("call_id IS NOT NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    # 로그인 전 단계 기록(익명)은 비어 있다.
    user_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    name: Mapped[str] = mapped_column(String(40))
    code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    subject_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    call_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    platform: Mapped[str] = mapped_column(String(16))
    app_version: Mapped[str] = mapped_column(String(40))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )


class AnalysisUsage(Base):
    """분석 분량 원장. 음성 인식(STT)을 시작한 통화마다 한 줄, 통화 길이(duration_sec)를 남긴다.

    통화 행이 지워져도 그 달 분량이 줄지 않게 통화·사용자 외래 키를 걸지 않는다. 계정을 지우면
    그 사람 ID 칸만 비운다. month 는 한국 시간 'YYYY-MM'(줄을 남긴 때).
    """

    __tablename__ = "analysis_usage"

    call_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    parent_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    child_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    month: Mapped[str] = mapped_column(String(7), index=True)
    seconds: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class UserEntitlement(Base):
    """RevenueCat 에서 읽은 그 사람의 프리미엄 구독. active_until 이 지금보다 뒤면 유효하다."""

    __tablename__ = "user_entitlements"

    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), primary_key=True)
    active_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    store: Mapped[str | None] = mapped_column(String(32), nullable=True)
    product_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    environment: Mapped[str | None] = mapped_column(String(16), nullable=True)
    will_renew: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RevenueCatEvent(Base):
    """이미 처리한 RevenueCat 웹훅(event.id). 재시도로 같은 이벤트가 다시 와도 한 번만 반영한다."""

    __tablename__ = "revenuecat_events"

    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    type: Mapped[str] = mapped_column(String(40))
    app_user_id: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    environment: Mapped[str | None] = mapped_column(String(16), nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SymptomNote(Base):
    """가족이 직접 남긴 건강 메모(「직접 기록」). parent_id = 대상 사용자, author_id = 쓴 사람.

    observed_on 은 일이 있었던 서울 날짜. 리포트 스냅샷에는 넣지 않고 타임라인·진료 전 요약에서만
    읽는다.
    """

    __tablename__ = "symptom_notes"
    __table_args__ = (
        Index("ix_symptom_notes_parent_id_observed_on", "parent_id", "observed_on"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    parent_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    # 계정 삭제 때 그 사람이 쓴 메모를 찾는다.
    author_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    observed_on: Mapped[date] = mapped_column(Date)
    category: Mapped[str] = mapped_column(String(16))
    text: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
