"""
Pending Epics: lookups that fail, holds that expire, background
confirmation and saved state across restarts.
"""

import pytest

from shipping_support.followups import UNRESOLVED, FollowUpStore
from shipping_support.jira.client import (
    JiraError,
    JiraOutcomeUnknownError,
    JiraUnavailableError,
)
from shipping_support.jira.epic_routing import (
    NEEDS_REVIEW,
    PENDING_CHECK_INTERVAL,
    RecentEpics,
    confirm_pending_epic,
    route_to_epic,
)


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


class Jira:
    """Fake Jira; `search` is a list of results or exceptions, one per lookup."""

    def __init__(self, search=(), create=None):
        self.search = list(search)
        self.create = create
        self.calls = []

    def find_epics(self, shipment_id):
        self.calls.append(("find_epics", shipment_id))
        result = self.search.pop(0) if self.search else []
        if isinstance(result, Exception):
            raise result
        return result

    def create_epic(self, shipment_id, origin=None, destination=None):
        self.calls.append(("create_epic", shipment_id))
        if isinstance(self.create, Exception):
            raise self.create
        return self.create or "SSUP-100"

    def set_parent(self, issue_key, parent_key):
        self.calls.append(("set_parent", issue_key, parent_key))

    def add_label(self, issue_key, label):
        self.calls.append(("add_label", issue_key, label))

    def remove_label(self, issue_key, label):
        self.calls.append(("remove_label", issue_key, label))

    def count(self, name):
        return sum(1 for call in self.calls if call[0] == name)


def no_sleep(seconds):
    pass


def only_unresolved(store):
    """The single unresolved Epic record in the store."""

    records = list(store.unresolved_epics().values())
    assert len(records) == 1, records
    return records[0]


# ---------------------------------------------------------
# Step 2: failed lookups never lead to a create
# ---------------------------------------------------------

@pytest.mark.parametrize("lookup_error", [
    JiraUnavailableError("breaker open"),
    JiraError("500", status_code=500),
    JiraOutcomeUnknownError("timeout"),
    RuntimeError("unexpected"),
])
def test_failed_lookups_after_unconfirmed_create_mark_pending(lookup_error):
    recent = RecentEpics()
    # First lookup works (nothing found), then every lookup fails
    jira = Jira(search=[[]] + [lookup_error] * 50, create=JiraOutcomeUnknownError("timeout"))

    result = route_to_epic(jira, "SSUP-1", "FX1", "manual-review", recent=recent, sleep=no_sleep)

    assert result.outcome == NEEDS_REVIEW
    assert result.epic_pending
    assert recent.is_pending("FX1")
    assert recent.waiting("FX1") == ["SSUP-1"]
    assert ("add_label", "SSUP-1", "manual-review") in jira.calls
    assert jira.count("create_epic") == 1


def test_next_request_while_pending_does_not_create():
    recent = RecentEpics()
    first = Jira(search=[[]] + [JiraUnavailableError("down")] * 50, create=JiraOutcomeUnknownError("t"))
    route_to_epic(first, "SSUP-1", "FX1", "manual-review", recent=recent, sleep=no_sleep)

    # Search works again but the Epic is not indexed yet
    second = Jira(search=[[]])
    result = route_to_epic(second, "SSUP-2", "fx1", "manual-review", recent=recent, sleep=no_sleep)

    assert result.outcome == NEEDS_REVIEW
    assert second.count("create_epic") == 0
    assert recent.waiting("FX1") == ["SSUP-1", "SSUP-2"]


def test_first_lookup_failure_creates_nothing():
    recent = RecentEpics()
    jira = Jira(search=[JiraUnavailableError("down")])

    with pytest.raises(JiraUnavailableError):
        route_to_epic(jira, "SSUP-1", "FX1", "manual-review", recent=recent)

    assert jira.count("create_epic") == 0


# ---------------------------------------------------------
# Step 3: pending hold, expiry and background confirmation
# ---------------------------------------------------------

def test_new_waiting_ticket_extends_hold():
    clock = Clock()
    recent = RecentEpics(pending_hold_seconds=3600, clock=clock)
    recent.mark_pending("FX1", "SSUP-1")

    clock.now += 3000
    recent.mark_pending("FX1", "SSUP-2")

    clock.now += 3000  # 6000s after the first, 3000s after the last
    assert recent.is_pending("FX1")

    clock.now += 601
    assert not recent.is_pending("FX1")


def test_expired_entry_kept_as_unresolved_and_logged(tmp_path, capsys):
    clock = Clock()
    store = FollowUpStore(tmp_path / "followups.json", clock=clock)
    recent = RecentEpics(pending_hold_seconds=3600, clock=clock, store=store)
    recent.mark_pending("FX1", "SSUP-1")

    clock.now += 3601
    assert not recent.is_pending("FX1")

    saved = only_unresolved(store)
    assert store.epics() == {}
    assert saved["status"] == UNRESOLVED
    assert saved["waiting"] == ["SSUP-1"]
    out = capsys.readouterr().out
    assert "UNRESOLVED EPIC" in out and "SSUP-1" in out


