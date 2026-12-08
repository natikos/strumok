"""Secrets in Settings must not leak into logs/reprs.

`AuthSettings.secret_key` and `BrevoSettings.api_key` are `pydantic.SecretStr`
(#61) specifically so an accidental `print(settings)`, log line, or traceback
never exposes the JWT signing key or the Brevo API key. SecretStr's masking
behavior is pydantic's guarantee, not ours to re-test — what we assert here is
that these two fields are actually typed as SecretStr.
"""

import pytest
from app.core.config import AuthSettings, BrevoSettings, Settings
from pydantic import SecretStr, ValidationError


def test_auth_secret_key_is_a_secret_str() -> None:
    assert AuthSettings.model_fields["secret_key"].annotation is SecretStr


def test_brevo_api_key_is_a_secret_str() -> None:
    assert BrevoSettings.model_fields["api_key"].annotation is SecretStr


def test_missing_environment_fails_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deploy that forgets to set ENVIRONMENT must not silently run as development (#139)."""
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # pyright: ignore[reportCallIssue]


def test_invalid_environment_fails_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "staging")
    with pytest.raises(ValidationError):
        Settings()  # pyright: ignore[reportCallIssue]


def test_empty_allowed_login_emails_allows_everyone() -> None:
    """The gate is opt-in: unset, every environment behaves as before (#397)."""
    settings = Settings()  # pyright: ignore[reportCallIssue]
    assert settings.is_login_allowed("anyone@example.com")


def test_allowed_login_emails_gate_is_case_insensitive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ALLOWED_LOGIN_EMAILS", "Admin@Example.com, resident@example.com")
    settings = Settings()  # pyright: ignore[reportCallIssue]
    assert settings.is_login_allowed("admin@example.com")
    assert settings.is_login_allowed("RESIDENT@example.com")
    assert not settings.is_login_allowed("stranger@example.com")
