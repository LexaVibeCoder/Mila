"""Settings and assignment rules for media analyzers."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

MediaKind = Literal["photo", "video", "video_note", "voice", "audio", "animation", "sticker", "document"]
MEDIA_KINDS: tuple[MediaKind, ...] = (
    "photo", "video", "video_note", "voice", "audio", "animation", "sticker", "document",
)
AUDIO_KINDS = ("voice", "audio")


class AnalyzerSettings(BaseModel):
    """Public settings shared by environment and Observatory analyzers."""

    model_config = ConfigDict(str_strip_whitespace=True)

    model: str = Field(min_length=1)
    provider: Literal["api", "chatgpt"] = "api"
    fallback_id: str = Field(default="", pattern=r"^[a-zA-Z0-9_-]{0,64}$")
    api_base: str = ""
    temperature: float = Field(default=0.7, ge=0, le=2)
    max_tokens: int = Field(default=8192, ge=1)
    reasoning_effort: Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"] | None = None
    extra_body: dict[str, Any] = Field(default_factory=dict)
    kinds: list[MediaKind] = Field(default_factory=list, max_length=len(MEDIA_KINDS))

    @model_validator(mode="after")
    def check_audio(self):
        if self.provider == "chatgpt" and any(kind in AUDIO_KINDS for kind in self.kinds):
            raise ValueError("Для аудио нужен отдельный анализатор с поддержкой звука.")
        return self

    @field_validator("kinds")
    @classmethod
    def unique_kinds(cls, kinds):
        if len(kinds) != len(set(kinds)):
            raise ValueError("Типы медиа должны быть уникальными")
        return kinds


class MediaAnalyzer(AnalyzerSettings):
    """Identified analyzer returned to the Observatory."""

    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")


class EnvironmentAnalyzer(MediaAnalyzer):
    """Analyzer definition whose credentials are available only in the environment."""

    api_key: SecretStr = Field(default=SecretStr(""), exclude=True)


def resolve_analyzers(saved: dict, legacy: dict) -> list[MediaAnalyzer]:
    """Apply saved assignments, then fill unassigned types from the environment."""
    from config import settings

    explicit_kinds = {kind for row in settings.MEDIA_ANALYZERS for kind in row.kinds}
    defaults = [MediaAnalyzer.model_validate(row.model_dump()) for row in settings.MEDIA_ANALYZERS]
    shared = []
    for role, kinds in (("visual", [k for k in MEDIA_KINDS if k not in AUDIO_KINDS]),
                        ("audio", AUDIO_KINDS)):
        kinds = [kind for kind in kinds if kind not in explicit_kinds]
        model = legacy[f"{role}_model"] or legacy["model"]
        if not kinds or not model.strip():
            continue
        role_override = (legacy[f"{role}_model"] or legacy[f"{role}_api_base"]
                         or getattr(settings, f"MEDIA_{role.upper()}_API_KEY"))
        if role_override:
            defaults.append(MediaAnalyzer(id=f"legacy-{role}", model=model, kinds=kinds,
                                          api_base=legacy[f"{role}_api_base"] or legacy["api_base"],
                                          temperature=settings.MAIN_LLM_TEMPERATURE))
        else:
            shared.extend(kinds)
    if shared:
        defaults.append(MediaAnalyzer(id="legacy-shared", model=legacy["model"], kinds=shared,
                                      api_base=legacy["api_base"], temperature=settings.MAIN_LLM_TEMPERATURE))

    result = [MediaAnalyzer.model_validate({**value, "id": key}) for key, value in saved.items()]
    seen_ids = set(saved)
    assigned = {kind for row in result for kind in row.kinds}
    for row in defaults:
        available = [kind for kind in dict.fromkeys(row.kinds) if kind not in assigned]
        if row.id not in seen_ids and available:
            result.append(row.model_copy(update={"kinds": available}))
            assigned.update(available)
            seen_ids.add(row.id)
    return result


def analyzer_api_key(analyzer: MediaAnalyzer) -> str:
    """Resolve credentials without exposing them through model settings."""
    from config import settings

    secret = next((row.api_key.get_secret_value() for row in settings.MEDIA_ANALYZERS
                   if row.id == analyzer.id), "")
    if analyzer.id in ("legacy-visual", "legacy-audio"):
        role = analyzer.id.removeprefix("legacy-").upper()
        secret = getattr(settings, f"MEDIA_{role}_API_KEY")
    return secret.strip() or settings.MEDIA_LLM_API_KEY.strip() or settings.LLM_API_KEY
