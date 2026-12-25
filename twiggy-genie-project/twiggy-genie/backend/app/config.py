from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent

LOCAL_HOSTS = ["localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*", "[::1]:*"]


def _split(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env", env_ignore_empty=True, extra="ignore"
    )

    database_url: str = f"sqlite:///{(BACKEND_DIR / 'twiggy.db').as_posix()}"
    data_dir: Path = REPO_ROOT / "data" / "raw"

    # Browser origins allowed to call the API and /mcp. 6274 is MCP Inspector.
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173,http://localhost:6274"
    cors_origin_regex: str = ""

    public_base_url: str = ""
    mcp_allowed_hosts: str = ""
    railway_public_domain: str = ""
    render_external_hostname: str = ""
    mcp_request_state_key: str = ""
    mcp_elicitation: bool = True

    enable_eval_token: bool = True
    session_ttl_days: int = 30

    travel_minutes_per_km: float = Field(default=3.0, gt=0)
    enforce_open_hours: bool = False
    timezone: str = "Asia/Kolkata"
    eval_frozen_time: str = ""
    high_value_threshold: int = 2000
    confirmation_ttl_seconds: int = 300
    recheck_ttl_seconds: int = 300

    stage_accepted_seconds: int = 15
    stage_preparing_seconds: int = 45
    stage_out_for_delivery_seconds: int = 120
    stage_delivered_seconds: int = 240

    sse_heartbeat_seconds: float = 15.0
    sse_poll_seconds: float = 1.0
    # Closed below Railway's five-minute request limit; the client reconnects with Last-Event-ID.
    sse_max_seconds: float = 280.0

    llm_provider: str = "gemini"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_thinking_level: str = "medium"
    gemini_base_url: str = "https://generativelanguage.googleapis.com"
    groq_api_key: str = ""
    groq_model: str = "openai/gpt-oss-120b"
    groq_base_url: str = "https://api.groq.com/openai/v1"
    openrouter_api_key: str = ""
    openrouter_model: str = "google/gemini-3.5-flash-lite"
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    # OpenRouter checks that the balance covers the largest reply allowed, which is 65,536 tokens for
    # some models. Groq gets no limit because it counts this number against its tokens per minute.
    openrouter_max_tokens: int = Field(default=2048, ge=0)
    # Gemini's free tier allows 15. Calls beyond this wait their turn; 0 means no limit.
    gemini_requests_per_minute: int = Field(default=15, ge=0)
    llm_timeout_seconds: float = 60.0
    llm_max_attempts: int = Field(default=3, ge=1)
    llm_backoff_seconds: float = Field(default=1.0, ge=0, allow_inf_nan=False)
    # A provider that needs longer than this is skipped while another one is ready.
    llm_max_backoff_seconds: float = Field(default=10.0, ge=0, allow_inf_nan=False)
    # Longest total wait inside one model call when no provider is ready. Limits reset each minute.
    llm_max_wait_seconds: float = Field(default=75.0, ge=0, allow_inf_nan=False)
    genie_max_steps: int = 10
    chat_turns_per_minute: int = 30
    auth_attempts_per_minute: int = 20

    @field_validator("database_url")
    @classmethod
    def _use_psycopg(cls, value: str) -> str:
        for prefix in ("postgres://", "postgresql://"):
            if value.startswith(prefix):
                return "postgresql+psycopg://" + value.removeprefix(prefix)
        return value

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.rstrip("/") for origin in _split(self.cors_origins)]

    @property
    def public_hosts(self) -> list[str]:
        """Hosts this deployment answers on, from explicit config or the platform's own variables."""
        hosts = _split(self.mcp_allowed_hosts)
        if self.public_base_url:
            hosts.append(urlsplit(self.public_base_url).netloc)
        hosts += [h for h in (self.railway_public_domain, self.render_external_hostname) if h]
        return hosts

    @property
    def llm_configured(self) -> bool:
        return bool(self.gemini_api_key or self.groq_api_key or self.openrouter_api_key)


@lru_cache
def get_settings() -> Settings:
    return Settings()
