import dataclasses
import secrets
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

from shipping_support import config
from shipping_support.followups import ACTIVE, UNRESOLVED, FollowUpStore
from shipping_support.jira.client import (
    JiraClient,
    JiraOutcomeUnknownError,
    JiraUnavailableError,
)
from shipping_support.jira.epic_routing import (
    CREATED_EPIC,
    LINKED_EXISTING,
    RecentEpics,
    ReviewLabelError,
    confirm_pending_epic,
    route_to_epic,
)
from shipping_support.models import ShippingRequest
from shipping_support.polling import poll
from shipping_support.slack.modals import message_modal
from shipping_support.shipment_id import (
    ShipmentIdError,
    is_new_shipment_keyword,
    validate_shipment_id,
)


jira = JiraClient.from_config()

# Shared across submissions so parallel requests for the same
# new shipment do not each create an Epic. Replaced by
# start_followups() with one that is saved to the follow-up file.
recent_epics = RecentEpics()

# Follow-up file (FollowUpStore), set by start_followups() when the
# app starts. None means follow-ups are kept in memory only.
followups = None

# Jira work runs here, not on Bolt's listener threads, so a slow
# Jira never stops new Slack commands from being answered in time.
# Sized for slow Jira: one submission can wait on Jira for about
# 90 seconds (timeouts plus checks), and the threads are mostly idle.
jira_work = ThreadPoolExecutor(max_workers=16, thread_name_prefix="jira")

# Slack may apply the "Creating..." popup (sent with ack) after a
# very fast result update; wait this long after ack before updating
# so the result is never overwritten by the progress message
MIN_PROGRESS_SECONDS = 1.0

# When Jira did not confirm the ticket: look for it this long while
# the requester waits, then keep looking in the background
TICKET_CHECK_SECONDS = 30
TICKET_CHECK_INTERVAL = 5
TICKET_RECHECK_SECONDS = 600
TICKET_RECHECK_INTERVAL = 30

# A ticket check resumed after a restart gets at least this long,
# even if its deadline passed while the app was down
RESUME_GRACE_SECONDS = 300

_sleep = time.sleep
_clock = time.time


def _safely(func, *args):
    # Errors in the worker pool would otherwise be lost silently
    try:
        func(*args)
    except Exception:
        traceback.print_exc()


def _run_in_background(func, *args):
    threading.Thread(
        target=_safely, args=(func, *args), daemon=True
    ).start()


# ---------------------------------------------------------
# Read modal values
# ---------------------------------------------------------

def _value(values, action_id, key="value"):
    # Every input block in modals.py is named "<field>_block"
    return values[f"{action_id}_block"][action_id].get(key)


def read_shipping_request(body):
    """
    Build a ShippingRequest from the submitted modal.
    Raises ShipmentIdError if the Shipment ID needs fixing.
    """

    values = body["view"]["state"]["values"]

    selected_type = _value(values, "ticket_type", "selected_option")
    raw_shipment_id = _value(values, "shipment_id")
    shipment_id = validate_shipment_id(raw_shipment_id)

    user = body["user"]

    return ShippingRequest(
        shipment_id=shipment_id,
        is_new_shipment=is_new_shipment_keyword(raw_shipment_id),
        request_details=_value(values, "request_details"),
        ticket_type=selected_type["text"]["text"] if selected_type else None,
        requested_date=_value(values, "requested_date", "selected_date"),
        requested_time=_value(values, "requested_time", "selected_time"),
        origin=_value(values, "origin"),
        destination=_value(values, "destination"),
        package_info=_value(values, "package_info"),
        file_links_notes=_value(values, "file_links_notes"),
        requester_id=user["id"],
        requester_name=user.get("name") or user.get("username"),
        request_id=secrets.token_hex(6),
    )


# ---------------------------------------------------------
# Slack Modal Submit
# ---------------------------------------------------------

def handle_shipping_support_submission(ack, body, client):
    """
    Handles the Submit button from the modal.
    """

    # ---------------------------------------------
    # Validate before closing the modal, so the
    # requester can fix the Shipment ID in place
    # ---------------------------------------------

    try:
        shipping_request = read_shipping_request(body)
    except ShipmentIdError as error:
        ack(
            response_action="errors",
            errors={"shipment_id_block": str(error)},
        )
        return

    # Swap the form for a progress message; it is updated
    # with the result once the ticket exists
    ack(
        response_action="update",
        view=message_modal(
            ":hourglass_flowing_sand: Creating your shipping support ticket..."
        ),
    )

    reply = _Reply(client, body["user"]["id"], body["view"]["id"])
    jira_work.submit(_safely, process_submission, shipping_request, reply)


