import pytest

from shipping_support.jira.client import JiraError, JiraOutcomeUnknownError
from shipping_support.slack import views


# ---------------------------------------------------------
# Fakes
# ---------------------------------------------------------

class FakeJira:
    def __init__(self, create=("SSUP-1",), found=(), epics=(), set_parent_error=None):
        # Each create / find_ticket call takes the next value;
        # exceptions are raised
        self.create_outcomes = list(create)
        self.found = list(found)
        self.epics = list(epics)
        self.set_parent_error = set_parent_error
        self.calls = []

    def browse_url(self, issue_key):
        return f"https://x.atlassian.net/browse/{issue_key}"

    def create_support_ticket(self, shipping_request):
        self.calls.append(("create_support_ticket", shipping_request.shipment_id))
        outcome = self.create_outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def find_ticket(self, request_id):
        self.calls.append(("find_ticket", request_id))
        return self.found.pop(0) if self.found else None

    def find_epics(self, shipment_id):
        return self.epics

    def create_epic(self, shipment_id, origin=None, destination=None):
        self.calls.append(("create_epic", shipment_id))
        return "SSUP-100"

    def set_parent(self, issue_key, parent_key):
        self.calls.append(("set_parent", issue_key, parent_key))
        if self.set_parent_error:
            raise self.set_parent_error

    def add_label(self, issue_key, label):
        self.calls.append(("add_label", issue_key, label))

    def remove_label(self, issue_key, label):
        self.calls.append(("remove_label", issue_key, label))


class FakeSlack:
    def __init__(self):
        self.popups = []
        self.dms = []

    def views_update(self, view_id, view):
        self.popups.append(view["blocks"][0]["text"]["text"])

    def chat_postMessage(self, channel, text):
        self.dms.append(text)


class Ack:
    def __init__(self):
        self.calls = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)


class RunNow:
    """Runs submitted work immediately instead of in a thread pool."""

    def submit(self, func, *args):
        func(*args)


@pytest.fixture
def run(monkeypatch):
    """Submit the form; returns (ack, slack, background, sleeps)."""

    sleeps = []
    background = []

    monkeypatch.setattr(views, "jira_work", RunNow())
    # Fake time: sleeping moves the clock forward instead of waiting
    now = [1_000_000.0]

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(views, "_sleep", sleep)
    monkeypatch.setattr(views, "_clock", lambda: now[0])
    monkeypatch.setattr(views, "recent_epics", views.RecentEpics())
    monkeypatch.setattr(
        views, "_run_in_background",
        lambda func, *args: background.append((func, args)),
    )

    def submit(jira, shipment_id="FX1"):
        monkeypatch.setattr(views, "jira", jira)
        ack, slack = Ack(), FakeSlack()
        views.handle_shipping_support_submission(
            ack, make_body(shipment_id), slack
        )
        return ack, slack, background, sleeps

    return submit


def make_body(shipment_id):
    def text(value):
        return {"type": "plain_text_input", "value": value}

    return {
        "user": {"id": "U1", "name": "someone"},
        "view": {
            "id": "V1",
            "state": {"values": {
                "ticket_type_block": {"ticket_type": {
                    "selected_option": {"text": {"text": "Pickup Issue"}},
                }},
                "shipment_id_block": {"shipment_id": text(shipment_id)},
                "request_details_block": {"request_details": text("Late")},
                "requested_date_block": {"requested_date": {"selected_date": None}},
                "requested_time_block": {"requested_time": {"selected_time": None}},
                "origin_block": {"origin": text("Hyderabad")},
                "destination_block": {"destination": text("Delhi")},
                "package_info_block": {"package_info": text(None)},
                "file_links_notes_block": {"file_links_notes": text(None)},
            }},
        },
    }


# ---------------------------------------------------------
# Tests
# ---------------------------------------------------------

def test_invalid_shipment_id_shows_error_in_form(run):
    jira = FakeJira()
    ack, slack, _, _ = run(jira, shipment_id="FX1 FX2")

    assert ack.calls[0]["response_action"] == "errors"
    assert "shipment_id_block" in ack.calls[0]["errors"]
    assert jira.calls == []
    assert slack.popups == [] and slack.dms == []


def test_success_creates_routes_and_confirms(run):
    jira = FakeJira()
    ack, slack, background, _ = run(jira)

    assert ack.calls[0]["response_action"] == "update"
    assert ("set_parent", "SSUP-1", "SSUP-100") in jira.calls
    assert "Ticket created successfully" in slack.popups[0]
    assert "SSUP-1" in slack.dms[0]
    assert background == []


def test_definite_failure_says_try_again(run):
    jira = FakeJira(create=[JiraError("400 bad request")])
    _, slack, background, _ = run(jira)

    assert "Please try again" in slack.popups[0]
    assert "Please try again" in slack.dms[0]
    assert background == []
    assert not any(call[0] == "find_ticket" for call in jira.calls)


