from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from app.models import BaselineKind, CallState, Metric, TimeSlot, User, UserRole

# 닉네임: 한글 음절·영문·숫자 2~10자.
NICKNAME_PATTERN = r"^[가-힣A-Za-z0-9]{2,10}$"


def to_camel(value: str) -> str:
    head, *tail = value.split("_")
    return head + "".join(part.capitalize() for part in tail)


class ApiModel(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        from_attributes=True,
        use_enum_values=True,
    )


class ErrorResponse(ApiModel):
    code: str
    message: str


def normalize_phone(value: object) -> object:
    if not isinstance(value, str):
        return value
    phone = value.replace("-", "").replace(" ", "")
    if phone.startswith("+82"):
        phone = "0" + phone[3:]
    return phone


PhoneNumber = Annotated[
    str, Field(pattern=r"^01[016789][0-9]{7,8}$"), BeforeValidator(normalize_phone)
]


class OtpRequest(ApiModel):
    phone: PhoneNumber
    role: UserRole = UserRole.CHILD
    name: str = Field(default="사용자", min_length=1, max_length=80)


class OtpVerify(ApiModel):
    phone: PhoneNumber
    code: str = Field(pattern=r"^[0-9]{6}$")


class RefreshRequest(ApiModel):
    refresh_token: str = Field(min_length=32, max_length=512)


class AppleLoginRequest(ApiModel):
    identity_token: str = Field(min_length=1, max_length=16_384)
    challenge_id: str = Field(min_length=36, max_length=36)
    role: UserRole = UserRole.CHILD
    name: str | None = Field(default=None, max_length=80)


class AppleChallengeResponse(ApiModel):
    challenge_id: str
    nonce: str
    expires_in: int


class GoogleLoginRequest(ApiModel):
    id_token: str = Field(min_length=1, max_length=16_384)
    challenge_id: str = Field(min_length=36, max_length=36)
    # 새 Android 가입은 역할을 보내지 않는다. 저장은 응답 호환용 CHILD.
    role: UserRole | None = None
    name: str | None = Field(default=None, max_length=80)


class KakaoLoginRequest(ApiModel):
    id_token: str = Field(min_length=1, max_length=16_384)
    challenge_id: str = Field(min_length=36, max_length=36)
    name: str | None = Field(default=None, max_length=80)


class GoogleChallengeResponse(ApiModel):
    """Google·카카오 로그인 준비 응답(모양이 같다)."""

    challenge_id: str
    nonce: str
    expires_in: int


class UserView(ApiModel):
    id: str
    role: str
    name: str
    phone: str | None = None
    apple_user_id: str | None = None
    family_id: str | None = None
    nickname: str | None = None
    gender: Literal["MALE", "FEMALE"] | None = None
    birth_date: date | None = None
    email: str | None = None
    marketing_opt_in: bool = False
    signup_completed: bool = False

    @classmethod
    def of(cls, user: User, family_id: str | None) -> UserView:
        return cls(
            id=user.id,
            role=user.role,
            name=user.name,
            phone=user.phone,
            apple_user_id=user.apple_subject,
            family_id=family_id,
            nickname=user.nickname,
            gender=user.gender,
            birth_date=user.birth_date,
            email=user.email,
            marketing_opt_in=user.marketing_opt_in,
            signup_completed=user.nickname is not None,
        )


class AccountProfileUpdate(ApiModel):
    nickname: str = Field(pattern=NICKNAME_PATTERN)
    gender: Literal["MALE", "FEMALE"]
    birth_date: date

    @field_validator("birth_date")
    @classmethod
    def plausible_birth_date(cls, value: date) -> date:
        if not date(1900, 1, 1) <= value <= datetime.now(ZoneInfo("Asia/Seoul")).date():
            raise ValueError("생년월일을 확인해주세요")
        return value


class PreferencesUpdate(ApiModel):
    marketing_opt_in: bool


class ShareUpdate(ApiModel):
    viewer_user_id: str
    report: bool
    timeline: bool


class SharingUpdate(ApiModel):
    shares: list[ShareUpdate]


class TokenResponse(ApiModel):
    access_token: str
    refresh_token: str
    user: UserView


class DeviceCreate(ApiModel):
    platform: Literal["IOS", "ANDROID"]
    token: str
    voip_token: str | None = None
    apns_environment: Literal["sandbox", "production"] | None = None
    call_notifications_enabled: bool = True
    push_token: str | None = None
    report_notifications_enabled: bool = True


class InvitationCreate(ApiModel):
    name: str = Field(min_length=1, max_length=80)
    # Display label only. Anyone can invite anyone in the symmetric family model.
    relation: Literal["MOTHER", "FATHER", "SPOUSE", "CHILD", "SIBLING", "GRANDPARENT", "OTHER"]


class InvitationAccept(ApiModel):
    code: str = Field(pattern=r"^[0-9]{6}$")


class ConsentSubmit(ApiModel):
    document_version: str
    decision: Literal["GRANT", "DENY"]
    scrolled_to_end: bool
    agreed_items: list[str]


HealthPlatform = Literal["HEALTH_CONNECT", "HEALTHKIT"]