def process_submission(shipping_request, reply):
    """
    Create the ticket, tell the requester, then put it under its Epic.

    A ticket check is saved before the create is sent, so a restart
    at any point resumes it instead of losing a ticket Jira may have
    created. It is removed once the ticket is confirmed and routed,
    or confirmed as not created.
    """

    deadline = _clock() + TICKET_CHECK_SECONDS + TICKET_RECHECK_SECONDS
    _save_ticket_check(shipping_request, deadline, notified=False)

    try:
        issue_key = _create_ticket(shipping_request)

    except Exception as error:
        print()
        print("=" * 60)
        print("ERROR CREATING SHIPPING SUPPORT TICKET")
        print(error)
        print("=" * 60)
        print()

        outcome_unknown = isinstance(error, JiraOutcomeUnknownError)
        if outcome_unknown:
            # Keep checking; the requester has now been told
            _save_ticket_check(shipping_request, deadline, notified=True)
        else:
            # Definitely not created
            _remove_ticket_check(shipping_request)

        failure = _failure_text(error, shipping_request)
        reply.popup(f":x: {failure}")
        reply.dm(failure)

        if outcome_unknown:
            _run_in_background(
                _recheck_ticket, shipping_request, reply, deadline, True
            )
        return

    print(
        f"Created {issue_key} for Shipment ID "
        f"{shipping_request.shipment_id}"
    )

    # Saved before telling the requester, so a restart from here on
    # only finishes the Epic step (no search, no second "created" DM)
    _save_ticket_check(
        shipping_request, deadline, notified=True, issue_key=issue_key
    )

    # Ticket creation is confirmed: say so before Epic routing
    created = _created_text(issue_key, shipping_request)
    reply.popup(
        f"{created}\n\n:hourglass_flowing_sand: "
        "Adding it to the shipment's Epic..."
    )
    reply.dm(_confirmation_text(issue_key, shipping_request))

    epic_status = _route_ticket(issue_key, shipping_request)
    reply.popup(f"{created}\n\n{epic_status}")

    _remove_ticket_check(shipping_request)


# ---------------------------------------------------------
# Jira steps
# ---------------------------------------------------------

def _create_ticket(shipping_request):
    """
    Create the support ticket. When Jira does not confirm the create,
    look for it briefly before giving up, so a ticket that was created
    is not reported as failed.
    """

    try:
        return jira.create_support_ticket(shipping_request)
    except JiraOutcomeUnknownError:
        issue_key = _wait_for_ticket(
            shipping_request, TICKET_CHECK_SECONDS, TICKET_CHECK_INTERVAL
        )
        if issue_key:
            return issue_key
        raise


def _recheck_ticket(shipping_request, reply, deadline, notified):
    """
    Background follow-up after an unconfirmed create (or a restart
    during one): look for the ticket by Request ID until `deadline`.

    - found: tell the requester, put it under its Epic
    - not found, and Jira searches worked: it was not created
    - Jira could not be searched: keep the check as unresolved and
      ask the requester to check before submitting again

    The saved check is only removed once one of these is done.
    """

    request_id = shipping_request.request_id
    issue_key = None
    lookup_worked = False

    while _clock() < deadline:
        _sleep(TICKET_RECHECK_INTERVAL)

        try:
            issue_key = jira.find_ticket(request_id)
        except Exception as error:
            lookup_worked = False
            print(f"  Ticket lookup for request {request_id} failed, retrying: {error}")
            continue

        lookup_worked = True
        if issue_key:
            break

    shipment_id = shipping_request.shipment_id

    if issue_key:
        print(f"Found {issue_key} for request {request_id}")
        reply.dm(
            "Update: Jira did create your ticket after all.\n"
            + _confirmation_text(issue_key, shipping_request)
        )
        print(f"  {_route_ticket(issue_key, shipping_request)}")
        _remove_ticket_check(shipping_request)
        return

    if lookup_worked:
        print(
            f"No ticket found for request {request_id} "
            f"(Shipment ID {shipment_id}); it was not created"
        )
        if not notified:
            reply.dm(
                "Your shipping support request for Shipment ID "
                f"`{shipment_id}` was not submitted (the app restarted "
                "while sending it). Please submit it again."
            )
        _remove_ticket_check(shipping_request)
        return

    # Jira could not be searched until the end: do not guess
    reply.dm(
        "I still can't reach Jira to confirm whether your shipping "
        f"support ticket for Shipment ID `{shipment_id}` was created "
        f"(Request ID `{request_id}`). Please check with "
        "#shipping-support before submitting again."
    )
    _save_ticket_check(
        shipping_request, deadline, notified=True, status=UNRESOLVED
    )
    _log_unresolved_ticket_check(request_id, shipment_id, "Jira could not be searched")


