"""
Regression tests for the three restart-recovery blockers found in the
final review (A: endless retries, B: lost unresolved records,
C: startup crash on a bad saved entry).
"""

import json

from shipping_support.followups import UNRESOLVED, FollowUpStore
from shipping_support.jira.client import JiraError
from shipping_support.jira.epic_routing import (
    PENDING_CHECK_INTERVAL,
    RecentEpics,
    confirm_pending_epic,
    log_unresolved_epic,
)


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


class EpicFoundButTicketGone:
    """The Epic shows up, but the waiting ticket can never be linked."""

    def __init__(self):
        self.set_parent_calls = 0

    def find_epics(self, shipment_id):
        return ["SSUP-100"]

    def set_parent(self, issue_key, parent_key):
        self.set_parent_calls += 1
        raise JiraError("404 issue does not exist", status_code=404)

    def remove_label(self, issue_key, label):
        pass


# ---------------------------------------------------------
# A: a ticket that can never be linked must not be retried forever
# ---------------------------------------------------------

def test_unlinkable_waiting_ticket_ends_unresolved(tmp_path):
    clock = Clock()
    store = FollowUpStore(tmp_path / "followups.json", clock=clock)
    recent = RecentEpics(pending_hold_seconds=3600, clock=clock, store=store)
    recent.mark_pending("FX1", "SSUP-1")
    jira = EpicFoundButTicketGone()
    checks = []

    def sleep(seconds):
        clock.now += seconds
        checks.append(seconds)
        assert len(checks) < 1000, "still retrying: hold is being extended"

    confirm_pending_epic(jira, "FX1", "manual-review", recent, sleep=sleep)

    # Stopped about an hour after the Epic was found (finding it is
    # the last activity), and kept for people to check
    assert len(checks) <= 3600 // PENDING_CHECK_INTERVAL + 2
    assert not recent.has_unfinished("FX1")
    records = list(store.unresolved_epics().values())
    assert len(records) == 1
    assert records[0]["epic_key"] == "SSUP-100"
    assert records[0]["waiting"] == ["SSUP-1"]


def test_retrying_same_epic_does_not_extend_hold():
    clock = Clock()
    recent = RecentEpics(pending_hold_seconds=3600, clock=clock)
    recent.mark_pending("FX1", "SSUP-1")
    recent.add("FX1", "SSUP-100")

    clock.now += 3000
    recent.add("FX1", "SSUP-100")  # a retry: not new activity
    clock.now += 601

    assert not recent.has_unfinished("FX1")


def test_new_waiting_ticket_still_extends_hold():
    clock = Clock()
    recent = RecentEpics(pending_hold_seconds=3600, clock=clock)
    recent.mark_pending("FX1", "SSUP-1")

    clock.now += 3000
    recent.mark_pending("FX1", "SSUP-2")
    clock.now += 601

    assert recent.is_pending("FX1")


# ---------------------------------------------------------
# B: unresolved records survive later work for the same shipment
# ---------------------------------------------------------

def test_unresolved_record_survives_new_epic_and_cleanup(tmp_path):
    clock = Clock()
    path = tmp_path / "followups.json"
    store = FollowUpStore(path, clock=clock)
    recent = RecentEpics(
        ttl_seconds=600, pending_hold_seconds=60, clock=clock, store=store
    )

    recent.mark_pending("FX1", "SSUP-1")
    clock.now += 61
    recent.is_pending("FX1")  # expires -> unresolved

    # Same shipment: a new Epic, then the created entry expires
    recent.add("FX1", "SSUP-200")
    clock.now += 601
    recent.get("FX1")

    records = list(FollowUpStore(path).unresolved_epics().values())
    assert len(records) == 1
    assert records[0]["waiting"] == ["SSUP-1"]
    assert records[0]["status"] == UNRESOLVED
    assert FollowUpStore(path).epics() == {}


