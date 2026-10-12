import threading
import time

import requests
from requests.adapters import HTTPAdapter
from urllib3.exceptions import ConnectTimeoutError, MaxRetryError


# ---------------------------------------------------------
# Jira REST client
# ---------------------------------------------------------

class JiraError(Exception):
    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


class JiraUnavailableError(JiraError):
    """
    Jira failed several times in a row, so the request was not sent
    at all (nothing was created). Try again in a minute or two.
    """


class JiraOutcomeUnknownError(JiraError):
    """
    The request reached Jira but no usable answer came back (timeout,
    dropped connection, gateway error, unreadable reply), so Jira may
    or may not have done the work (e.g. created the issue).
    """


# A gateway in front of Jira gave up waiting; Jira itself may still
# have processed the request
GATEWAY_ERRORS = {502, 503, 504}


# (connect, read) seconds
TIMEOUT = (5, 30)

# Search pages of 100; more than this means the search is too broad
# to trust, so it fails instead of silently missing matches
MAX_SEARCH_PAGES = 20

# Open connections kept for reuse (Jira worker threads plus
# background follow-ups)
POOL_SIZE = 32

# Label that marks the Epic for one Shipment ID, e.g. shipment-fx123.
# Found with an exact JQL match, unlike text search.
SHIPMENT_LABEL_PREFIX = "shipment-"


class CircuitBreaker:
    """
    Stops calling Jira for a while after it fails several times in a
    row (timeouts, dropped connections, 5xx). During a Jira outage,
    requests then fail at once instead of each waiting on timeouts,
    so submissions do not pile up behind each other.

    After `open_seconds`, one request is let through as a trial: if it
    works Jira is used normally again, if not it waits again.
    """

    def __init__(self, failures_to_open=3, open_seconds=60, clock=time.monotonic):
        self.failures_to_open = failures_to_open
        self.open_seconds = open_seconds
        self.clock = clock
        self._lock = threading.Lock()
        self._failures = 0
        self._open_until = 0.0
        self._trial_running = False

    def before_request(self, method, path):
        with self._lock:
            if self._failures < self.failures_to_open:
                return

            if self.clock() < self._open_until or self._trial_running:
                raise JiraUnavailableError(
                    f"Jira {method} {path} not sent: Jira failed "
                    f"{self._failures} times in a row, waiting before "
                    "trying again"
                )

            # Waited long enough: let this one request test Jira
            self._trial_running = True

    def record_success(self):
        with self._lock:
            self._failures = 0
            self._trial_running = False

    def record_failure(self):
        with self._lock:
            self._failures += 1
            self._trial_running = False
            if self._failures >= self.failures_to_open:
                self._open_until = self.clock() + self.open_seconds


