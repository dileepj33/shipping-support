"""
Slack flow with saved follow-ups: confirmation order, ticket checks
that survive a restart, and resuming at startup.
"""

import json

import pytest

from shipping_support.followups import UNRESOLVED, FollowUpStore
from shipping_support.jira.client import JiraError, JiraOutcomeUnknownError
from shipping_support.slack import views

from test_views import FakeJira, FakeSlack, make_body, Ack


@pytest.fixture
def app(monkeypatch, tmp_path):
    """Views wired to a follow-up file in tmp_path, with fake time."""

    now = [1_000_000.0]
    background = []

    def sleep(seconds):
        now[0] += seconds

    store = FollowUpStore(tmp_path / "followups.json")
    monkeypatch.setattr(views, "followups", store)
    monkeypatch.setattr(views, "recent_epics", views.RecentEpics(store=store))
    monkeypatch.setattr(views, "_sleep", sleep)
    monkeypatch.setattr(views, "_clock", lambda: now[0])
    monkeypatch.setattr(
        views, "_run_in_background",
        lambda func, *args: background.append((func, args)),
    )

    class RunNow:
        def submit(self, func, *args):
            func(*args)

    monkeypatch.setattr(views, "jira_work", RunNow())

    def submit(jira, shipment_id="FX1"):
        monkeypatch.setattr(views, "jira", jira)
        slack = FakeSlack()
        views.handle_shipping_support_submission(Ack(), make_body(shipment_id), slack)
        return slack

    submit.store = store
    submit.background = background
    submit.path = tmp_path / "followups.json"
    return submit


def run_background(app):
    while app.background:
        func, args = app.background.pop(0)
        func(*args)


# ---------------------------------------------------------
# Step 4: confirm creation first, Epic status separately
# ---------------------------------------------------------

def test_creation_confirmed_before_epic_routing(app):
    slack_holder = {}

    class OrderJira(FakeJira):
        def set_parent(self, issue_key, parent_key):
            # The requester already heard about the ticket
            slack = slack_holder["slack"]
            assert any("Ticket created successfully" in p for p in slack.popups)
            assert slack.dms and "SSUP-1" in slack.dms[0]
            super().set_parent(issue_key, parent_key)

    jira = OrderJira()
    original = FakeSlack.__init__

    def capture(self):
        original(self)
        slack_holder["slack"] = self

    FakeSlack.__init__ = capture
    try:
        slack = app(jira)
    finally:
        FakeSlack.__init__ = original

    assert ("set_parent", "SSUP-1", "SSUP-100") in jira.calls
    assert "Adding it to the shipment's Epic" in slack.popups[0]
    assert "Added to the shipment's Epic" in slack.popups[-1]
    assert "SSUP-100" in slack.popups[-1]


def test_epic_failure_shown_separately_from_creation(app):
    slack = app(FakeJira(set_parent_error=JiraError("parent not allowed")))

    assert "Ticket created successfully" in slack.popups[-1]
    assert "Not added to an Epic" in slack.popups[-1]


def test_unconfirmed_create_never_reported_as_success(app):
    slack = app(FakeJira(create=[JiraOutcomeUnknownError("timeout")]))

    assert not any("created successfully" in p for p in slack.popups)
    assert not any("logged as" in d for d in slack.dms)
    assert "may or may not have been created" in slack.popups[-1]


# ---------------------------------------------------------
# Ticket checks are saved before the create and removed after
# ---------------------------------------------------------

def test_ticket_check_saved_before_create(app):
    seen = {}

    class CheckingJira(FakeJira):
        def create_support_ticket(self, shipping_request):
            seen["checks"] = app.store.ticket_checks()
            return super().create_support_ticket(shipping_request)

    app(CheckingJira())

    assert len(seen["checks"]) == 1
    entry = next(iter(seen["checks"].values()))
    assert entry["request"]["shipment_id"] == "FX1"
    assert entry["notified"] is False


def test_ticket_check_removed_after_success(app):
    app(FakeJira())
    assert app.store.ticket_checks() == {}


