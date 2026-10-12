from shipping_support.jira.client import (
    JiraClient,
    _jql_field_ref,
    _jql_phrase,
    MAX_SUMMARY_LENGTH,
    epic_summary,
)
from shipping_support.jira.epic_routing import (
    CREATED_EPIC,
    LINKED_EXISTING,
    NEEDS_REVIEW,
    RecentEpics,
    route_to_epic,
)


class FakeJira:
    def __init__(self, epics):
        self.epics = epics
        self.calls = []

    def find_epics(self, shipment_id):
        return self.epics

    def create_epic(self, shipment_id, origin=None, destination=None):
        self.calls.append(("create_epic", shipment_id, origin, destination))
        return "SSUP-100"

    def set_parent(self, issue_key, parent_key):
        self.calls.append(("set_parent", issue_key, parent_key))

    def add_label(self, issue_key, label):
        self.calls.append(("add_label", issue_key, label))

    def remove_label(self, issue_key, label):
        self.calls.append(("remove_label", issue_key, label))


def test_one_epic_sets_parent():
    jira = FakeJira(["SSUP-7"])
    result = route_to_epic(jira, "SSUP-1", "FX1", "manual-review")

    assert result.outcome == LINKED_EXISTING
    assert jira.calls == [("set_parent", "SSUP-1", "SSUP-7")]


def test_no_epic_creates_one():
    jira = FakeJira([])
    result = route_to_epic(
        jira, "SSUP-1", "FX1", "manual-review",
        origin="Hyderabad", destination="Delhi",
    )

    assert result.outcome == CREATED_EPIC
    assert jira.calls == [
        ("create_epic", "FX1", "Hyderabad", "Delhi"),
        ("set_parent", "SSUP-1", "SSUP-100"),
    ]


def test_several_epics_flags_for_review():
    jira = FakeJira(["SSUP-7", "SSUP-9"])
    result = route_to_epic(jira, "SSUP-1", "FX1", "manual-review")

    assert result.outcome == NEEDS_REVIEW
    assert result.candidate_keys == ("SSUP-7", "SSUP-9")
    assert jira.calls == [("add_label", "SSUP-1", "manual-review")]


# ---------------------------------------------------------
# Exact matching of fuzzy search results
# ---------------------------------------------------------

def make_client(field=None):
    return JiraClient(
        "https://x.atlassian.net", "a@b.c", "t", "SSUP",
        shipment_id_field=field,
    )


def test_matches_on_custom_field_exactly():
    client = make_client("customfield_10050")

    assert client._epic_matches({"customfield_10050": "FX1"}, "FX1")
    assert not client._epic_matches({"customfield_10050": "FX1-2"}, "FX1")
    # Shipment IDs are case-insensitive
    assert client._epic_matches({"customfield_10050": "fx1"}, "FX1")


def test_matches_on_summary_prefix():
    client = make_client()

    assert client._epic_matches({"summary": "FX1 (Hyderabad - Delhi)"}, "FX1")
    assert client._epic_matches({"summary": "FX1 - Shipment"}, "FX1")
    assert client._epic_matches({"summary": "FX1"}, "FX1")
    assert not client._epic_matches({"summary": "FX12 - Shipment"}, "FX1")
    assert not client._epic_matches({"summary": "Re FX1"}, "FX1")
    assert client._epic_matches({"summary": "fx1 (Hyderabad - Delhi)"}, "FX1")


def test_jql_helpers():
    assert _jql_field_ref("customfield_10050") == "cf[10050]"
    assert _jql_phrase("FX-1") == '"\\"FX-1\\""'


def test_epic_summary():
    assert epic_summary("SVR8005", " Hyderabad ", "Delhi") == "SVR8005 (Hyderabad - Delhi)"
    assert epic_summary("SVR8005", "Hyderabad", None) == "SVR8005 (from Hyderabad)"
    assert epic_summary("SVR8005", None, "Delhi") == "SVR8005 (to Delhi)"
    assert epic_summary("SVR8005") == "SVR8005"


def test_long_epic_summary_is_cut_to_jira_limit():
    summary = epic_summary("SVR8005", "A" * 300, "B" * 300)

    assert len(summary) == MAX_SUMMARY_LENGTH
    assert summary.startswith("SVR8005 (")


# ---------------------------------------------------------
# Duplicate Epics while Jira search catches up
# ---------------------------------------------------------

class SlowIndexJira(FakeJira):
    """Search never shows Epics created here, like Jira's index lag."""

    def __init__(self):
        super().__init__([])
        self.created = 0

    def create_epic(self, shipment_id, origin=None, destination=None):
        self.created += 1
        return f"SSUP-{100 + self.created}"