def test_two_unresolved_records_for_one_shipment_are_both_kept(tmp_path):
    clock = Clock()
    store = FollowUpStore(tmp_path / "followups.json", clock=clock)
    recent = RecentEpics(pending_hold_seconds=60, clock=clock, store=store)

    for ticket in ("SSUP-1", "SSUP-2"):
        recent.mark_pending("FX1", ticket)
        clock.now += 61
        recent.is_pending("FX1")

    waiting = sorted(r["waiting"][0] for r in store.unresolved_epics().values())
    assert waiting == ["SSUP-1", "SSUP-2"]


def test_unresolved_records_logged_at_every_start(tmp_path, capsys):
    clock = Clock()
    path = tmp_path / "followups.json"
    recent = RecentEpics(
        pending_hold_seconds=60, clock=clock, store=FollowUpStore(path, clock=clock)
    )
    recent.mark_pending("FX1", "SSUP-1")
    clock.now += 61
    recent.is_pending("FX1")
    capsys.readouterr()

    for _ in range(2):
        RecentEpics(store=FollowUpStore(path), clock=clock)
        assert "UNRESOLVED EPIC" in capsys.readouterr().out


def test_old_format_unresolved_entry_is_moved_not_lost(tmp_path):
    path = tmp_path / "followups.json"
    path.write_text(json.dumps({"ticket_checks": {}, "epics": {"fx1": {
        "shipment_id": "FX1", "status": "unresolved", "epic_key": None,
        "waiting": ["SSUP-1"], "since": 0, "last_activity": 0,
    }}}), encoding="utf-8")

    recent = RecentEpics(store=FollowUpStore(path))

    assert not recent.is_pending("FX1")
    saved = FollowUpStore(path)
    assert saved.epics() == {}
    assert list(saved.unresolved_epics().values())[0]["waiting"] == ["SSUP-1"]


# ---------------------------------------------------------
# C: a bad saved entry never stops the app from starting
# ---------------------------------------------------------

def test_entry_missing_field_does_not_crash_start(tmp_path, capsys):
    path = tmp_path / "followups.json"
    bad = {"shipment_id": "FX1", "status": "active", "waiting": []}
    path.write_text(
        json.dumps({"ticket_checks": {}, "epics": {"fx1": bad}}), encoding="utf-8"
    )

    recent = RecentEpics(store=FollowUpStore(path))

    assert recent.unfinished_shipments() == []
    assert "invalid" in capsys.readouterr().out
    record = list(FollowUpStore(path).unresolved_epics().values())[0]
    assert record["original"] == bad
    assert "last_activity" in record["reason"]


def test_assorted_bad_entries_do_not_crash_start(tmp_path):
    path = tmp_path / "followups.json"
    path.write_text(json.dumps({"ticket_checks": {}, "epics": {
        "a": "not an object",
        "b": {"shipment_id": "B", "status": "weird", "epic_key": None,
              "waiting": [], "last_activity": 0},
        "c": {"shipment_id": "C", "status": "active", "epic_key": 5,
              "waiting": [], "last_activity": 0},
        "d": {"shipment_id": "D", "status": "active", "epic_key": None,
              "waiting": "SSUP-1", "last_activity": 0},
        "e": {"shipment_id": "E", "status": "active", "epic_key": None,
              "waiting": ["SSUP-9"], "since": 0, "last_activity": 9e18},
    }, "unresolved_epics": {"x": "garbage", "y": {"waiting": 3}}}), encoding="utf-8")

    recent = RecentEpics(store=FollowUpStore(path))

    # The one valid entry is resumed; the rest are kept, not dropped
    assert recent.unfinished_shipments() == ["E"]
    assert len(FollowUpStore(path).unresolved_epics()) == 6


def test_logging_tolerates_hand_edited_records(capsys):
    log_unresolved_epic("garbage")
    log_unresolved_epic({"waiting": 3})

    assert capsys.readouterr().out.count("UNRESOLVED EPIC") == 2