class JiraClient:
    """
    Small wrapper around the Jira Cloud REST API (v3) for the
    shipping support flow.
    """

    def __init__(
        self,
        base_url,
        email,
        api_token,
        project_key,
        issue_type="Task",
        shipment_id_field=None,
        intake_label="slack-intake",
    ):
        self.base_url = base_url.rstrip("/")
        self.project_key = project_key
        self.issue_type = issue_type
        self.shipment_id_field = shipment_id_field
        self.intake_label = intake_label

        self.breaker = CircuitBreaker()

        # One session reuses connections across calls (thread-safe
        # for this use: nothing is changed per request). The pool fits
        # the Jira worker threads plus background follow-ups. No
        # automatic retries: retrying a create could duplicate issues.
        self.session = requests.Session()
        adapter = HTTPAdapter(
            pool_connections=4, pool_maxsize=POOL_SIZE, max_retries=0
        )
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self.session.auth = (email, api_token)
        self.session.headers.update({
            "Accept": "application/json",
            "Content-Type": "application/json",
        })

    @classmethod
    def from_config(cls):
        from shipping_support import config

        config.require(*config.JIRA_VARIABLES)

        return cls(
            base_url=config.JIRA_URL,
            email=config.JIRA_EMAIL,
            api_token=config.JIRA_API_TOKEN,
            project_key=config.JIRA_PROJECT_KEY,
            issue_type=config.JIRA_ISSUE_TYPE,
            shipment_id_field=config.JIRA_SHIPMENT_ID_FIELD,
            intake_label=config.JIRA_INTAKE_LABEL,
        )

    def get(self, path, params=None):
        """Read-only GET of any Jira REST path (used by the check script)."""

        return self._request("GET", path, params=params)

    def browse_url(self, issue_key):
        return f"{self.base_url}/browse/{issue_key}"

    # -----------------------------------------------------
    # Support ticket
    # -----------------------------------------------------

    def create_support_ticket(self, shipping_request):
        """
        Create the support ticket and return its issue key.
        The summary starts with the Shipment ID.
        """

        r = shipping_request
        topic = r.ticket_type or "Shipping support"

        labels = [self.intake_label]
        if r.is_new_shipment:
            labels.append("new-shipment")

        fields = {
            "project": {"key": self.project_key},
            "issuetype": {"name": self.issue_type},
            "summary": f"{r.shipment_id} - {topic}",
            "description": _support_description(r),
            "labels": labels,
        }

        if self.shipment_id_field:
            fields[self.shipment_id_field] = r.shipment_id

        return self._create_issue(fields)

    # -----------------------------------------------------
    # Epics
    # -----------------------------------------------------

    def find_epics(self, shipment_id):
        """
        Keys of Epics in the project for this exact Shipment ID.

        Epics created by this app carry the shipment label, found
        exactly. Older Epics (and ones made by hand) have no label, so
        the text search on the Shipment ID field (if configured) or
        summary is kept as well.
        """

        phrase = _jql_phrase(shipment_id)

        if self.shipment_id_field:
            field_ref = _jql_field_ref(self.shipment_id_field)
            text_condition = f"{field_ref} ~ {phrase}"
        else:
            text_condition = f"summary ~ {phrase}"

        label = _jql_string(shipment_label(shipment_id))
        jql = (
            f"project = {_jql_string(self.project_key)} "
            f"AND issuetype = Epic "
            f"AND (labels = {label} OR {text_condition})"
        )

        fields = ["summary", "labels"]
        if self.shipment_id_field:
            fields.append(self.shipment_id_field)

        issues = self._search(jql, fields)

        # Text search is fuzzy, so keep only exact matches
        return [
            issue["key"]
            for issue in issues
            if self._epic_matches(issue.get("fields") or {}, shipment_id)
        ]

    def find_ticket(self, request_id):
        """
        Key of the support ticket created for this form submission,
        or None. Used when Jira did not confirm the create.
        """

        jql = (
            f"project = {_jql_string(self.project_key)} "
            f"AND labels = {_jql_string(self.intake_label)} "
            f"AND text ~ {_jql_phrase(request_id)}"
        )
        marker = f"{REQUEST_ID_LABEL}: {request_id}"

        for issue in self._search(jql, ["description"]):
            if marker in _adf_text(issue["fields"].get("description")):
                return issue["key"]

        return None

    def create_epic(self, shipment_id, origin=None, destination=None):
        fields = {
            "project": {"key": self.project_key},
            "issuetype": {"name": "Epic"},
            "summary": epic_summary(shipment_id, origin, destination),
            "labels": [shipment_label(shipment_id)],
        }

        if self.shipment_id_field:
            fields[self.shipment_id_field] = shipment_id

        return self._create_issue(fields)

    def set_parent(self, issue_key, parent_key):
        self._update(
            issue_key,
            {"fields": {"parent": {"key": parent_key}}},
        )

    def add_label(self, issue_key, label):
        self._update(
            issue_key,
            {"update": {"labels": [{"add": label}]}},
        )

    def remove_label(self, issue_key, label):
        self._update(
            issue_key,
            {"update": {"labels": [{"remove": label}]}},
        )

    def _epic_matches(self, fields, shipment_id):
        """Exact match, ignoring case (Shipment IDs are case-insensitive)."""

        wanted = shipment_id.casefold()

        labels = fields.get("labels") or []
        if isinstance(labels, list) and shipment_label(shipment_id) in (
            _field_text(label) for label in labels
        ):
            return True

        if self.shipment_id_field:
            return _field_text(fields.get(self.shipment_id_field)) == wanted

        summary = _field_text(fields.get("summary"))
        return summary == wanted or summary.startswith(f"{wanted} ")

    # -----------------------------------------------------
    # HTTP
    # -----------------------------------------------------

    def _request(self, method, path, **kwargs):
        self.breaker.before_request(method, path)

        try:
            result = self._send(method, path, **kwargs)
        except (requests.RequestException, JiraError) as error:
            if _jira_unreachable(error):
                self.breaker.record_failure()
            else:
                # Jira answered (e.g. 400), so it is up
                self.breaker.record_success()
            raise
        except Exception:
            # Unexpected; never leave a trial request marked as running
            self.breaker.record_failure()
            raise

        self.breaker.record_success()
        return result

    def _send(self, method, path, **kwargs):
        try:
            response = self.session.request(
                method,
                f"{self.base_url}{path}",
                timeout=TIMEOUT,
                **kwargs,
            )
        except requests.RequestException as error:
            if not _outcome_unknown(error):
                raise

            # Sent, but no answer: the outcome is unknown
            raise JiraOutcomeUnknownError(
                f"Jira {method} {path} did not answer: {error}"
            ) from error

        if not response.ok:
            error_class = (
                JiraOutcomeUnknownError
                if response.status_code in GATEWAY_ERRORS
                else JiraError
            )
            raise error_class(
                f"Jira {method} {path} failed.\n"
                f"Status: {response.status_code}\n"
                f"Response: {response.text}",
                status_code=response.status_code,
            )

        if not response.content:
            return None

        try:
            return response.json()
        except ValueError as error:
            # e.g. an HTML page from a proxy: the request went through,
            # but what Jira did cannot be read
            raise JiraOutcomeUnknownError(
                f"Jira {method} {path} returned a reply that is not JSON "
                f"(status {response.status_code})"
            ) from error

    def _create_issue(self, fields):
        result = self._request(
            "POST", "/rest/api/3/issue", json={"fields": fields}
        )

        key = (result or {}).get("key")
        if not key:
            raise JiraOutcomeUnknownError(
                f"Jira created an issue but returned no key: {result}"
            )
        return key

    def _update(self, issue_key, body):
        self._request("PUT", f"/rest/api/3/issue/{issue_key}", json=body)

    def _search(self, jql, fields):
        body = {"jql": jql, "fields": fields, "maxResults": 100}
        issues = []

        for _ in range(MAX_SEARCH_PAGES):
            result = self._request("POST", "/rest/api/3/search/jql", json=body)

            page = result.get("issues", []) if isinstance(result, dict) else None
            if not isinstance(page, list):
                raise JiraError(
                    f"Jira search returned an unexpected reply: {result!r:.200}"
                )
            issues += [issue for issue in page if isinstance(issue, dict) and "key" in issue]

            token = result.get("nextPageToken")
            if result.get("isLast") or not token:
                return issues

            body = {**body, "nextPageToken": token}

        raise JiraError(
            f"Jira search matched more than "
            f"{MAX_SEARCH_PAGES * 100} issues: {jql}"
        )