def _wait_for_ticket(shipping_request, seconds, interval):
    request_id = shipping_request.request_id
    return poll(
        lambda: jira.find_ticket(request_id),
        seconds // interval,
        interval,
        _sleep,
        f"Ticket lookup for request {request_id}",
    )


def _route_ticket(issue_key, shipping_request):
    """
    Put the ticket under its Shipment Epic (EPIC_ROUTING=app).
    Returns a line for the requester about the Epic.
    """

    if shipping_request.is_new_shipment:
        # A placeholder ID matches no Epic; people link the ticket
        # once the real Shipment ID is known
        print(f"  {issue_key} is a new shipment: flagged for review")
        _flag_for_review(issue_key)
        return (
            ":warning: Not added to an Epic: this is a new shipment with "
            "a placeholder ID. The team will link it once the real "
            "Shipment ID is added."
        )

    if config.EPIC_ROUTING != "app":
        return ":information_source: Jira will add it to the shipment's Epic."

    try:
        routing = route_to_epic(
            jira,
            issue_key,
            shipping_request.shipment_id,
            config.JIRA_MANUAL_REVIEW_LABEL,
            origin=shipping_request.origin,
            destination=shipping_request.destination,
            recent=recent_epics,
        )
        print(f"  Epic routing: {routing}")
    except ReviewLabelError as label_error:
        # Flagging itself failed; trying the same label again won't help
        print(f"  Epic routing failed for {issue_key}: {label_error}")
        return (
            ":warning: Not added to an Epic, and it could not be flagged "
            "for review. Please mention it in #shipping-support."
        )
    except Exception as routing_error:
        # The ticket exists; flag it so the Epic is fixed in Jira
        print(f"  Epic routing failed for {issue_key}: {routing_error}")
        _flag_for_review(issue_key)
        return (
            ":warning: Not added to an Epic: something went wrong. "
            "It is flagged for the team to review."
        )

    if routing.epic_pending:
        _start_pending_epic_check(shipping_request.shipment_id)

    if routing.outcome in (LINKED_EXISTING, CREATED_EPIC):
        link = f"<{jira.browse_url(routing.epic_key)}|{routing.epic_key}>"
        return f":link: Added to the shipment's Epic {link}."

    if routing.candidate_keys:
        return (
            ":warning: Not added to an Epic: several Epics match this "
            "Shipment ID. It is flagged for the team to review."
        )

    return (
        ":warning: Not added to an Epic yet: Jira has not confirmed the "
        "shipment's Epic. It is flagged for review and will be added "
        "automatically once Jira confirms it."
    )


def _flag_for_review(issue_key):
    try:
        jira.add_label(issue_key, config.JIRA_MANUAL_REVIEW_LABEL)
    except Exception as jira_error:
        print(f"  Could not add review label to {issue_key}: {jira_error}")


# ---------------------------------------------------------
# Follow-ups that survive a restart
# ---------------------------------------------------------

def start_followups(client, path=None):
    """
    Open the follow-up file and resume unfinished work. Called once
    when the app starts (main.py), with the Slack client for DMs.
    """

    global followups, recent_epics

    # Raises FollowUpFileError (app must not start) if the file cannot
    # be used safely: unreadable and not movable, or not writable
    store = FollowUpStore(path or config.FOLLOWUP_STATE_FILE)
    store.check_writable()

    followups = store
    recent_epics = RecentEpics(store=followups)

    resumed_tickets = sum(
        _resume_ticket_check(client, request_id, entry)
        for request_id, entry in followups.ticket_checks().items()
    )

    pending = recent_epics.unfinished_shipments()
    for shipment_id in pending:
        _start_pending_epic_check(shipment_id)

    print(
        f"Follow-ups: {followups.path} "
        f"(resumed {resumed_tickets} ticket checks, {len(pending)} pending Epics)"
    )


def _resume_ticket_check(client, request_id, entry):
    """Restart one saved ticket check. Returns True if it was resumed."""

    if not isinstance(entry, dict) or entry.get("status") == UNRESOLVED:
        request = entry.get("request") if isinstance(entry, dict) else None
        shipment_id = request.get("shipment_id") if isinstance(request, dict) else "?"
        _log_unresolved_ticket_check(request_id, shipment_id, "not resumed")
        return False

    try:
        shipping_request = ShippingRequest(**entry["request"])
        deadline = max(entry["deadline"], _clock() + RESUME_GRACE_SECONDS)
        notified = entry.get("notified", False)
        issue_key = entry.get("issue_key")
    except (KeyError, TypeError) as error:
        # Kept in the file for people to check
        print(f"Cannot resume ticket check {request_id} ({error}); left in {followups.path}")
        return False

    if issue_key:
        # Already created and confirmed to the requester; only the
        # Epic step may be unfinished
        _run_in_background(_finish_routing, issue_key, shipping_request)
    else:
        reply = _Reply(client, shipping_request.requester_id, view_id=None)
        _run_in_background(
            _recheck_ticket, shipping_request, reply, deadline, notified
        )
    return True


