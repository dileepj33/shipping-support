"""
Shipment ID validation for the intake form.

Rules (from the intake design):
- Surrounding whitespace is trimmed, case is preserved.
- Spaces inside the ID or more than one ID are rejected so the
  requester can fix them in the form.
- Typing NEW (new shipment, no ID yet) gets a dummy Shipment ID.
"""

import re
import secrets
from datetime import datetime, timezone


PLACEHOLDER_PREFIX = "NEW"

# What the requester types when the shipment has no ID yet
NEW_SHIPMENT_KEYWORD = "NEW"

# Characters that usually mean someone pasted more than one ID
_SEPARATORS = re.compile(r"[,;/|\n]")
_ALLOWED = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

MAX_LENGTH = 64


class ShipmentIdError(ValueError):
    """Raised with a message that can be shown to the requester."""


# ---------------------------------------------------------
# Validate
# ---------------------------------------------------------

def validate_shipment_id(raw_value):
    """
    Return the cleaned Shipment ID, or a new placeholder ID when
    the requester typed NEW (shipment has no ID yet).

    Raises ShipmentIdError when the value needs fixing.
    """

    value = (raw_value or "").strip()

    if not value:
        raise ShipmentIdError(
            "Enter a Shipment ID, or type NEW if the "
            "shipment has no ID yet."
        )

    if is_new_shipment_keyword(value):
        return make_placeholder_id()

    if _SEPARATORS.search(value):
        raise ShipmentIdError(
            "Enter only one Shipment ID. "
            "Submit a separate request for each shipment."
        )

    if re.search(r"\s", value):
        raise ShipmentIdError(
            "Shipment ID cannot contain spaces. If this is more "
            "than one ID, submit a separate request for each."
        )

    if len(value) > MAX_LENGTH:
        raise ShipmentIdError(
            f"Shipment ID must be at most {MAX_LENGTH} characters."
        )

    if not _ALLOWED.match(value):
        raise ShipmentIdError(
            "Shipment ID can only contain letters, numbers, "
            "'-', '_' and '.'."
        )

    return value


# ---------------------------------------------------------
# Placeholder IDs for new shipments
# ---------------------------------------------------------

def make_placeholder_id(now=None):
    """
    Dummy Shipment ID for a shipment that does not exist yet,
    e.g. NEW-20260929-4F1A9C2B.
    """

    now = now or datetime.now(timezone.utc)
    # 8 hex characters: a clash between two new shipments on the
    # same day is practically impossible
    suffix = secrets.token_hex(4).upper()

    return f"{PLACEHOLDER_PREFIX}-{now:%Y%m%d}-{suffix}"


def is_new_shipment_keyword(raw_value):
    """
    True when the requester typed NEW. Use this to tell if the
    shipment is new, not the "NEW-" prefix: a real carrier ID can
    also start with "NEW-".
    """

    return (raw_value or "").strip().upper() == NEW_SHIPMENT_KEYWORD
