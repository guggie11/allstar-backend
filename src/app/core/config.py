from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    APP_NAME: str = "ALLSTAR"
    DEBUG: bool = False
    DATABASE_URL: str = "postgresql+psycopg://allstar:allstar@localhost:5432/allstar"
    REDIS_URL: str = "redis://localhost:6379/0"
    SECRET_KEY: str = "changeme-generate-a-long-random-string"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    CORS_ORIGINS: str = "http://localhost:5173"

    # Added Phase 1
    SMTP_HOST: str = "localhost"
    SMTP_PORT: int = 1025
    # Lark Mail: smtp.larksuite.com, port 465, SMTP_SSL=true, login as noreply@.
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_SSL: bool = False  # implicit TLS from the first byte (port 465)
    SMTP_STARTTLS: bool = False  # upgrade a plain connection (port 587)
    MAIL_FROM: str = "noreply@allstar.local"
    MAIL_FROM_NAME: str = "ALLSTAR Inline Skate"
    # Replies to automatic mail land here (a person reads it); empty = none.
    MAIL_REPLY_TO: str = ""
    MAIL_LOGO_URL: str = "https://allstarinlineskate.com/apple-touch-icon.png"
    # Self-service registration for parents and adult athletes (design board 09).
    # Separate from ALLOW_REGISTRATION, which opens the generic template sign-up
    # and lets Google create bare accounts; this one only opens /registration.
    REGISTRATION_OPEN: bool = False
    # Date of the Terms of Service / Privacy Policy agreed to at registration.
    REGISTRATION_TERMS_VERSION: str = "2026-12-18"
    FRONTEND_URL: str = "http://localhost:5173"
    # Tandai cookie auth Secure; wajib true bila situs dilayani lewat HTTPS.
    COOKIE_SECURE: bool = False
    # Pendaftaran mandiri lewat /auth/register; mati kecuali diaktifkan.
    ALLOW_REGISTRATION: bool = False
    ALGORITHM: str = "HS256"
    # Profil anak Tahap 3 (Dokumen & Galeri): private file storage root — never
    # under /static, never a public URL (contract §Storage & security).
    PRIVATE_UPLOAD_DIR: str = "/app/var/private"
    # Document/photo upload rate limit, per user (fallback: per IP if
    # unauthenticated) — a string so tests can monkeypatch it to something
    # low instead of sending 60+ real uploads to prove the 429 fires.
    UPLOAD_RATE_LIMIT: str = "60/hour"

    @model_validator(mode="after")
    def _one_tls_mode(self) -> "Settings":
        # aiosmtplib refuses both at once, but only when the first mail goes
        # out; a typo in the env would otherwise silence every email.
        if self.SMTP_SSL and self.SMTP_STARTTLS:
            raise ValueError("SMTP_SSL and SMTP_STARTTLS are exclusive: 465 uses SSL, 587 uses STARTTLS")
        return self

    # OAuth / SSO (C2) — all optional, empty = provider disabled
    # Google OAuth
    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: str = ""
    GOOGLE_REDIRECT_URI: str = "http://localhost:8000/api/v1/auth/oauth/google/callback"

    # Microsoft OAuth
    MICROSOFT_CLIENT_ID: str = ""
    MICROSOFT_CLIENT_SECRET: str = ""
    MICROSOFT_REDIRECT_URI: str = "http://localhost:8000/api/v1/auth/oauth/microsoft/callback"
    MICROSOFT_TENANT_ID: str = "common"

    # TGSSO (Telkom SSO — standard OIDC)
    TGSSO_CLIENT_ID: str = ""
    TGSSO_CLIENT_SECRET: str = ""
    TGSSO_AUTH_URL: str = ""
    TGSSO_TOKEN_URL: str = ""
    TGSSO_USERINFO_URL: str = ""
    TGSSO_REDIRECT_URI: str = "http://localhost:8000/api/v1/auth/oauth/tgsso/callback"

    # Frontend redirect URLs after OAuth
    OAUTH_SUCCESS_REDIRECT: str = "http://localhost:5173/oauth/callback"
    # Gets ?oauth_error=<code>; the login page shows the matching message.
    OAUTH_ERROR_REDIRECT: str = "http://localhost:5173/login"

    @property
    def cors_origins_list(self) -> list[str]:
        return [o.strip() for o in self.CORS_ORIGINS.split(",")]


settings = Settings()