def test_recent_epic_reused_before_search_shows_it():
    jira = SlowIndexJira()
    recent = RecentEpics()

    first = route_to_epic(jira, "SSUP-1", "FX1", "manual-review", recent=recent)
    second = route_to_epic(jira, "SSUP-2", "FX1", "manual-review", recent=recent)

    assert first.outcome == CREATED_EPIC
    assert second.outcome == LINKED_EXISTING
    assert second.epic_key == first.epic_key
    assert jira.created == 1


def test_recent_epic_added_to_search_results():
    jira = FakeJira(["SSUP-7"])
    recent = RecentEpics()
    recent.add("FX1", "SSUP-100")

    result = route_to_epic(jira, "SSUP-1", "FX1", "manual-review", recent=recent)

    assert result.outcome == NEEDS_REVIEW
    assert result.candidate_keys == ("SSUP-7", "SSUP-100")


def test_recent_epic_expires():
    now = [0.0]
    recent = RecentEpics(ttl_seconds=60, clock=lambda: now[0])
    recent.add("FX1", "SSUP-100")

    assert recent.get("FX1") == "SSUP-100"
    now[0] = 61.0
    assert recent.get("FX1") is None


def test_parallel_requests_create_one_epic():
    import threading

    jira = SlowIndexJira()
    recent = RecentEpics()

    threads = [
        threading.Thread(
            target=route_to_epic,
            args=(jira, f"SSUP-{i}", "FX1", "manual-review"),
            kwargs={"recent": recent},
        )
        for i in range(10)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert jira.created == 1


# ---------------------------------------------------------
# Creating an Epic times out (Jira may still have created it)
# ---------------------------------------------------------

class TimeoutJira(FakeJira):
    """create_epic times out; the Epic appears in search later (or not)."""

    def __init__(self, epics_after_wait):
        super().__init__([])
        self.epics_after_wait = epics_after_wait
        self.create_calls = 0

    def create_epic(self, shipment_id, origin=None, destination=None):
        from shipping_support.jira.client import JiraOutcomeUnknownError

        self.create_calls += 1
        raise JiraOutcomeUnknownError("slow")


def test_timed_out_epic_is_found_and_linked():
    jira = TimeoutJira(["SSUP-100"])
    recent = RecentEpics()

    def sleep(seconds):
        jira.epics = jira.epics_after_wait

    result = route_to_epic(
        jira, "SSUP-1", "FX1", "manual-review", recent=recent, sleep=sleep,
    )

    assert result.outcome == CREATED_EPIC
    assert result.epic_key == "SSUP-100"
    assert jira.calls == [("set_parent", "SSUP-1", "SSUP-100")]
    assert jira.create_calls == 1
    assert recent.get("FX1") == "SSUP-100"


def test_timed_out_epic_never_found_is_flagged_not_recreated():
    jira = TimeoutJira([])
    sleeps = []

    result = route_to_epic(
        jira, "SSUP-1", "FX1", "manual-review",
        recent=RecentEpics(), sleep=sleeps.append,
    )

    assert result.outcome == NEEDS_REVIEW
    assert jira.calls == [("add_label", "SSUP-1", "manual-review")]
    assert jira.create_calls == 1
    assert sum(sleeps) >= 30


# ---------------------------------------------------------
# Per-Shipment-ID locks
# ---------------------------------------------------------

def test_other_shipment_ids_do_not_wait():
    import threading

    recent = RecentEpics()
    acquired = threading.Event()

    def other():
        with recent.lock("FX2"):
            acquired.set()

    with recent.lock("FX1"):
        thread = threading.Thread(target=other)
        thread.start()
        assert acquired.wait(timeout=2)
        thread.join()


def test_same_shipment_id_waits():
    import threading

    recent = RecentEpics()
    acquired = threading.Event()

    def same():
        with recent.lock("FX1"):
            acquired.set()

    with recent.lock("FX1"):
        thread = threading.Thread(target=same)
        thread.start()
        assert not acquired.wait(timeout=0.2)

    assert acquired.wait(timeout=2)
    thread.join()


def test_unused_locks_are_dropped():
    recent = RecentEpics()

    with recent.lock("FX1"):
        assert "fx1" in recent._locks

    assert recent._locks == {}


# ---------------------------------------------------------
# Unconfirmed Epic stays "pending" so it is not duplicated
# ---------------------------------------------------------

def test_unconfirmed_epic_blocks_a_second_create():
    recent = RecentEpics()

    first = route_to_epic(
        TimeoutJira([]), "SSUP-1", "FX1", "manual-review",
        recent=recent, sleep=lambda seconds: None,
    )
    assert first.outcome == NEEDS_REVIEW
    assert recent.is_pending("FX1")

    # Search still empty (slow index): do not create another Epic
    jira = SlowIndexJira()
    second = route_to_epic(jira, "SSUP-2", "FX1", "manual-review", recent=recent)

    assert second.outcome == NEEDS_REVIEW
    assert jira.created == 0
    assert jira.calls == [("add_label", "SSUP-2", "manual-review")]


def test_pending_epic_linked_once_search_shows_it():
    recent = RecentEpics()
    recent.mark_pending("FX1", "SSUP-1")

    jira = FakeJira(["SSUP-100"])
    result = route_to_epic(jira, "SSUP-2", "FX1", "manual-review", recent=recent)

    assert result.outcome == LINKED_EXISTING
    assert result.epic_key == "SSUP-100"
    assert not recent.is_pending("FX1")
    assert recent.get("FX1") == "SSUP-100"


def test_pending_expires_after_hold():
    now = [0.0]
    recent = RecentEpics(ttl_seconds=60, pending_hold_seconds=3600, clock=lambda: now[0])
    recent.mark_pending("FX1", "SSUP-1")

    # The short created-Epic TTL does not apply to pending entries
    now[0] = 61.0
    assert recent.is_pending("FX1")

    now[0] = 3601.0
    assert not recent.is_pending("FX1")


# ---------------------------------------------------------
# Shipment IDs are case-insensitive
# ---------------------------------------------------------

def test_recent_epics_ignore_case():
    jira = SlowIndexJira()
    recent = RecentEpics()

    first = route_to_epic(jira, "SSUP-1", "FX1", "manual-review", recent=recent)
    second = route_to_epic(jira, "SSUP-2", "fx1", "manual-review", recent=recent)

    assert second.outcome == LINKED_EXISTING
    assert second.epic_key == first.epic_key
    assert jira.created == 1


def test_lock_shared_across_case():
    import threading

    recent = RecentEpics()
    acquired = threading.Event()

    def other_case():
        with recent.lock("fx1"):
            acquired.set()

    with recent.lock("FX1"):
        thread = threading.Thread(target=other_case)
        thread.start()
        assert not acquired.wait(timeout=0.2)

    assert acquired.wait(timeout=2)
    thread.join()


# ---------------------------------------------------------
# Tickets flagged while an Epic was pending get routed later
# ---------------------------------------------------------

def test_first_unconfirmed_epic_asks_for_background_check():
    recent = RecentEpics()
    no_wait = lambda seconds: None

    first = route_to_epic(
        TimeoutJira([]), "SSUP-1", "FX1", "manual-review",
        recent=recent, sleep=no_wait,
    )
    second = route_to_epic(
        SlowIndexJira(), "SSUP-2", "FX1", "manual-review", recent=recent,
    )

    assert first.epic_pending
    assert not second.epic_pending


def test_waiting_tickets_routed_when_next_request_finds_epic():
    recent = RecentEpics()
    recent.mark_pending("FX1", "SSUP-1")
    recent.mark_pending("FX1", "SSUP-2")

    jira = FakeJira(["SSUP-100"])
    route_to_epic(jira, "SSUP-3", "FX1", "manual-review", recent=recent)

    assert jira.calls == [
        ("set_parent", "SSUP-1", "SSUP-100"),
        ("remove_label", "SSUP-1", "manual-review"),
        ("set_parent", "SSUP-2", "SSUP-100"),
        ("remove_label", "SSUP-2", "manual-review"),
        ("set_parent", "SSUP-3", "SSUP-100"),
    ]


def test_background_check_routes_waiting_tickets():
    from shipping_support.jira.epic_routing import confirm_pending_epic

    recent = RecentEpics()
    recent.mark_pending("FX1", "SSUP-1")
    jira = FakeJira([])

    def sleep(seconds):
        # The Epic shows up in search on the second check
        if len(sleeps) == 1:
            jira.epics = ["SSUP-100"]
        sleeps.append(seconds)

    sleeps = []
    confirm_pending_epic(jira, "FX1", "manual-review", recent, sleep=sleep)

    assert jira.calls == [
        ("set_parent", "SSUP-1", "SSUP-100"),
        ("remove_label", "SSUP-1", "manual-review"),
    ]
    assert recent.get("FX1") == "SSUP-100"


def test_background_check_stops_when_resolved_elsewhere():
    from shipping_support.jira.epic_routing import confirm_pending_epic

    recent = RecentEpics()
    recent.add("FX1", "SSUP-100")
    jira = FakeJira(["SSUP-100"])

    confirm_pending_epic(jira, "FX1", "manual-review", recent, sleep=lambda s: None)

    assert jira.calls == []


def test_failed_review_label_raises_review_label_error():
    import pytest

    from shipping_support.jira.epic_routing import ReviewLabelError

    class LabelFails(FakeJira):
        def add_label(self, issue_key, label):
            raise RuntimeError("403")

    with pytest.raises(ReviewLabelError):
        route_to_epic(LabelFails(["SSUP-7", "SSUP-9"]), "SSUP-1", "FX1", "manual-review")
