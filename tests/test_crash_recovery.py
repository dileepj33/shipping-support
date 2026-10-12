"""
Crashes and restarts (D: Epic create write-ahead, E: unwritable file,
F: unreadable file that cannot be moved, G: no repeat "created" DM
after a restart, H: folder synced after each save).
"""

import pytest

from shipping_support import followups as followups_module
from shipping_support.followups import FollowUpFileError, FollowUpStore
from shipping_support.jira.client import JiraError
from shipping_support.jira.epic_routing import (
    CREATED_EPIC,
    NEEDS_REVIEW,
    RecentEpics,
    confirm_pending_epic,
    route_to_epic,
)
from shipping_support.slack import views

import test_followup_flow
from test_followup_flow import run_background
from test_views import FakeJira, FakeSlack


# Shared fixture: views wired to a follow-up file in tmp_path
app = test_followup_flow.app


class Crash(BaseException):
    """The process dying: not caught by `except Exception`."""


class Jira:
    def __init__(self, search=(), create="SSUP-100"):
        self.search = list(search)
        self.create = create
        self.calls = []

    def find_epics(self, shipment_id):
        return self.search.pop(0) if self.search else []

    def create_epic(self, shipment_id, origin=None, destination=None):
        self.calls.append(("create_epic", shipment_id))
        if isinstance(self.create, BaseException):
            raise self.create
        return self.create

    def set_parent(self, issue_key, parent_key):
        self.calls.append(("set_parent", issue_key, parent_key))

    def add_label(self, issue_key, label):
        self.calls.append(("add_label", issue_key, label))

    def remove_label(self, issue_key, label):
        self.calls.append(("remove_label", issue_key, label))

    def creates(self):
        return sum(1 for call in self.calls if call[0] == "create_epic")


def no_sleep(seconds):
    pass


# ---------------------------------------------------------
# D: write-ahead record before the Epic create
# ---------------------------------------------------------

def test_crash_during_epic_create_blocks_a_second_epic(tmp_path):
    path = tmp_path / "followups.json"
    before = RecentEpics(store=FollowUpStore(path))

    with pytest.raises(Crash):
        route_to_epic(Jira(create=Crash()), "SSUP-1", "FX1", "manual-review", recent=before)

    # Restart; Jira created the Epic but search does not show it yet
    after = RecentEpics(store=FollowUpStore(path))
    assert after.is_pending("FX1")
    assert after.waiting("FX1") == ["SSUP-1"]

    jira = Jira(search=[[]])
    result = route_to_epic(jira, "SSUP-2", "FX1", "manual-review", recent=after)
    assert result.outcome == NEEDS_REVIEW
    assert jira.creates() == 0

    # The Epic shows up: both tickets are put under it
    confirm = Jira(search=[["SSUP-100"]])
    confirm_pending_epic(confirm, "FX1", "manual-review", after, sleep=no_sleep)
    assert ("set_parent", "SSUP-1", "SSUP-100") in confirm.calls
    assert ("set_parent", "SSUP-2", "SSUP-100") in confirm.calls
    assert not after.has_unfinished("FX1")


def test_crash_after_epic_created_before_saving_blocks_a_second_epic(tmp_path, monkeypatch):
    path = tmp_path / "followups.json"
    before = RecentEpics(store=FollowUpStore(path))
    jira = Jira()

    def crash(*args):
        raise Crash()

    monkeypatch.setattr(before, "add", crash)  # dies right after Jira answered
    with pytest.raises(Crash):
        route_to_epic(jira, "SSUP-1", "FX1", "manual-review", recent=before)
    assert jira.creates() == 1

    after = RecentEpics(store=FollowUpStore(path))
    second = Jira(search=[[]])
    route_to_epic(second, "SSUP-2", "FX1", "manual-review", recent=after)

    assert second.creates() == 0
    assert after.is_pending("FX1")


def test_rejected_epic_create_does_not_block_shipment(tmp_path):
    path = tmp_path / "followups.json"
    recent = RecentEpics(store=FollowUpStore(path))

    with pytest.raises(JiraError):
        route_to_epic(
            Jira(create=JiraError("400", status_code=400)),
            "SSUP-1", "FX1", "manual-review", recent=recent,
        )

    assert not recent.is_pending("FX1")
    assert FollowUpStore(path).epics() == {}

    retry = Jira()
    result = route_to_epic(retry, "SSUP-2", "FX1", "manual-review", recent=recent)
    assert result.outcome == CREATED_EPIC
    assert retry.creates() == 1


