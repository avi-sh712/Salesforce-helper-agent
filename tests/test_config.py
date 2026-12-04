"""
tests/test_config.py — Tests for config.py.

No real credentials, Salesforce access, or OpenAI access required.
"""

import pytest

from config import Settings, get_settings


class TestSettings:
    def test_defaults_are_safe(self):
        """Settings must load successfully with no credentials set."""
        s = Settings()
        assert s.salesforce_username == ""
        assert s.openai_api_key == ""
        assert s.mock_mode is False

    def test_has_salesforce_credentials_false_by_default(self):
        s = Settings()
        assert s.has_salesforce_credentials() is False

    def test_has_salesforce_credentials_true_when_all_set(self):
        s = Settings(
            salesforce_username="u",
            salesforce_password="p",
            salesforce_security_token="t",
        )
        assert s.has_salesforce_credentials() is True

    def test_has_openai_credentials_false_by_default(self):
        s = Settings()
        assert s.has_openai_credentials() is False

    def test_has_openai_credentials_true_when_set(self):
        s = Settings(openai_api_key="sk-test")
        assert s.has_openai_credentials() is True

    def test_require_salesforce_raises_without_credentials(self):
        s = Settings()
        with pytest.raises(EnvironmentError):
            s.require_salesforce()

    def test_require_openai_raises_without_key(self):
        s = Settings()
        with pytest.raises(EnvironmentError):
            s.require_openai()

    def test_max_agent_steps_validation(self):
        with pytest.raises(Exception):
            Settings(max_agent_steps=0)

    def test_max_task_cost_usd_validation(self):
        with pytest.raises(Exception):
            Settings(max_task_cost_usd=0.0)

    def test_salesforce_domain_default(self):
        s = Settings()
        assert s.salesforce_domain == "login"

    def test_headless_default_is_false(self):
        s = Settings()
        assert s.headless is False


class TestGetSettings:
    def test_get_settings_returns_settings_instance(self):
        s = get_settings()
        assert isinstance(s, Settings)

    def test_get_settings_is_cached(self):
        s1 = get_settings()
        s2 = get_settings()
        assert s1 is s2
