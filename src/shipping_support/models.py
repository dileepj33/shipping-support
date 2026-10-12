"""
Data submitted through the Shipping Support intake form.

Field names are kept close to a shipment record so they can be
mapped to FreightPop shipment records later.
"""

from dataclasses import dataclass


@dataclass
class ShippingRequest:
    shipment_id: str
    is_new_shipment: bool
    request_details: str

    ticket_type: str | None = None
    requested_date: str | None = None
    requested_time: str | None = None
    origin: str | None = None
    destination: str | None = None
    package_info: str | None = None
    file_links_notes: str | None = None

    # Slack requester
    requester_id: str | None = None
    requester_name: str | None = None

    # Unique per form submission; written into the ticket so it can be
    # found when Jira did not confirm the create
    request_id: str | None = None