def test_successful_epic_create_leaves_nothing_waiting(tmp_path):
    path = tmp_path / "followups.json"
    recent = RecentEpics(store=FollowUpStore(path))

    result = route_to_epic(Jira(), "SSUP-1", "FX1", "manual-review", recent=recent)

    assert result.outcome == CREATED_EPIC
    assert not recent.has_unfinished("FX1")
    assert recent.get("FX1") == "SSUP-100"
    saved = FollowUpStore(path).epics()["fx1"]
    assert saved["epic_key"] == "SSUP-100" and saved["waiting"] == []


# ---------------------------------------------------------
# E: an unwritable follow-up file stops the app at start
# ---------------------------------------------------------

def test_unwritable_location_refuses_to_start(tmp_path, monkeypatch):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("", encoding="utf-8")

    with pytest.raises(FollowUpFileError, match="cannot be written"):
        views.start_followups(FakeSlack(), path=blocker / "followups.json")


def test_writable_location_starts(tmp_path):
    path = tmp_path / "state" / "followups.json"

    views.start_followups(FakeSlack(), path=path)

    assert path.exists()


# ---------------------------------------------------------
# F: an unreadable file that cannot be moved is never overwritten
# ---------------------------------------------------------

def test_unreadable_unmovable_file_refuses_to_start(tmp_path, monkeypatch):
    path = tmp_path / "followups.json"
    path.write_text("{broken", encoding="utf-8")

    def cannot_move(src, dst):
        raise PermissionError("denied")

    monkeypatch.setattr(followups_module.os, "replace", cannot_move)

    with pytest.raises(FollowUpFileError, match="could not be moved aside"):
        FollowUpStore(path)

    assert path.read_text(encoding="utf-8") == "{broken"


# ---------------------------------------------------------
# G: after a restart, a confirmed ticket only finishes routing
# ---------------------------------------------------------

def test_confirmed_ticket_saved_before_telling_requester(app):
    seen = {}

    class Slack(FakeSlack):
        def chat_postMessage(self, channel, text):
            if not seen:
                seen["check"] = next(iter(app.store.ticket_checks().values()))
            super().chat_postMessage(channel, text)

    original = views._Reply.__init__

    def use_slack(self, client, user_id, view_id):
        original(self, Slack(), user_id, view_id)

    views._Reply.__init__ = use_slack
    try:
        app(FakeJira())
    finally:
        views._Reply.__init__ = original

    assert seen["check"]["issue_key"] == "SSUP-1"


def test_restart_after_confirmation_routes_without_new_dm(app, monkeypatch):
    request = views.read_shipping_request(views_body())
    seed = FollowUpStore(app.path)
    seed.put_ticket_check(request.request_id, {
        "request": views.dataclasses.asdict(request),
        "deadline": 0,
        "notified": True,
        "status": "active",
        "issue_key": "SSUP-1",
    })

    jira = FakeJira()
    monkeypatch.setattr(views, "jira", jira)
    slack = FakeSlack()

    views.start_followups(slack, path=app.path)
    assert [func.__name__ for func, _ in app.background] == ["_finish_routing"]

    run_background(app)

    assert slack.dms == []
    assert not any(call[0] == "find_ticket" for call in jira.calls)
    assert ("set_parent", "SSUP-1", "SSUP-100") in jira.calls
    assert views.followups.ticket_checks() == {}


def views_body():
    from test_views import make_body

    return make_body("FX1")


# ---------------------------------------------------------
# H: the folder is synced after the rename (Linux and macOS)
# ---------------------------------------------------------

def test_folder_synced_after_save_on_posix(tmp_path, monkeypatch):
    synced = []

    monkeypatch.setattr(followups_module.os, "name", "posix")
    monkeypatch.setattr(followups_module.os, "open", lambda path, flags: ("dir", str(path)))
    monkeypatch.setattr(followups_module.os, "fsync", synced.append)
    monkeypatch.setattr(followups_module.os, "close", lambda fd: None)

    followups_module._sync_folder(tmp_path)

    assert synced == [("dir", str(tmp_path))]


def test_failed_folder_sync_does_not_fail_save(tmp_path, monkeypatch):
    real_open = followups_module.os.open

    def open_folder_fails(path, flags, *args):
        if flags == followups_module.os.O_RDONLY:
            raise OSError("folder sync not supported")
        return real_open(path, flags, *args)  # temp file creation

    # Paths first: pretending to be Linux breaks building them on Windows
    store = FollowUpStore(tmp_path / "followups.json")
    monkeypatch.setattr(followups_module.os, "name", "posix")
    monkeypatch.setattr(followups_module.os, "open", open_folder_fails)

    store.check_writable()
    store.put_ticket_check("a", {"x": 1})

    monkeypatch.undo()
    assert FollowUpStore(tmp_path / "followups.json").ticket_checks() == {"a": {"x": 1}}