class HealthLinkRequest(ApiModel):
    version: str
    platform: HealthPlatform


class HealthDayInput(ApiModel):
    """하루 요약. 그날 기록이 없는 값은 null."""

    day: date = Field(alias="date")
    sleep_minutes: int | None = Field(default=None, ge=0, le=1440)
    steps: int | None = Field(default=None, ge=0, le=100_000)
    resting_heart_rate: int | None = Field(default=None, ge=25, le=220)
    blood_pressure_systolic: int | None = Field(default=None, ge=50, le=260)
    blood_pressure_diastolic: int | None = Field(default=None, ge=30, le=200)
    blood_glucose_mg_dl: float | None = Field(default=None, ge=20, le=600)

    @model_validator(mode="after")
    def diastolic_below_systolic(self) -> HealthDayInput:
        systolic, diastolic = self.blood_pressure_systolic, self.blood_pressure_diastolic
        if systolic is not None and diastolic is not None and diastolic >= systolic:
            raise ValueError("이완기 혈압은 수축기 혈압보다 낮아야 해요")
        return self


class HealthDailyUpload(ApiModel):
    platform: HealthPlatform
    days: list[HealthDayInput] = Field(min_length=1, max_length=35)

    @field_validator("days")
    @classmethod
    def unique_days(cls, value: list[HealthDayInput]) -> list[HealthDayInput]:
        if len({item.day for item in value}) != len(value):
            raise ValueError("같은 날짜를 두 번 보낼 수 없어요")
        return value


Condition = Literal[
    # Figma final design (2026-10-30)
    "FORGETFULNESS",
    "RESPIRATORY",
    "RHINITIS",
    # earlier list, still sent by the iOS app
    "DIABETES",
    "HYPERTENSION",
    "DYSLIPIDEMIA",
    "ASTHMA",
    "OBESITY",
]


class ProfilePut(ApiModel):
    conditions: list[Condition]
    concerns: str | None = Field(default=None, max_length=500)

    @field_validator("conditions")
    @classmethod
    def unique_conditions(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(value))

    @field_validator("concerns")
    @classmethod
    def blank_concerns(cls, value: str | None) -> str | None:
        return value.strip() or None if value is not None else None


class QuestionView(ApiModel):
    question_id: str
    text: str
    condition_code: str | None
    tts_asset_url: str | None
    duration_ms: int | None
    tts_mode: Literal["IOS_LOCAL", "REMOTE_ASSET", "ELEVENLABS_DIRECT"] = "IOS_LOCAL"


class QuestionTtsToken(ApiModel):
    token: str
    voice_id: str
    model_id: str
    output_format: str
    expires_in: int = 900


class AudioConstraints(ApiModel):
    echo_cancellation: bool = True
    noise_suppression: bool = False
    auto_gain_control: bool = False
    dtx: bool = False
    audio_bitrate: int = 48_000
    raw_capture_sample_rate: int = 16_000


class CallCreate(ApiModel):
    callee_id: str


class CallCreated(ApiModel):
    call_id: str
    caller_id: str
    callee_id: str
    raw_capture_required: bool
    livekit_url: str
    room_name: str
    access_token: str
    recording_enabled: bool
    recording_disabled_reason: str | None = None
    recording_disabled_message: str | None = None
    questions: list[QuestionView]
    audio_constraints: AudioConstraints


class CallAcceptRequest(ApiModel):
    request_id: UUID


class CallAccepted(ApiModel):
    call_id: str
    recording_enabled: bool
    livekit_url: str
    room_name: str
    access_token: str
    raw_capture_required: bool
    audio_constraints: AudioConstraints


class RawAudioUploadRequest(ApiModel):
    content_type: str
    duration_sec: float
    sample_rate: int


class RawAudioComplete(ApiModel):
    asset_id: str


class CallView(ApiModel):
    call_id: str
    parent_id: str
    child_id: str
    state: CallState | str
    time_slot: TimeSlot | str | None
    started_at: datetime
    ended_at: datetime | None
    duration_sec: int | None
    recorded: bool
    parent_speech_sec: int | None
    asked_question_ids: list[str]
    raw_audio_purged_at: datetime | None


class TranscriptSegment(ApiModel):
    segment_id: str
    speaker: Literal["PARENT", "CHILD"]
    start_ms: int
    end_ms: int
    text: str
    words: list[dict[str, Any]] = Field(default_factory=list)


class RepeatEventView(ApiModel):
    start_ms: int
    end_ms: int
    category: Literal["REPEAT_REQUEST", "HEARING_DIFFICULTY", "CLARIFICATION"]
    matched_text: str
    rule_id: str
    confidence: float
    rule_version: str


class TranscriptView(ApiModel):
    call_id: str
    provider: str
    excluded: bool
    exclusion_reason: str | None
    parent_speech_sec: int
    segments: list[TranscriptSegment]
    repeat_events: list[RepeatEventView] = Field(default_factory=list)
    repeat_request_count: int = 0
    repeat_requests_per_minute: float = 0