# ---------------------------------------------------------
# Helpers
# ---------------------------------------------------------

# Jira rejects summaries longer than this
MAX_SUMMARY_LENGTH = 255

# Ticket description line that identifies one form submission
REQUEST_ID_LABEL = "Request ID"


def _outcome_unknown(error):
    """
    True when the request may have reached Jira but no answer came
    back (read timeout, dropped connection, broken response). False
    when it failed before Jira could see it (could not connect, DNS,
    TLS, proxy, bad URL), so it is safe to report as a failure.
    """

    if isinstance(error, (
        requests.ConnectTimeout,
        requests.exceptions.SSLError,
        requests.exceptions.ProxyError,
    )):
        return False

    if isinstance(error, requests.ConnectionError):
        cause = error.args[0] if error.args else None
        # NewConnectionError and NameResolutionError are subclasses
        could_not_connect = (
            isinstance(cause, MaxRetryError)
            and isinstance(cause.reason, ConnectTimeoutError)
        )
        return not could_not_connect

    return isinstance(error, (
        requests.ReadTimeout,
        requests.exceptions.ChunkedEncodingError,
    ))


def _jira_unreachable(error):
    """True for failures that suggest Jira is down, not a bad request."""

    if isinstance(error, (requests.RequestException, JiraOutcomeUnknownError)):
        return True
    return (error.status_code or 0) >= 500


