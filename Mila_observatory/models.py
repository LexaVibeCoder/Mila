"""
Pydantic models for Mila Observatory API.
"""

from typing import Annotated, Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field, HttpUrl, PlainSerializer, StringConstraints, field_validator

from core.local_time import local_iso
from core.memory.portraits import MAX_ITEMS, MAX_ITEM_LENGTH

LocalTimestamp = Annotated[str, PlainSerializer(local_iso, return_type=str)]


# ─── Dashboard ───────────────────────────────────────────────

class PresenceInfo(BaseModel):
    state: str = "rest"
    focus_chat_id: Optional[str] = None
    focus_user_name: Optional[str] = None
    note: str = ""
    updated_at: Optional[LocalTimestamp] = None


class StatusResponse(BaseModel):
    status: str = Field(..., description="online or offline")
    uptime: Optional[float] = None
    model: str = ""
    messages_total: int = 0
    memories_total: int = 0
    last_activity: Optional[LocalTimestamp] = None
    sleep_mode: bool = False
    runtime_config_version: int = 0
    presence: Optional[PresenceInfo] = None


class EventItem(BaseModel):
    timestamp: str
    type: str
    description: str


class TurnLatency(BaseModel):
    count: int = 0
    p50_seconds: Optional[float] = None
    p95_seconds: Optional[float] = None


class RecentTurn(BaseModel):
    filename: str
    timestamp: str
    kind: str
    success: bool
    duration_seconds: Optional[float] = None


class DashboardResponse(BaseModel):
    status: StatusResponse
    recent_events: List[EventItem] = []
    turn_latency: TurnLatency = Field(default_factory=TurnLatency)
    recent_turns: List[RecentTurn] = Field(default_factory=list)


# ─── Model ───────────────────────────────────────────────────

class ModelParams(BaseModel):
    provider: Optional[Literal["api", "chatgpt"]] = None
    fallback_id: Optional[str] = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{0,64}$")
    model: Optional[str] = None
    api_base: Optional[str] = None
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    top_p: Optional[float] = None
    frequency_penalty: Optional[float] = None
    presence_penalty: Optional[float] = None
    tool_choice: Optional[str] = Field(default=None, pattern="^(required|auto|none)$")
    reasoning_effort: Optional[str] = Field(
        default=None, pattern="^(none|minimal|low|medium|high|xhigh|max)$"
    )
    extra_body: Optional[Dict[str, Any]] = None


class NativeMediaParams(BaseModel):
    photo: Optional[bool] = None
    voice: Optional[bool] = None
    audio: Optional[bool] = None
    video: Optional[bool] = None
    video_note: Optional[bool] = None
    animation: Optional[bool] = None
    sticker: Optional[bool] = None
    document: Optional[bool] = None


class MainModelParams(ModelParams):
    native_media: Optional[NativeMediaParams] = None


class DecisionModelParams(BaseModel):
    model: Optional[str] = None
    api_base: Optional[str] = None


class MediaModelParams(DecisionModelParams):
    visual_model: Optional[str] = None
    visual_api_base: Optional[str] = None
    audio_model: Optional[str] = None
    audio_api_base: Optional[str] = None


class SavedModelParams(BaseModel):
    model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    api_base: HttpUrl

    @field_validator("api_base")
    @classmethod
    def check_api_base(cls, value: HttpUrl) -> HttpUrl:
        if value.username is not None or value.password is not None:
            raise ValueError("Укажите API-адрес без логина и пароля.")
        return value


class SavedModel(SavedModelParams):
    id: str


class ModelResponse(BaseModel):
    main: Dict[str, Any]
    night: Dict[str, Any] = Field(default_factory=dict)
    media: Dict[str, Any] = Field(default_factory=dict)
    decision: Dict[str, Any] = Field(default_factory=dict)
    saved_models: List[SavedModel] = Field(default_factory=list)


class TestQueryRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=2000)
    client_type: str = Field(default="main", pattern="^(main|night)$")
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None


class TestQueryResponse(BaseModel):
    success: bool
    response: str = ""
    error: Optional[str] = None
    timing: str = ""
    model: str = ""
    client_type: str = ""


