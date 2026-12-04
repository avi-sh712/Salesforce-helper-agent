"""
conftest.py — pytest configuration.

Adds the project root to sys.path so all modules are importable from tests/.
"""

import sys
from pathlib import Path

# Ensure the project root is on the path
sys.path.insert(0, str(Path(__file__).parent))

import os

import httpx
import pytest
import requests


@pytest.fixture(autouse=True)
def isolated_configuration(monkeypatch):
    """Tests cannot consume credits, use local .env, or change a live Salesforce org."""
    import salesforce_tools
    from config import Settings, get_settings

    for key in list(os.environ):
        if key.upper().startswith(
            ("SALESFORCE_", "OPENAI_", "MOCK_MODE", "MAX_TASK_", "INPUT_COST_", "OUTPUT_COST_")
        ):
            monkeypatch.delenv(key)
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    get_settings.cache_clear()
    salesforce_tools._real_adapter.cache_clear()
    monkeypatch.setattr(salesforce_tools, "_manual_adapter", None)

    def forbidden(*args, **kwargs):
        raise AssertionError("Network access forbidden in automated tests")

    monkeypatch.setattr(requests.Session, "request", forbidden)
    monkeypatch.setattr(httpx.Client, "send", forbidden)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    yield
    get_settings.cache_clear()
    salesforce_tools._real_adapter.cache_clear()
