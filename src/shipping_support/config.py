import os

from dotenv import load_dotenv


# ---------------------------------------------------------
# Load environment variables (secrets and per-site values)
# ---------------------------------------------------------

load_dotenv()

SLACK_BOT_TOKEN = os.getenv("SLACK_BOT_TOKEN")
SLACK_APP_TOKEN = os.getenv("SLACK_APP_TOKEN")

JIRA_URL = os.getenv("JIRA_URL")
JIRA_EMAIL = os.getenv("JIRA_EMAIL")
JIRA_API_TOKEN = os.getenv("JIRA_API_TOKEN")
JIRA_PROJECT_KEY = os.getenv("JIRA_PROJECT_KEY")


# ---------------------------------------------------------
# Fixed settings (change them here, not in .env)
# ---------------------------------------------------------

JIRA_ISSUE_TYPE = "Task"

# Custom field that stores the Shipment ID, e.g. "customfield_10050".
# None: Epics are matched by their shipment label and summary instead.
JIRA_SHIPMENT_ID_FIELD = None

JIRA_INTAKE_LABEL = "slack-intake"
JIRA_MANUAL_REVIEW_LABEL = "manual-review"

# "app":  this app puts the ticket under its Epic
# "jira": leave it to the Jira Automation rule (docs/jira-automation.md)
EPIC_ROUTING = "app"

# Local port held while the app runs, so a second copy on the same
# machine refuses to start. Change it if another program uses it.
# Below 32768 so it is outside the ports Linux (32768-60999) and
# Windows (49152-65535) hand out to outgoing connections by default.
SINGLE_INSTANCE_PORT = 29517

# JSON file for follow-up work that must survive a restart (unconfirmed
# tickets, pending Epics). Relative to the working directory.
FOLLOWUP_STATE_FILE = "state/followups.json"


# ---------------------------------------------------------
# Check settings
# ---------------------------------------------------------

SLACK_VARIABLES = ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN")
JIRA_VARIABLES = ("JIRA_URL", "JIRA_EMAIL", "JIRA_API_TOKEN", "JIRA_PROJECT_KEY")


def require(*names):
    """
    Fail if any of these environment variables is empty. Called where
    they are used, so a Jira-only check does not need Slack tokens.
    """

    missing = [name for name in names if not os.getenv(name)]
    if missing:
        raise ValueError(
            f"Missing environment variables: {', '.join(missing)}"
        )


if EPIC_ROUTING not in ("app", "jira"):
    raise ValueError("EPIC_ROUTING in config.py must be 'app' or 'jira'")

if EPIC_ROUTING == "jira" and not JIRA_SHIPMENT_ID_FIELD:
    # The Jira Automation rule finds Epics through that field
    raise ValueError(
        "EPIC_ROUTING = 'jira' needs JIRA_SHIPMENT_ID_FIELD in config.py "
        "(see docs/jira-automation.md)"
    )
