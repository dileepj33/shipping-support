from shipping_support.slack.modals import SHIPPING_SUPPORT_MODAL


# ---------------------------------------------------------
# Slash Command / Shortcut
# ---------------------------------------------------------

def open_shipping_support_modal(ack, body, client):
    """
    Opens the Shipping Support modal from /shipping-support
    or from the "Shipping support request" shortcut (which can
    be pinned in #shipping-support).
    """

    # Tell Slack we received the command
    ack()

    # Open modal
    client.views_open(
        trigger_id=body["trigger_id"],
        view=SHIPPING_SUPPORT_MODAL,
    )
