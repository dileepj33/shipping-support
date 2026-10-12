"""
Layout of the Shipping Support modal opened by /shipping-support.
"""

SHIPPING_SUPPORT_MODAL = {
    "type": "modal",
    "callback_id": "shipping_support_modal",

    "title": {
        "type": "plain_text",
        "text": "Create Shipping Support",
    },

    "submit": {
        "type": "plain_text",
        "text": "Submit",
    },

    "close": {
        "type": "plain_text",
        "text": "Cancel",
    },

    "blocks": [

        # -------------------------------------------------
        # Ticket Type
        # -------------------------------------------------

        {
            "type": "input",
            "block_id": "ticket_type_block",

            "label": {
                "type": "plain_text",
                "text": "Ticket Type",
            },

            "element": {
                "type": "static_select",
                "action_id": "ticket_type",

                "placeholder": {
                    "type": "plain_text",
                    "text": "Select ticket type",
                },

                "options": [
                    {
                        "text": {
                            "type": "plain_text",
                            "text": "Pickup Issue",
                        },
                        "value": "pickup_issue",
                    },
                    {
                        "text": {
                            "type": "plain_text",
                            "text": "Delivery Issue",
                        },
                        "value": "delivery_issue",
                    },
                    {
                        "text": {
                            "type": "plain_text",
                            "text": "Shipment Delay",
                        },
                        "value": "shipment_delay",
                    },
                    {
                        "text": {
                            "type": "plain_text",
                            "text": "Documentation Issue",
                        },
                        "value": "documentation_issue",
                    },
                    {
                        "text": {
                            "type": "plain_text",
                            "text": "Other",
                        },
                        "value": "other",
                    },
                ],
            },
        },

        # -------------------------------------------------
        # Shipment ID
        # -------------------------------------------------

        {
            "type": "input",
            "block_id": "shipment_id_block",

            "label": {
                "type": "plain_text",
                "text": "Shipment ID",
            },

            "hint": {
                "type": "plain_text",
                "text": "One ID only, no spaces. Example: FX123456789. "
                        "New shipment with no ID yet? Type NEW",
            },

            "element": {
                "type": "plain_text_input",
                "action_id": "shipment_id",

                "placeholder": {
                    "type": "plain_text",
                    "text": "Enter the shipment or tracking ID",
                },
            },
        },

        # -------------------------------------------------
        # Request Details
        # -------------------------------------------------

        {
            "type": "input",
            "block_id": "request_details_block",

            "label": {
                "type": "plain_text",
                "text": "Request Details",
            },

            "element": {
                "type": "plain_text_input",
                "action_id": "request_details",

                "multiline": True,

                "placeholder": {
                    "type": "plain_text",
                    "text": "Describe the shipping issue or request",
                },
            },
        },

        # -------------------------------------------------
        # Requested Date
        # -------------------------------------------------

        {
            "type": "input",
            "block_id": "requested_date_block",

            "label": {
                "type": "plain_text",
                "text": "Requested Pickup / Delivery Date",
            },

            "optional": True,

            "element": {
                "type": "datepicker",
                "action_id": "requested_date",

                "placeholder": {
                    "type": "plain_text",
                    "text": "Select a date",
                },
            },
        },

        # -------------------------------------------------
        # Requested Time
        # -------------------------------------------------

        {
            "type": "input",
            "block_id": "requested_time_block",

            "label": {
                "type": "plain_text",
                "text": "Requested Pickup / Delivery Time",
            },

            "optional": True,

            "element": {
                "type": "timepicker",
                "action_id": "requested_time",

                "placeholder": {
                    "type": "plain_text",
                    "text": "Select a time",
                },
            },
        },

        # -------------------------------------------------
        # Origin
        # -------------------------------------------------

        {
            "type": "input",
            "block_id": "origin_block",

            "label": {
                "type": "plain_text",
                "text": "Origin",
            },

            "optional": True,

            "element": {
                "type": "plain_text_input",
                "action_id": "origin",
                "max_length": 100,

                "placeholder": {
                    "type": "plain_text",
                    "text": "Enter pickup location",
                },
            },
        },

        # -------------------------------------------------
        # Destination
        # -------------------------------------------------

        {
            "type": "input",
            "block_id": "destination_block",

            "label": {
                "type": "plain_text",
                "text": "Destination",
            },

            "optional": True,

            "element": {
                "type": "plain_text_input",
                "action_id": "destination",
                "max_length": 100,

                "placeholder": {
                    "type": "plain_text",
                    "text": "Enter delivery location",
                },
            },
        },

        # -------------------------------------------------
        # Package / Freight Info
        # -------------------------------------------------

        {
            "type": "input",
            "block_id": "package_info_block",

            "label": {
                "type": "plain_text",
                "text": "Package / Freight Info",
            },

            "optional": True,

            "element": {
                "type": "plain_text_input",
                "action_id": "package_info",

                "multiline": True,

                "placeholder": {
                    "type": "plain_text",
                    "text": "Package count, weight, dimensions, etc.",
                },
            },
        },

        # -------------------------------------------------
        # File Links / Notes
        # -------------------------------------------------

        {
            "type": "input",
            "block_id": "file_links_notes_block",

            "label": {
                "type": "plain_text",
                "text": "File Links / Notes",
            },

            "optional": True,

            "element": {
                "type": "plain_text_input",
                "action_id": "file_links_notes",

                "multiline": True,

                "placeholder": {
                    "type": "plain_text",
                    "text": "Add file links or additional notes",
                },
            },
        },
    ],
}


def message_modal(text):
    """
    Simple modal with one message and a Close button. Used to show
    progress and the result after the form is submitted.
    """

    return {
        "type": "modal",
        "title": {
            "type": "plain_text",
            "text": "Shipping Support",
        },
        "close": {
            "type": "plain_text",
            "text": "Close",
        },
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": text,
                },
            },
        ],
    }
