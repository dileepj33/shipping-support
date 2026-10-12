from http.client import RemoteDisconnected
from types import SimpleNamespace

import pytest
import requests
from urllib3.exceptions import (
    MaxRetryError,
    NameResolutionError,
    NewConnectionError,
    ProtocolError,
)

from shipping_support.jira.client import (
    MAX_SEARCH_PAGES,
    CircuitBreaker,
    JiraClient,
    JiraError,
    JiraOutcomeUnknownError,
    JiraUnavailableError,
    _field_text,
    _jql_string,
    _support_description,
    shipment_label,
)


def make_client(field=None):
    return JiraClient(
        "https://x.atlassian.net", "a@b.c", "t", "SSUP",
        shipment_id_field=field,
    )


def make_request(**overrides):
    values = dict(
        shipment_id="FX1",
        is_new_shipment=False,
        request_details="Line one\nLine two\r\n\nLine four",
        ticket_type="Pickup Issue",
        requested_date=None,
        requested_time=None,
        origin=None,
        destination=None,
        package_info=None,
        file_links_notes=None,
        requester_id="U1",
        requester_name="someone",
        request_id="a1b2c3d4e5f6",
    )
    values.update(overrides)
    return SimpleNamespace(**values)


class FakeSession:
    """Stands in for requests.Session; replies or raises in order."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(
            ok=True, status_code=200, text="", content=b"{}",
            json=lambda: outcome,
        )


def client_with(*outcomes, field=None):
    client = make_client(field)
    client.session = FakeSession(*outcomes)
    return client


# ---------------------------------------------------------
# Description keeps line breaks (valid ADF)
# ---------------------------------------------------------

def _text_nodes(node):
    if node.get("type") == "text":
        yield node
    for child in node.get("content", []):
        yield from _text_nodes(child)


def test_description_keeps_line_breaks():
    doc = _support_description(make_request())
    details = doc["content"][1]["content"]

    assert details == [
        {"type": "text", "text": "Line one"},
        {"type": "hardBreak"},
        {"type": "text", "text": "Line two"},
        {"type": "hardBreak"},
        {"type": "hardBreak"},
        {"type": "text", "text": "Line four"},
    ]


def test_description_has_no_newlines_or_empty_text():
    doc = _support_description(make_request(
        package_info="2 boxes\n10 kg",
        file_links_notes="\nlink\n",
    ))

    for node in _text_nodes(doc):
        assert node["text"]
        assert "\n" not in node["text"] and "\r" not in node["text"]


def test_description_has_request_id():
    doc = _support_description(make_request())
    texts = [node["text"] for node in _text_nodes(doc)]

    assert "Request ID: a1b2c3d4e5f6" in texts


# ---------------------------------------------------------
# Failures: unknown outcome vs. never reached Jira
# ---------------------------------------------------------

def _connection_error(reason):
    return requests.ConnectionError(
        MaxRetryError(pool=None, url="/rest/api/3/issue", reason=reason)
    )


@pytest.mark.parametrize("error", [
    requests.ReadTimeout("slow"),
    requests.ConnectionError(
        ProtocolError("Connection aborted.", RemoteDisconnected("closed"))
    ),
    requests.exceptions.ChunkedEncodingError("broken body"),
])
def test_sent_but_unanswered_is_outcome_unknown(error):
    client = client_with(error)

    with pytest.raises(JiraOutcomeUnknownError):
        client._create_issue({})


@pytest.mark.parametrize("error", [
    requests.ConnectTimeout("no route"),
    requests.exceptions.SSLError("bad certificate"),
    _connection_error(NewConnectionError(None, "refused")),
    _connection_error(NameResolutionError("x.atlassian.net", None, "dns")),
    requests.exceptions.MissingSchema("no https://"),
])
def test_never_reached_jira_is_plain_failure(error):
    client = client_with(error)

    with pytest.raises(requests.RequestException) as raised:
        client._create_issue({})

    assert not isinstance(raised.value, JiraOutcomeUnknownError)


def test_session_reused_with_auth_and_headers():
    client = make_client()

    assert client.session.auth == ("a@b.c", "t")
    assert client.session.headers["Accept"] == "application/json"


# ---------------------------------------------------------
# Search pages through all results
# ---------------------------------------------------------

def _epic(key, summary):
    return {"key": key, "fields": {"summary": summary}}


def test_find_epics_reads_every_page():
    client = client_with(
        {"issues": [_epic("SSUP-1", "FX12 (A - B)")],
         "nextPageToken": "p2", "isLast": False},
        {"issues": [_epic("SSUP-2", "FX1 (A - B)")], "isLast": True},
    )

    assert client.find_epics("FX1") == ["SSUP-2"]

    second_body = client.session.calls[1][2]["json"]
    assert second_body["nextPageToken"] == "p2"


def test_search_continues_when_is_last_missing():
    client = client_with(
        {"issues": [], "nextPageToken": "p2"},
        {"issues": [_epic("SSUP-2", "FX1")]},
    )

    assert client.find_epics("FX1") == ["SSUP-2"]


def test_search_too_broad_fails_instead_of_missing_matches():
    page = {"issues": [], "nextPageToken": "next", "isLast": False}
    client = client_with(*[page] * MAX_SEARCH_PAGES)

    with pytest.raises(JiraError):
        client.find_epics("1001")


# ---------------------------------------------------------
# Finding a ticket by request ID
# ---------------------------------------------------------

def _ticket(key, request_id):
    return {
        "key": key,
        "fields": {"description": _support_description(
            make_request(request_id=request_id)
        )},
    }


def test_find_ticket_by_request_id():
    client = client_with({"issues": [
        _ticket("SSUP-5", "other1234567"),
        _ticket("SSUP-6", "a1b2c3d4e5f6"),
    ]})

    assert client.find_ticket("a1b2c3d4e5f6") == "SSUP-6"

    jql = client.session.calls[0][2]["json"]["jql"]
    assert 'labels = "slack-intake"' in jql
    assert "a1b2c3d4e5f6" in jql


def test_find_ticket_not_found():
    client = client_with({"issues": [_ticket("SSUP-5", "other1234567")]})

    assert client.find_ticket("a1b2c3d4e5f6") is None


# ---------------------------------------------------------
# Field values of any type
# ---------------------------------------------------------

def test_field_text_handles_any_field_type():
    assert _field_text(" FX1 ") == "fx1"
    assert _field_text({"value": "FX1", "id": "1"}) == "fx1"
    assert _field_text(1001) == "1001"
    assert _field_text(None) == ""


def test_option_field_does_not_break_matching():
    client = make_client("customfield_10050")

    assert client._epic_matches({"customfield_10050": {"value": "FX1"}}, "fx1")
    assert not client._epic_matches({"customfield_10050": 5}, "FX1")



# ---------------------------------------------------------
# Gateway errors and unreadable replies are "outcome unknown"
# ---------------------------------------------------------

class RawResponse:
    def __init__(self, status_code, content=b"{}", data=None):
        self.status_code = status_code
        self.ok = status_code < 400
        self.content = content
        self.text = content.decode()
        self._data = data

    def json(self):
        if self._data is None:
            raise ValueError("not JSON")
        return self._data


class RawSession:
    def __init__(self, response):
        self.response = response

    def request(self, method, url, **kwargs):
        return self.response


def client_replying(response):
    client = make_client()
    client.session = RawSession(response)
    return client


@pytest.mark.parametrize("status", [502, 503, 504])
def test_gateway_error_is_outcome_unknown(status):
    client = client_replying(RawResponse(status, b"Gateway Timeout"))

    with pytest.raises(JiraOutcomeUnknownError):
        client._create_issue({})


def test_client_error_is_definite_failure():
    client = client_replying(RawResponse(400, b'{"errors": {}}'))

    with pytest.raises(JiraError) as raised:
        client._create_issue({})

    assert not isinstance(raised.value, JiraOutcomeUnknownError)


def test_success_that_is_not_json_is_outcome_unknown():
    client = client_replying(RawResponse(201, b"<html>proxy</html>"))

    with pytest.raises(JiraOutcomeUnknownError):
        client._create_issue({})


def test_created_without_key_is_outcome_unknown():
    client = client_replying(RawResponse(201, b"{}", data={}))

    with pytest.raises(JiraOutcomeUnknownError):
        client._create_issue({})


def test_created_issue_key_returned():
    client = client_replying(RawResponse(201, b"{}", data={"key": "SSUP-9"}))

    assert client._create_issue({}) == "SSUP-9"


# ---------------------------------------------------------
# Circuit breaker: fail fast while Jira is down
# ---------------------------------------------------------



class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def broken_client(clock, outcomes):
    client = client_with(*outcomes)
    client.breaker = CircuitBreaker(failures_to_open=3, open_seconds=60, clock=clock)
    return client


def test_fails_fast_after_repeated_failures():
    clock = Clock()
    client = broken_client(clock, [requests.ReadTimeout("slow")] * 3)

    for _ in range(3):
        with pytest.raises(JiraOutcomeUnknownError):
            client._create_issue({})

    # Not sent at all now: no fake reply left, yet no IndexError
    with pytest.raises(JiraUnavailableError):
        client._create_issue({})
    assert len(client.session.calls) == 3


def test_unavailable_is_a_definite_failure():
    assert not issubclass(JiraUnavailableError, JiraOutcomeUnknownError)


def test_trial_request_after_wait_closes_breaker():
    clock = Clock()
    client = broken_client(
        clock, [requests.ReadTimeout("slow")] * 3 + [{"key": "SSUP-1"}, {"key": "SSUP-2"}],
    )
    for _ in range(3):
        with pytest.raises(JiraOutcomeUnknownError):
            client._create_issue({})

    clock.now = 61.0
    assert client._create_issue({}) == "SSUP-1"
    assert client._create_issue({}) == "SSUP-2"


def test_failed_trial_waits_again():
    clock = Clock()
    client = broken_client(clock, [requests.ReadTimeout("slow")] * 4)
    for _ in range(3):
        with pytest.raises(JiraOutcomeUnknownError):
            client._create_issue({})

    clock.now = 61.0
    with pytest.raises(JiraOutcomeUnknownError):
        client._create_issue({})

    clock.now = 100.0
    with pytest.raises(JiraUnavailableError):
        client._create_issue({})


def test_only_one_trial_at_a_time():
    clock = Clock()
    breaker = CircuitBreaker(failures_to_open=1, open_seconds=60, clock=clock)
    breaker.record_failure()

    clock.now = 61.0
    breaker.before_request("POST", "/x")  # the trial

    with pytest.raises(JiraUnavailableError):
        breaker.before_request("POST", "/x")


def test_client_errors_do_not_open_breaker():
    clock = Clock()
    client = client_replying(RawResponse(400, b'{"errors": {}}'))
    client.breaker = CircuitBreaker(failures_to_open=3, open_seconds=60, clock=clock)

    for _ in range(5):
        with pytest.raises(JiraError) as raised:
            client._create_issue({})
        assert not isinstance(raised.value, JiraUnavailableError)


def test_server_errors_open_breaker():
    clock = Clock()
    client = client_replying(RawResponse(500, b"oops"))
    client.breaker = CircuitBreaker(failures_to_open=3, open_seconds=60, clock=clock)

    for _ in range(3):
        with pytest.raises(JiraError):
            client._create_issue({})

    with pytest.raises(JiraUnavailableError):
        client._create_issue({})


# ---------------------------------------------------------
# Exact shipment label on Epics
# ---------------------------------------------------------



def test_shipment_label_is_lowercase():
    assert shipment_label("FX123") == "shipment-fx123"
    assert shipment_label("fx123") == shipment_label("FX123")
    assert shipment_label("IT-1.a_b") == "shipment-it-1.a_b"


def test_jql_string_escapes_quotes_and_backslashes():
    assert _jql_string("SSUP") == '"SSUP"'
    backslash, quote = "\\", '"'
    value = f"a{quote}b{backslash}c"

    assert _jql_string(value) == (
        f"{quote}a{backslash}{quote}b{backslash}{backslash}c{quote}"
    )


def test_create_epic_sends_shipment_label():
    client = client_with({"key": "SSUP-100"})

    assert client.create_epic("FX123", "A", "B") == "SSUP-100"

    fields = client.session.calls[0][2]["json"]["fields"]
    assert fields["labels"] == ["shipment-fx123"]


def test_find_epics_jql_uses_label_or_text_search():
    client = client_with({"issues": [], "isLast": True})
    client.find_epics("IT-1")

    body = client.session.calls[0][2]["json"]
    assert body["jql"] == (
        'project = "SSUP" AND issuetype = Epic '
        'AND (labels = "shipment-it-1" OR summary ~ "\\"IT-1\\"")'
    )
    assert "labels" in body["fields"]


def test_find_epics_jql_with_shipment_id_field():
    client = client_with({"issues": [], "isLast": True}, field="customfield_10050")
    client.find_epics("FX1")

    jql = client.session.calls[0][2]["json"]["jql"]
    assert jql.endswith('AND (labels = "shipment-fx1" OR cf[10050] ~ "\\"FX1\\"")')


def test_labelled_epic_matches_whatever_its_summary():
    # A stop-word ID like IT-1: text search may miss it, the label does not
    client = client_with({"issues": [
        {"key": "SSUP-100", "fields": {"summary": "Shipment epic", "labels": ["shipment-it-1"]}},
        {"key": "SSUP-101", "fields": {"summary": "Other", "labels": ["shipment-it-12"]}},
    ], "isLast": True})

    assert client.find_epics("it-1") == ["SSUP-100"]


def test_unlabelled_old_epic_still_matches_by_summary():
    client = client_with({"issues": [
        {"key": "SSUP-7", "fields": {"summary": "FX1 (A - B)"}},
    ], "isLast": True})

    assert client.find_epics("FX1") == ["SSUP-7"]