def _start_pending_epic_check(shipment_id):
    _run_in_background(
        confirm_pending_epic,
        jira,
        shipment_id,
        config.JIRA_MANUAL_REVIEW_LABEL,
        recent_epics,
    )


def _log_unresolved_ticket_check(request_id, shipment_id, reason):
    where = f", then remove it from {followups.path}" if followups is not None else ""
    print(
        f"UNRESOLVED TICKET CHECK for request {request_id} "
        f"(Shipment ID {shipment_id}): {reason}. "
        f"Check Jira for this Request ID{where}."
    )


def _save_ticket_check(
    shipping_request, deadline, notified, status=ACTIVE, issue_key=None
):
    if followups is None:
        return
    entry = {
        "request": dataclasses.asdict(shipping_request),
        "deadline": deadline,
        "notified": notified,
        "status": status,
    }
    if issue_key:
        # Created and confirmed: after a restart, only routing remains
        entry["issue_key"] = issue_key
    followups.put_ticket_check(shipping_request.request_id, entry)


def _finish_routing(issue_key, shipping_request):
    """Resume a confirmed ticket whose Epic step may be unfinished."""

    print(f"Resuming Epic routing for {issue_key}")
    print(f"  {_route_ticket(issue_key, shipping_request)}")
    _remove_ticket_check(shipping_request)


def _remove_ticket_check(shipping_request):
    if followups is not None:
        followups.remove_ticket_check(shipping_request.request_id)


# ---------------------------------------------------------
# Messages
# ---------------------------------------------------------

def _failure_text(error, shipping_request):
    shipment_id = shipping_request.shipment_id

    if isinstance(error, JiraUnavailableError):
        # Nothing was sent to Jira, so trying again later is safe
        return (
            "Jira is not responding right now, so the shipping support "
            f"ticket for Shipment ID `{shipment_id}` was not created. "
            "Please try again in a few minutes or post in "
            "#shipping-support."
        )

    if isinstance(error, JiraOutcomeUnknownError):
        # Resubmitting now could file the same request twice
        minutes = TICKET_RECHECK_SECONDS // 60
        return (
            "Jira did not confirm the shipping support ticket for "
            f"Shipment ID `{shipment_id}`, so it may or may not have "
            f"been created. I'll keep checking for {minutes} minutes "
            "and message you the link if it shows up. If you don't "
            "hear from me by then, please submit again."
        )

    return (
        "Sorry, I could not create the shipping support ticket "
        f"for Shipment ID `{shipment_id}`. "
        "Please try again or post in #shipping-support."
    )


def _created_text(issue_key, shipping_request):
    return (
        ":white_check_mark: *Ticket created successfully*\n\n"
        + _confirmation_text(issue_key, shipping_request)
    )


def _confirmation_text(issue_key, shipping_request):
    link = f"<{jira.browse_url(issue_key)}|{issue_key}>"

    text = (
        f"Thanks - your shipping support request was logged as {link} "
        f"for Shipment ID `{shipping_request.shipment_id}`."
    )

    if shipping_request.is_new_shipment:
        text += (
            "\nThis is a placeholder ID for a new shipment. "
            "Add the real Shipment ID to the ticket once you have it; "
            "the team will then link it to the shipment's Epic."
        )

    return text


class _Reply:
    """
    Where results go: the submitted popup and a DM to the requester.
    Without a view_id (e.g. resumed after a restart) only DMs are sent.
    """

    def __init__(self, client, user_id, view_id):
        self.client = client
        self.user_id = user_id
        self.view_id = view_id
        self.acked_at = time.monotonic()

    def popup(self, text):
        if self.view_id is None:
            return

        wait = MIN_PROGRESS_SECONDS - (time.monotonic() - self.acked_at)
        if wait > 0:
            _sleep(wait)

        # Fails harmlessly if the requester already closed the popup
        try:
            self.client.views_update(
                view_id=self.view_id, view=message_modal(text)
            )
        except Exception as slack_error:
            print(f"Could not update Slack modal {self.view_id}: {slack_error}")

    def dm(self, text):
        try:
            self.client.chat_postMessage(channel=self.user_id, text=text)
        except Exception as slack_error:
            print(f"Could not send Slack message to {self.user_id}: {slack_error}")