# ─── Memory ──────────────────────────────────────────────────

class MemoryItem(BaseModel):
    mem_id: str
    user_id: str
    content: str
    type: str = "fact"
    tag: Optional[str] = None
    importance: float = 0.5
    confidence: float = 0.5
    source_chat_id: Optional[str] = None
    source_message_id: Optional[str] = None
    created_at: Optional[LocalTimestamp] = None
    last_accessed_at: Optional[LocalTimestamp] = None
    # Whether the row has a vector in FAISS and is therefore searchable.
    faiss_id: Optional[int] = None
    indexed: bool = False


class MemoryListResponse(BaseModel):
    items: List[MemoryItem]
    total: int
    page: int
    limit: int


class MemoryUserGroup(BaseModel):
    user_id: str
    display_name: str
    count: int


class MemoryReviewStatus(BaseModel):
    status: Literal["idle", "running", "completed", "failed"] = "idle"
    reviewed: int = 0
    removed: int = 0
    shortened: int = 0
    skipped: int = 0
    pending_index: int = 0
    error: Optional[str] = None


class MemoryCreateRequest(BaseModel):
    user_id: str = "user"
    content: str = Field(..., min_length=1, max_length=5000)
    type: str = "fact"
    tag: Optional[str] = None
    importance: float = 0.5
    source_chat_id: Optional[str] = None


class MemoryUpdateRequest(BaseModel):
    content: Optional[str] = None
    type: Optional[str] = None
    tag: Optional[str] = None
    importance: Optional[float] = None


# ─── Tools ───────────────────────────────────────────────────

class ToolStatus(BaseModel):
    name: str
    enabled: bool
    description: str = ""


class ToolsResponse(BaseModel):
    tools: List[ToolStatus]


class ToolUpdateRequest(BaseModel):
    enabled: bool


# ─── Persona ─────────────────────────────────────────────────

class PersonaResponse(BaseModel):
    custom_text: str = ""
    parameters: Dict[str, float] = {}
    using_custom: bool = False


class PersonaUpdateRequest(BaseModel):
    custom_text: Optional[str] = None
    parameters: Optional[Dict[str, float]] = None


# ─── Pipeline ────────────────────────────────────────────────

class PipelineGroupInfo(BaseModel):
    topic: str
    mode: Literal["active", "shadow"]
    kind: Literal["notification", "dialog", "legacy"]
    status: Literal["success", "error", "unconfirmed"]
    decision: str | None = None
    outcome: str


class PipelineLogItem(BaseModel):
    group: PipelineGroupInfo | None = None
    filename: str
    timestamp: str
    user_message: str = ""
    chat_id: str = ""
    display_name: str = ""
    user_id: str = ""
    success: bool = True
    error: Optional[str] = None
    timing: Optional[Dict[str, Any]] = None
    actions_count: int = 0
    iterations: int = 0


class PipelineLogListResponse(BaseModel):
    items: List[PipelineLogItem]
    total: int
    page: int
    limit: int


class PipelineChatItem(BaseModel):
    group: PipelineGroupInfo | None = None
    chat_id: str
    display_name: str = ""
    user_id: str = ""
    count: int = 0
    last_timestamp: str = ""
    last_message: str = ""


class PipelineChatsResponse(BaseModel):
    items: List[PipelineChatItem]
    total: int


class PipelineActivityResponse(BaseModel):
    as_of: str
    entries: List[str]


class PipelineLogDetailResponse(BaseModel):
    filename: str
    data: Dict[str, Any]


# ─── Users ───────────────────────────────────────────────────

class UserItem(BaseModel):
    user_id: str
    display_name: str = ""
    user_name: Optional[str] = None
    preferred_name: Optional[str] = None
    relationship_type: str = "auto"
    sentiment: float = 0.0
    closeness: str = "stranger"
    closeness_label: str = ""
    appearance_description: Optional[str] = None
    memories_count: int = 0
    messages_count: int = 0
    chats_count: int = 0
    last_activity: Optional[LocalTimestamp] = None


class UserListResponse(BaseModel):
    items: List[UserItem]
    total: int