def test_background_check_stops_at_hold_and_keeps_work(tmp_path):
    clock = Clock()
    store = FollowUpStore(tmp_path / "followups.json", clock=clock)
    recent = RecentEpics(pending_hold_seconds=3600, clock=clock, store=store)
    recent.mark_pending("FX1", "SSUP-1")
    jira = Jira()  # never finds the Epic

    def sleep(seconds):
        clock.now += seconds

    confirm_pending_epic(jira, "FX1", "manual-review", recent, sleep=sleep)

    checks = jira.count("find_epics")
    assert 0 < checks <= 3600 // PENDING_CHECK_INTERVAL + 1
    assert only_unresolved(store)["status"] == UNRESOLVED
    assert jira.count("set_parent") == 0


def test_background_check_survives_errors_then_resolves():
    recent = RecentEpics()
    recent.mark_pending("FX1", "SSUP-1")
    jira = Jira(search=[RuntimeError("boom"), JiraError("503", status_code=503), ["SSUP-100"]])

    confirm_pending_epic(jira, "FX1", "manual-review", recent, sleep=no_sleep)

    assert ("set_parent", "SSUP-1", "SSUP-100") in jira.calls
    assert ("remove_label", "SSUP-1", "manual-review") in jira.calls
    assert not recent.has_unfinished("FX1")
    assert recent.get("FX1") == "SSUP-100"


def test_failed_waiting_ticket_is_retried():
    recent = RecentEpics()
    recent.mark_pending("FX1", "SSUP-1")
    recent.mark_pending("FX1", "SSUP-2")

    class FlakyJira(Jira):
        failed = False

        def set_parent(self, issue_key, parent_key):
            if issue_key == "SSUP-1" and not self.failed:
                self.failed = True
                raise JiraError("409")
            super().set_parent(issue_key, parent_key)

    jira = FlakyJira(search=[["SSUP-100"]])
    confirm_pending_epic(jira, "FX1", "manual-review", recent, sleep=no_sleep)

    assert ("set_parent", "SSUP-1", "SSUP-100") in jira.calls
    assert ("set_parent", "SSUP-2", "SSUP-100") in jira.calls
    assert recent.waiting("FX1") == []


def test_several_epics_gives_up_without_guessing(tmp_path):
    store = FollowUpStore(tmp_path / "followups.json")
    recent = RecentEpics(store=store)
    recent.mark_pending("FX1", "SSUP-1")
    jira = Jira(search=[["SSUP-7", "SSUP-9"]])

    confirm_pending_epic(jira, "FX1", "manual-review", recent, sleep=no_sleep)

    assert jira.count("set_parent") == 0
    assert "several Epics" in only_unresolved(store)["reason"]


# ---------------------------------------------------------
# Saved state across restarts
# ---------------------------------------------------------

def test_pending_epic_restored_after_restart(tmp_path):
    path = tmp_path / "followups.json"
    RecentEpics(store=FollowUpStore(path)).mark_pending("FX1", "SSUP-1")

    restarted = RecentEpics(store=FollowUpStore(path))

    assert restarted.is_pending("fx1")
    assert restarted.waiting("FX1") == ["SSUP-1"]
    assert restarted.unfinished_shipments() == ["FX1"]


def test_created_epic_restored_after_restart(tmp_path):
    # Search may not show a just-created Epic; a restart must not forget it
    path = tmp_path / "followups.json"
    RecentEpics(store=FollowUpStore(path)).add("FX1", "SSUP-100")

    restarted = RecentEpics(store=FollowUpStore(path))
    jira = Jira(search=[[]])
    result = route_to_epic(jira, "SSUP-2", "FX1", "manual-review", recent=restarted)

    assert result.epic_key == "SSUP-100"
    assert jira.count("create_epic") == 0


def test_finished_entries_are_removed_from_file(tmp_path):
    clock = Clock()
    path = tmp_path / "followups.json"
    store = FollowUpStore(path, clock=clock)
    recent = RecentEpics(ttl_seconds=600, clock=clock, store=store)
    recent.add("FX1", "SSUP-100")

    clock.now += 601
    assert recent.get("FX1") is None
    assert store.epics() == {}


def test_unresolved_entries_logged_not_resumed_on_restart(tmp_path, capsys):
    clock = Clock()
    path = tmp_path / "followups.json"
    store = FollowUpStore(path, clock=clock)
    recent = RecentEpics(pending_hold_seconds=60, clock=clock, store=store)
    recent.mark_pending("FX1", "SSUP-1")
    clock.now += 61
    recent.is_pending("FX1")
    capsys.readouterr()

    restarted = RecentEpics(store=FollowUpStore(path, clock=clock), clock=clock)

    assert restarted.unfinished_shipments() == []
    assert "UNRESOLVED EPIC" in capsys.readouterr().out
    assert only_unresolved(FollowUpStore(path))["status"] == UNRESOLVED