def test_ticket_check_removed_after_definite_failure(app):
    app(FakeJira(create=[JiraError("400 bad request")]))
    assert app.store.ticket_checks() == {}


def test_unconfirmed_ticket_check_kept_until_found(app):
    jira = FakeJira(create=[JiraOutcomeUnknownError("timeout")])
    app(jira)

    checks = app.store.ticket_checks()
    assert len(checks) == 1
    assert next(iter(checks.values()))["notified"] is True

    jira.found = [None, "SSUP-8"]
    run_background(app)

    assert app.store.ticket_checks() == {}
    assert ("set_parent", "SSUP-8", "SSUP-100") in jira.calls


def test_lookups_failing_until_deadline_keep_check_unresolved(app):
    class SearchDown(FakeJira):
        def find_ticket(self, request_id):
            raise JiraError("503", status_code=503)

    slack = app(SearchDown(create=[JiraOutcomeUnknownError("timeout")]))
    run_background(app)

    entry = next(iter(app.store.ticket_checks().values()))
    assert entry["status"] == UNRESOLVED
    assert "check with #shipping-support before submitting again" in slack.dms[-1]


def test_not_found_after_restart_asks_to_resubmit(app, monkeypatch):
    # A check left from a crash mid-create: the requester never heard back
    monkeypatch.setattr(views, "jira", FakeJira())  # searches work, nothing found
    request = views.read_shipping_request(make_body("FX1"))
    views._save_ticket_check(request, deadline=0, notified=False)
    slack = FakeSlack()
    reply = views._Reply(slack, "U1", view_id=None)

    views._recheck_ticket(request, reply, views._clock() + 60, False)

    assert "was not submitted" in slack.dms[-1]
    assert app.store.ticket_checks() == {}


# ---------------------------------------------------------
# Resuming at startup
# ---------------------------------------------------------

def test_start_followups_resumes_ticket_checks_and_pending_epics(app, monkeypatch):
    request = views.read_shipping_request(make_body("FX1"))
    seed = FollowUpStore(app.path)
    seed.put_ticket_check(request.request_id, {
        "request": views.dataclasses.asdict(request),
        "deadline": 0,
        "notified": True,
        "status": "active",
    })
    views.RecentEpics(store=seed).mark_pending("FX9", "SSUP-5")

    jira = FakeJira(found=["SSUP-8"], epics=["SSUP-100"])
    monkeypatch.setattr(views, "jira", jira)
    slack = FakeSlack()

    real_confirm = views.confirm_pending_epic

    def confirm_pending_epic(*args):
        return real_confirm(*args, sleep=lambda seconds: None)

    monkeypatch.setattr(views, "confirm_pending_epic", confirm_pending_epic)

    views.start_followups(slack, path=app.path)

    funcs = sorted(func.__name__ for func, _ in app.background)
    assert funcs == ["_recheck_ticket", "confirm_pending_epic"]

    run_background(app)

    assert "did create your ticket after all" in slack.dms[0]
    assert ("set_parent", "SSUP-5", "SSUP-100") in jira.calls
    assert ("remove_label", "SSUP-5", "manual-review") in jira.calls
    assert views.followups.ticket_checks() == {}


def test_start_followups_with_corrupt_file_still_starts(app, capsys):
    app.path.write_text("{broken", encoding="utf-8")

    views.start_followups(FakeSlack(), path=app.path)

    assert views.followups.ticket_checks() == {}
    assert list(app.path.parent.glob("followups.json.corrupt-*"))
    assert "WARNING" in capsys.readouterr().out


def test_unreadable_entry_is_left_in_file(app, capsys):
    app.path.write_text(json.dumps({
        "ticket_checks": {"bad": {"deadline": 0}},
        "epics": {},
    }), encoding="utf-8")

    views.start_followups(FakeSlack(), path=app.path)

    assert app.background == []
    assert "bad" in views.followups.ticket_checks()
    assert "Cannot resume" in capsys.readouterr().out