class UserChatInfo(BaseModel):
    chat_id: str
    chat_name: str = ""
    messages_count: int = 0
    last_time: Optional[LocalTimestamp] = None


class UserMessageItem(BaseModel):
    chunk_id: str = ""
    chat_id: str = ""
    chat_name: str = ""
    content: str = ""
    kind: str = "text"
    time_start: Optional[LocalTimestamp] = None


class UserMessageListResponse(BaseModel):
    items: List[UserMessageItem]
    total: int
    page: int
    limit: int


class SavedPortrait(BaseModel):
    portrait: str
    card: str
    items: list[str]
    updated_at: LocalTimestamp
    revision: str


class PortraitUpdateRequest(BaseModel):
    items: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1,
                                                  max_length=MAX_ITEM_LENGTH)]] = Field(
        min_length=1, max_length=MAX_ITEMS,
    )
    revision: str | None


class UserDetailResponse(UserItem):
    chats: List[UserChatInfo] = []
    recent_memories: List[MemoryItem] = []
    recent_messages: List[UserMessageItem] = []
    saved_portrait: Optional[SavedPortrait] = None


class UserUpdateRequest(BaseModel):
    user_name: Optional[str] = None
    preferred_name: Optional[str] = None
    relationship_type: Optional[str] = None
    sentiment: Optional[float] = None
    appearance_description: Optional[str] = None


class UserMemoryCreateRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=5000)
    type: str = "fact"
    tag: Optional[str] = None
    importance: float = 0.5


class AttitudePoint(BaseModel):
    sentiment: float
    relationship_type: str = ""
    changed_by: str = "manual"
    created_at: Optional[LocalTimestamp] = None


class AttitudeHistoryResponse(BaseModel):
    items: List[AttitudePoint]
    total: int


# ─── Test Chat (Observatory) ─────────────────────────────────

class TestChatSession(BaseModel):
    session_id: str
    title: str = ""
    chat_id: str = ""
    user_name: str = ""
    user_id: str = ""
    alias: str = ""
    state: str = "dialog"
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    message_count: int = 0
    preview: str = ""


class TestChatMessage(BaseModel):
    id: int
    role: str
    kind: str = "text"
    content: str = ""
    created_at: Optional[str] = None
    debug: Optional[Dict[str, Any]] = None


class TestChatSessionDetail(BaseModel):
    has_earlier: bool = False
    session: TestChatSession
    messages: List[TestChatMessage] = []


class TestChatSessionCreateRequest(BaseModel):
    title: Optional[str] = Field(default=None, max_length=120)
    user_name: Optional[str] = Field(default=None, max_length=80)
    state: str = Field(default="dialog", pattern="^(dialog|rest|working)$")


class TestChatSessionUpdateRequest(BaseModel):
    title: Optional[str] = Field(default=None, max_length=120)
    user_name: Optional[str] = Field(default=None, max_length=80)
    state: Optional[str] = Field(default=None, pattern="^(dialog|rest|working)$")


class TestChatSendRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=8000)


class TestChatSendResponse(BaseModel):
    session_id: str
    session: Optional[TestChatSession] = None
    messages: List[TestChatMessage] = []
    debug: Optional[Dict[str, Any]] = None


class TestChatDiaryEntry(BaseModel):
    id: int
    entry_number: int = 0
    content: str = ""
    category: str = "day_entries"
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class TestChatDiaryRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=8000)
    category: str = Field(default="day_entries",
                          pattern="^(day_entries|reflection_entries)$")


class TestChatDiaryUpdateRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=8000)
    category: Optional[str] = Field(
        default=None, pattern="^(day_entries|reflection_entries)$")


class TestChatMeta(BaseModel):
    default_user_name: str
    default_state: str = "dialog"
    states: List[str] = []
    tools: List[str] = []
    model: str = ""


# ─── Config ──────────────────────────────────────────────────

class ConfigResponse(BaseModel):
    config: Dict[str, Any]


class ConfigUpdateRequest(BaseModel):
    updates: Dict[str, Any]


# ─── System ──────────────────────────────────────────────────

class ReloadResponse(BaseModel):
    success: bool
    message: str
    reloaded: List[str] = []