class ExtractionFact(ApiModel):
    category: Literal["symptom", "medication", "activity", "sleep"] = Field(
        description="허용된 건강 대화 범주"
    )
    summary: str = Field(min_length=1, max_length=240, description="부모 진술의 중립적 요약")
    polarity: Literal["PRESENT", "ABSENT", "UNCERTAIN"]
    evidence_segment_ids: list[str] = Field(min_length=1, description="근거가 된 PARENT segment ID")


class ExtractionPayload(ApiModel):
    symptom: str | None = Field(default=None, description="관찰되거나 직접 언급된 증상")
    medication: str | None = Field(default=None, description="복약 여부나 변화")
    activity: str | None = Field(default=None, description="활동량이나 일상 활동")
    sleep: str | None = Field(default=None, description="수면 상태나 변화")
    facts: list[ExtractionFact] = Field(default_factory=list)


class GeminiExtractionResponse(ApiModel):
    facts: list[ExtractionFact] = Field(
        default_factory=list,
        max_length=4,
        description="범주별 최대 한 건, 근거가 없으면 빈 배열",
    )


class GeminiSummaryResponse(ApiModel):
    summary: str = Field(default="", description="통화 내용 한두 문장, 내용이 없으면 빈 문자열")


class ExtractionView(ExtractionPayload):
    call_id: str
    # EXCLUDED: 분석에서 빠진 통화에 응급 안내만 남긴 행
    parse_status: Literal["OK", "FAILED", "EXCLUDED"]
    raw_transcript: str | None = None
    safety_notice: str | None = None
    summary: str | None = None


class AcousticFeatureView(ApiModel):
    metric: Metric | str
    value: float | None
    unit: str
    status: Literal["OK", "UNMEASURABLE"]
    unmeasurable_reason: str | None


class ComparisonView(ApiModel):
    delta_pct: float
    direction: Literal["UP", "DOWN", "STABLE"]
    robust_z: float
    significant: bool


class BaselineView(ApiModel):
    parent_id: str
    metric: Metric | str
    time_slot: TimeSlot | str
    kind: BaselineKind | str
    status: Literal["COLLECTING", "READY", "UNSCORABLE"]
    sample_count: int
    required_count: int
    remaining_calls: int | None
    median: float | None
    mad: float | None
    window_from: date
    window_to: date
    anchor_set_at: datetime | None
    anchor_age_weeks: int | None
    computed_at: datetime


class ChangeSignalView(ApiModel):
    signal_id: str
    metric: Metric | str
    time_slot: TimeSlot | str
    vs_anchor: ComparisonView | None
    vs_rolling: ComparisonView | None
    consecutive_weeks: int
    promoted: bool
    acute: bool
    summary_text: str | None
    acute_text: str | None
    observed_at: datetime


class ReportView(ApiModel):
    parent_id: str
    period: Literal["WEEKLY", "MONTHLY"]
    from_: date = Field(alias="from")
    to: date
    state: Literal["READY", "EMPTY", "BASELINE_COLLECTING"]
    empty_message: str | None = None
    disclaimer: str
    advisory: str | None = None
    promoted_signals: list[dict[str, Any]]
    acute_signals: list[dict[str, Any]]
    conversation_items: dict[str, list[str]]
    repeat_observation: dict[str, Any]
    acoustic_trends: list[dict[str, Any]]
    analyzed_call_count: int
    issued_at: datetime
    # [{callId, observedAt, text}] 응급 표현이 있었던 통화. 없으면 빈 배열.
    safety_notices: list[dict[str, Any]] = Field(default_factory=list)


class TodoCreate(ApiModel):
    title: str = Field(min_length=1, max_length=100)

    @field_validator("title")
    @classmethod
    def stripped_title(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("할 일을 적어주세요")
        return value


class TodoUpdate(ApiModel):
    done: bool


SymptomNoteCategory = Literal["SYMPTOM", "MEDICATION", "SLEEP", "MEAL", "MEMORY", "OTHER"]


class SymptomNoteCreate(ApiModel):
    observed_on: date
    category: SymptomNoteCategory
    text: str = Field(min_length=1, max_length=200)

    # 길이(1~200자)는 앞뒤 공백을 지운 뒤 잰다.
    @field_validator("text", mode="before")
    @classmethod
    def stripped_text(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip()
            if not value:
                raise ValueError("기록할 내용을 적어주세요")
        return value


class AppEventIn(ApiModel):
    """앱 이용 기록 하나. 모르는 이름·코드는 오류가 아니라 서버가 버린다."""

    id: UUID
    name: str = Field(min_length=1, max_length=64)
    at: datetime = Field(description="일이 일어난 시각(UTC ISO 8601)")
    platform: Literal["IOS", "ANDROID"]
    app_version: str = Field(min_length=1, max_length=40, description="「버전 (빌드)」")
    code: str | None = Field(default=None, max_length=64)
    subject_id: str | None = Field(default=None, max_length=64)
    call_id: str | None = Field(default=None, max_length=64)


class AppEventBatch(ApiModel):
    events: list[AppEventIn] = Field(max_length=50)


class AnonymousEventBatch(ApiModel):
    events: list[AppEventIn] = Field(max_length=20)


class EventsAccepted(ApiModel):
    accepted: int
