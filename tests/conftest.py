import os

import pytest
import requests


# Dummy settings so modules that read config can be imported in tests
# without a real .env (load_dotenv does not override these)
for name, value in {
    "SLACK_BOT_TOKEN": "xoxb-test",
    "SLACK_APP_TOKEN": "xapp-test",
    "JIRA_URL": "https://x.atlassian.net",
    "JIRA_EMAIL": "a@b.c",
    "JIRA_API_TOKEN": "t",
    "JIRA_PROJECT_KEY": "SSUP",
}.items():
    os.environ[name] = value


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Tests must never reach a real Jira; fail loudly if one tries."""

    def blocked(*args, **kwargs):
        raise RuntimeError("Real HTTP requests are blocked in tests")

    monkeypatch.setattr(requests.Session, "request", blocked)
