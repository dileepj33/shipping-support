import sys

from slack_bolt.adapter.socket_mode import SocketModeHandler

from shipping_support.config import SINGLE_INSTANCE_PORT, SLACK_APP_TOKEN
from shipping_support.followups import FollowUpFileError
from shipping_support.single_instance import acquire_lock
from shipping_support.slack.app import app
from shipping_support.slack.views import start_followups


# ---------------------------------------------------------
# Start Slack app
# ---------------------------------------------------------

def main():
    # Held until the process exits
    lock = acquire_lock(SINGLE_INSTANCE_PORT)
    if lock is None:
        sys.exit(
            "Shipping Support is already running on this machine "
            f"(port {SINGLE_INSTANCE_PORT} is in use). Stop the other "
            "copy first, or change SINGLE_INSTANCE_PORT in config.py "
            "if another program uses this port."
        )

    print("Starting Shipping Support Slack app...")
    print()

    # Only after the lock, so two copies never share the follow-up file
    try:
        start_followups(app.client)
    except FollowUpFileError as error:
        sys.exit(f"Not starting: {error}")

    # Bolt prints "Bolt app is running!" itself once connected
    SocketModeHandler(
        app,
        SLACK_APP_TOKEN
    ).start()


if __name__ == "__main__":
    main()
