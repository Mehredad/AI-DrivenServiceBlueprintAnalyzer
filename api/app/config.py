from functools import lru_cache
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _strip_bom(v: str) -> str:
    """Strip UTF-8 BOM that Windows PowerShell prepends when piping env vars."""
    return v.encode("utf-8").decode("utf-8-sig").strip() if isinstance(v, str) else v


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    @field_validator(
        "database_url", "supabase_url", "supabase_service_key",
        "secret_key", "gemini_api_key", "nim_api_key", "google_client_id",
        "groq_api_key", "cerebras_api_key", "openrouter_api_key", "github_token",
        "allowed_origins",
        mode="before",
    )
    @classmethod
    def strip_bom_from_env(cls, v: object) -> object:
        return _strip_bom(v) if isinstance(v, str) else v

    # ── App
    app_name: str = "Blueprint AI"
    environment: str = "development"
    log_level: str = "INFO"
    port: int = 8000

    # ── Database (Supabase PostgreSQL)
    database_url: str = ""

    # ── Supabase (Realtime)
    supabase_url: str = ""
    supabase_service_key: str = ""

    # ── Auth
    secret_key: str = "dev-secret-change-in-production"
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 60
    refresh_token_expire_days: int = 7

    # ── AI providers — all free tiers. Each model has its OWN free quota, so the
    #    agent rotates across several models to multiply the daily allowance.
    #    Model IDs can be overridden with env vars without a code change.

    # Google Gemini (AI Studio free tier) — largest context, reads attachments.
    # gemini-2.5-* is restricted to legacy users; Google recommends 3.8 Flash.
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.8-flash"
    gemini_fallback_model: str = "gemini-3.5-flash-lite"

    # Groq (free tier, per-model quotas, very fast). Free TPM is small (~8–12K),
    # so Groq is only used when the prompt fits its per-minute token budget.
    groq_api_key: str = ""
    groq_model: str = "openai/gpt-oss-120b"
    groq_fallback_models: str = "llama-3.3-70b-versatile,openai/gpt-oss-20b"

    # Cerebras — optional (free trial now needs a card). Used only if a key is set.
    cerebras_api_key: str = ""
    cerebras_model: str = "gpt-oss-120b"

    # OpenRouter :free models — optional last-resort pool (~50 requests/day free).
    openrouter_api_key: str = ""
    openrouter_model: str = "openai/gpt-oss-120b:free"

    # ── GitHub (code-to-blueprint). Optional: public repos work without it.
    # A token raises GitHub's API limit and lets the server read private repos it can access.
    github_token: str = ""

    # ── NVIDIA NIM (OpenAI-compatible free tier — for lightweight AI tasks)
    nim_api_key: str = ""
    nim_base_url: str = "https://integrate.api.nvidia.com/v1"
    nim_model: str = "meta/llama-4-scout-17b-16e-instruct"

    # ── Google OAuth (Sign In With Google)
    # Create credentials at console.cloud.google.com → APIs & Services → Credentials
    google_client_id: str = ""

    # ── Transactional email (Resend)
    resend_api_key: str = ""
    from_email: str = "Blueprint AI <onboarding@resend.dev>"
    app_url: str = ""

    # ── CORS
    allowed_origins: str = "http://localhost:3000,http://localhost:8000"

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip() for o in self.allowed_origins.split(",") if o.strip()]

    @property
    def is_production(self) -> bool:
        return self.environment.lower() == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()
