"""
config.py — Application configuration loaded from environment variables.

Credentials are optional at import time; validation happens at the point of use
so the mock / Gradio UI can start without any credentials being set.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

import requests
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All application settings with sensible defaults for development."""

    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().with_name(".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── Salesforce ────────────────────────────────────────────────────────────
    salesforce_username: str = ""
    salesforce_password: str = Field(default="", repr=False)
    salesforce_security_token: str = Field(default="", repr=False)
    salesforce_domain: str = "login"

    # ── OpenAI ────────────────────────────────────────────────────────────────
    openai_api_key: str = Field(default="", repr=False)
    openai_model: str = ""
    openai_timeout_seconds: float = 90
    max_completion_tokens: int = Field(default=8000, ge=256, le=16384)
    max_planner_context_chars: int = Field(default=300000, ge=10000, le=2000000)
    max_instruction_chars: int = Field(default=64000, ge=8000, le=300000)
    input_cost_per_million: float = 0
    output_cost_per_million: float = 0

    # ── Browser ───────────────────────────────────────────────────────────────
    headless: bool = False

    # ── Agent limits ──────────────────────────────────────────────────────────
    max_agent_steps: int = 40
    max_task_cost_usd: float = 2.00

    # ── Internal ──────────────────────────────────────────────────────────────
    mock_mode: bool = False  # Demo mode must be explicitly selected.
    salesforce_session_id: str = Field(default="", repr=False)
    salesforce_instance_url: str = ""
    salesforce_api_version: str = "59.0"
    api_timeout_seconds: float = 30
    verification_attempts: int = 3

    @field_validator("api_timeout_seconds", "openai_timeout_seconds")
    @classmethod
    def _timeout(cls, value: float) -> float:
        if not 1 <= value <= 120:
            raise ValueError("Timeout must be between 1 and 120 seconds")
        return value

    @field_validator("verification_attempts")
    @classmethod
    def _attempts(cls, value: int) -> int:
        if not 1 <= value <= 5:
            raise ValueError("verification_attempts must be between 1 and 5")
        return value

    @field_validator("input_cost_per_million", "output_cost_per_million")
    @classmethod
    def _rate(cls, value: float) -> float:
        if value < 0:
            raise ValueError("Token prices cannot be negative")
        return value

    @field_validator("salesforce_domain")
    @classmethod
    def _domain(cls, value: str) -> str:
        if value not in ("login", "test"):
            raise ValueError("SALESFORCE_DOMAIN must be login or test")
        return value

    @field_validator("max_agent_steps")
    @classmethod
    def _positive_steps(cls, v: int) -> int:
        if v < 1:
            raise ValueError("max_agent_steps must be >= 1")
        return v

    @field_validator("max_task_cost_usd")
    @classmethod
    def _positive_cost(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("max_task_cost_usd must be positive")
        return v

    # ── Helpers ───────────────────────────────────────────────────────────────

    def has_salesforce_credentials(self) -> bool:
        """Return True only when all three Salesforce credentials are present."""
        return bool(
            (self.salesforce_session_id and self.salesforce_instance_url)
            or (
                self.salesforce_username
                and self.salesforce_password
                and self.salesforce_security_token
            )
        )

    def has_openai_credentials(self) -> bool:
        """Return True when an OpenAI API key is present."""
        return bool(self.openai_api_key)

    def require_salesforce(self) -> None:
        """Raise if Salesforce credentials are missing (call before API use)."""
        if not self.has_salesforce_credentials():
            raise OSError(
                "Salesforce credentials are not configured. "
                "Set SALESFORCE_USERNAME, SALESFORCE_PASSWORD, and "
                "SALESFORCE_SECURITY_TOKEN in your .env file."
            )

    def require_openai(self) -> None:
        """Raise if the OpenAI API key is missing (call before LLM use)."""
        if not self.has_openai_credentials():
            raise OSError(
                "OPENAI_API_KEY is not configured. Set it in your .env file to enable LLM planning."
            )
        if not self.openai_model.strip():
            raise OSError("Set OPENAI_MODEL to your chosen structured-output model.")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the singleton Settings instance (cached after first call)."""
    return Settings()


# All HTTP requests, including Salesforce authentication, have finite timeouts.


class TimeoutSession(requests.Session):
    def __init__(self, timeout=30):
        super().__init__()
        self.timeout = timeout

    def request(self, method, url, **kwargs):
        kwargs.setdefault("timeout", self.timeout)
        return super().request(method, url, **kwargs)


def validate_instance_url(url):
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or parsed.port
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
        or not host.endswith((".salesforce.com", ".force.com", ".salesforce.mil"))
    ):
        raise ValueError(
            "Instance URL must be an HTTPS Salesforce host without a path or credentials"
        )
    return url.rstrip("/")


def safe_error(error):
    """Never expose credentials, authentication headers, cookies or session IDs in UI errors."""
    text = str(error)
    settings = get_settings()
    for secret in (
        settings.salesforce_password,
        settings.salesforce_security_token,
        settings.salesforce_session_id,
        settings.openai_api_key,
    ):
        if secret:
            text = text.replace(secret, "[REDACTED]")
    text = re.sub(r"00D[A-Za-z0-9]{12,15}![A-Za-z0-9._!-]+", "[REDACTED]", text)
    text = re.sub(r"(?i)(bearer\s+|sid=|sessionId[=:]\s*)[^\s<>'\"]+", r"\1[REDACTED]", text)
    return text[:1200]