def _field_text(value):
    """
    Field value as case-folded text. Handles option fields
    ({"value": ...}) and numbers, so a misconfigured field type
    does not break Epic matching.
    """

    if isinstance(value, dict):
        value = value.get("value")
    if value is None:
        return ""
    return str(value).strip().casefold()


def _adf_text(node):
    """All text in an Atlassian Document Format node."""

    if not isinstance(node, dict):
        return ""
    if node.get("type") == "text":
        return node.get("text", "")
    return "\n".join(_adf_text(child) for child in node.get("content", []))


def epic_summary(shipment_id, origin=None, destination=None):
    """
    SVR8005 (Hyderabad - Delhi)

    Falls back to just the Shipment ID when origin or
    destination was not given. Cut to Jira's summary limit;
    the Shipment ID prefix is always kept.
    """

    origin = (origin or "").strip()
    destination = (destination or "").strip()

    if origin and destination:
        summary = f"{shipment_id} ({origin} - {destination})"
    elif origin:
        summary = f"{shipment_id} (from {origin})"
    elif destination:
        summary = f"{shipment_id} (to {destination})"
    else:
        summary = shipment_id

    if len(summary) > MAX_SUMMARY_LENGTH:
        summary = summary[:MAX_SUMMARY_LENGTH - 3] + "..."

    return summary


def shipment_label(shipment_id):
    """
    Label for a Shipment ID's Epic, e.g. FX123 -> shipment-fx123.
    Lowercase because Shipment IDs are case-insensitive. Validated IDs
    only contain letters, digits, '.', '_' and '-', all valid in labels.
    """

    return f"{SHIPMENT_LABEL_PREFIX}{shipment_id.casefold()}"


def _jql_string(value):
    """Quoted JQL string value, e.g. SSUP -> "SSUP"."""

    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _jql_phrase(value):
    """Quoted exact-phrase search term, e.g. "\\"FX123\\""."""

    return _jql_string(f'"{value}"')


def _jql_field_ref(field_id):
    """customfield_10050 -> cf[10050]"""

    if field_id.startswith("customfield_"):
        return f"cf[{field_id.removeprefix('customfield_')}]"
    return field_id


def _support_description(r):
    """Ticket description in Atlassian Document Format."""

    def paragraph(text):
        # Keep the requester's line breaks; ADF text nodes cannot
        # contain newlines or be empty
        content = []
        for i, line in enumerate(text.splitlines() or [""]):
            if i:
                content.append({"type": "hardBreak"})
            if line:
                content.append({"type": "text", "text": line})

        return {"type": "paragraph", "content": content}

    def heading(text):
        return {
            "type": "heading",
            "attrs": {"level": 3},
            "content": [{"type": "text", "text": text}],
        }

    shipment_line = r.shipment_id
    if r.is_new_shipment:
        shipment_line += " (placeholder - new shipment, no ID yet)"

    details = [
        ("Shipment ID", shipment_line),
        ("Ticket Type", r.ticket_type),
        ("Requested Date", r.requested_date),
        ("Requested Time", r.requested_time),
        ("Origin", r.origin),
        ("Destination", r.destination),
        ("Requested By", r.requester_name or r.requester_id),
        (REQUEST_ID_LABEL, r.request_id),
    ]

    content = [heading("Request Details"), paragraph(r.request_details)]

    content.append(heading("Shipment"))
    content.append({
        "type": "bulletList",
        "content": [
            {
                "type": "listItem",
                "content": [paragraph(f"{label}: {value or 'Not provided'}")],
            }
            for label, value in details
        ],
    })

    if r.package_info:
        content += [heading("Package / Freight Info"), paragraph(r.package_info)]

    if r.file_links_notes:
        content += [heading("File Links / Notes"), paragraph(r.file_links_notes)]

    content.append(paragraph("Submitted from the Slack shipping support form."))

    return {"type": "doc", "version": 1, "content": content}