def test_unconfirmed_ticket_found_quickly_is_a_success(run):
    jira = FakeJira(create=[JiraOutcomeUnknownError("timeout")], found=[None, "SSUP-7"])
    _, slack, background, _ = run(jira)

    assert "Ticket created successfully" in slack.popups[0]
    assert "SSUP-7" in slack.dms[0]
    assert ("set_parent", "SSUP-7", "SSUP-100") in jira.calls
    assert background == []


def test_unconfirmed_ticket_found_later_is_routed_and_sent(run):
    quick_checks = views.TICKET_CHECK_SECONDS // views.TICKET_CHECK_INTERVAL
    jira = FakeJira(
        create=[JiraOutcomeUnknownError("timeout")],
        found=[None] * quick_checks + [None, "SSUP-8"],
    )
    _, slack, background, _ = run(jira)

    # Not found while the requester waited: no "try again" yet
    assert "did not confirm" in slack.popups[0]
    assert "Please try again" not in slack.dms[0]
    assert len(background) == 1

    func, args = background[0]
    func(*args)

    assert ("set_parent", "SSUP-8", "SSUP-100") in jira.calls
    assert "did create your ticket after all" in slack.dms[-1]
    assert "SSUP-8" in slack.dms[-1]


def test_unconfirmed_ticket_never_found_sends_nothing_more(run):
    jira = FakeJira(create=[JiraOutcomeUnknownError("timeout")])
    _, slack, background, _ = run(jira)

    func, args = background[0]
    func(*args)

    assert len(slack.dms) == 1
    assert not any(call[0] == "set_parent" for call in jira.calls)


def test_routing_failure_flags_ticket_but_still_confirms(run):
    jira = FakeJira(set_parent_error=JiraError("parent not allowed"))
    _, slack, _, _ = run(jira)

    assert ("add_label", "SSUP-1", "manual-review") in jira.calls
    assert "Ticket created successfully" in slack.popups[0]


def test_result_popup_waits_until_progress_popup_is_shown(run):
    _, _, _, sleeps = run(FakeJira())

    # Result came back instantly, so it waited before updating
    assert sleeps and 0 < sleeps[0] <= views.MIN_PROGRESS_SECONDS


def test_each_submission_gets_its_own_request_id():
    first = views.read_shipping_request(make_body("FX1"))
    second = views.read_shipping_request(make_body("FX1"))

    assert first.request_id and second.request_id
    assert first.request_id != second.request_id


def test_worker_errors_are_logged(capsys):
    def broken():
        raise RuntimeError("boom")

    views._safely(broken)

    assert "RuntimeError: boom" in capsys.readouterr().err


# ---------------------------------------------------------
# New shipments, failed review label, pending Epic
# ---------------------------------------------------------

def test_new_shipment_is_flagged_not_routed(run):
    jira = FakeJira()
    _, slack, _, _ = run(jira, shipment_id="NEW")

    assert ("add_label", "SSUP-1", "manual-review") in jira.calls
    assert not any(call[0] in ("set_parent", "create_epic") for call in jira.calls)
    assert "Ticket created successfully" in slack.popups[0]
    assert "link it to the shipment's Epic" in slack.dms[0]


def test_failed_review_label_is_not_retried(run):
    class LabelFails(FakeJira):
        def add_label(self, issue_key, label):
            self.calls.append(("add_label", issue_key, label))
            raise JiraError("403")

    # Two Epics -> needs review -> labelling fails
    jira = LabelFails(epics=["SSUP-7", "SSUP-9"])
    _, slack, _, _ = run(jira)

    assert [c for c in jira.calls if c[0] == "add_label"] == [
        ("add_label", "SSUP-1", "manual-review"),
    ]
    assert "Ticket created successfully" in slack.popups[0]


def test_unconfirmed_epic_starts_background_check(run, monkeypatch):
    from shipping_support.jira import epic_routing

    class EpicTimesOut(FakeJira):
        def create_epic(self, shipment_id, origin=None, destination=None):
            raise JiraOutcomeUnknownError("timeout")

    monkeypatch.setattr(epic_routing.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(
        views, "route_to_epic",
        lambda *args, **kwargs: epic_routing.route_to_epic(
            *args, **kwargs, sleep=lambda seconds: None
        ),
    )

    jira = EpicTimesOut()
    _, _, background, _ = run(jira)

    assert [func for func, _ in background] == [epic_routing.confirm_pending_epic]
    assert ("add_label", "SSUP-1", "manual-review") in jira.calls


def test_jira_down_says_try_later_without_recheck(run):
    from shipping_support.jira.client import JiraUnavailableError

    jira = FakeJira(create=[JiraUnavailableError("down")])
    _, slack, background, _ = run(jira)

    assert "not responding right now" in slack.popups[0]
    assert "was not created" in slack.dms[0]
    assert background == []
