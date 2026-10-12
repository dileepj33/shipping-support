from slack_bolt import App

from shipping_support import config
from shipping_support.config import SLACK_BOT_TOKEN
from shipping_support.slack.commands import open_shipping_support_modal
from shipping_support.slack.views import handle_shipping_support_submission


SHORTCUT_CALLBACK_ID = "shipping_support_intake"


# ---------------------------------------------------------
# Create Slack app and register handlers
# ---------------------------------------------------------

config.require(*config.SLACK_VARIABLES)

app = App(token=SLACK_BOT_TOKEN)

app.command("/shipping-support")(open_shipping_support_modal)
app.shortcut(SHORTCUT_CALLBACK_ID)(open_shipping_support_modal)
app.view("shipping_support_modal")(handle_shipping_support_submission)
