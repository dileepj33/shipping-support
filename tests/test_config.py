import os
import subprocess
import sys


def _run(code, **env_overrides):
    """Run code in a fresh interpreter with these settings."""

    env = {**os.environ, **env_overrides}
    return subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True,
    )


def test_jira_check_works_without_slack_tokens():
    # Empty values are not overridden by .env, so Slack is "not set"
    result = _run(
        "from shipping_support.jira.client import JiraClient\n"
        "JiraClient.from_config()\n"
        "print('ok')",
        SLACK_BOT_TOKEN="", SLACK_APP_TOKEN="",
    )

    assert result.returncode == 0, result.stderr
    assert "ok" in result.stdout


def test_missing_jira_settings_are_reported():
    result = _run(
        "from shipping_support.jira.client import JiraClient\n"
        "JiraClient.from_config()",
        JIRA_API_TOKEN="",
    )

    assert result.returncode != 0
    assert "Missing environment variables: JIRA_API_TOKEN" in result.stderr


def test_fixed_settings_ignore_environment():
    # These live in config.py now; .env or the environment cannot change them
    result = _run(
        "from shipping_support import config\n"
        "print(config.EPIC_ROUTING, config.SINGLE_INSTANCE_PORT, "
        "config.JIRA_ISSUE_TYPE, config.FOLLOWUP_STATE_FILE)",
        EPIC_ROUTING="jira", SINGLE_INSTANCE_PORT="1234",
        JIRA_ISSUE_TYPE="Bug", FOLLOWUP_STATE_FILE="elsewhere.json",
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["app", "29517", "Task", "state/followups.json"]
