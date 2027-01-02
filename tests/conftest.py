import pytest


@pytest.fixture(autouse=True)
def default_config(monkeypatch):
    """Keep a developer's own settings out of the tests."""
    monkeypatch.delenv("AGENT_LAB_CONFIG", raising=False)
