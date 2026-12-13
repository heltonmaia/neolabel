from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    DATA_DIR: str = "./data"
    SECRET_KEY: str = "dev-secret-change-me"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    FRONTEND_URL: str = "http://localhost:5173"
    API_V1_PREFIX: str = "/api/v1"

    # Google Sign-In (public Client ID — no secret needed for the ID-token flow)
    GOOGLE_CLIENT_ID: str = ""
    # Email allowlist mapping email -> role (relative to backend CWD)
    ACCESS_ALLOWLIST_FILE: str = "../allowlist.json"

    # Emergency email-code access (break-glass v2).
    RESEND_API_KEY: str = ""
    EMAIL_FROM: str = ""
    EMERGENCY_ADMIN_EMAIL: str = ""
    # Invariant: TTL_MINUTES * 60 should be >= COOLDOWN_SECONDS, otherwise an
    # expired code is deleted before the cooldown elapses, weakening the
    # brute-force bound. Defaults (600s vs 60s) satisfy this. (A record that
    # carries wrong guesses is kept past its TTL, so the escalated cooldown
    # below does not depend on this.)
    EMERGENCY_CODE_TTL_MINUTES: int = 10
    EMERGENCY_CODE_MAX_ATTEMPTS: int = 5
    EMERGENCY_CODE_COOLDOWN_SECONDS: int = 60
    # The cooldown doubles for every MAX_ATTEMPTS wrong guesses since the last
    # successful emergency login, up to this ceiling. See SPEC §4.
    EMERGENCY_CODE_MAX_COOLDOWN_SECONDS: int = 86400


settings = Settings()
