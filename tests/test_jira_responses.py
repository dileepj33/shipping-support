"""Malformed Jira replies, connection pool, and the lock port default."""

import pytest
from requests.adapters import HTTPAdapter

from shipping_support import config
from shipping_support.jira.client import POOL_SIZE, JiraClient, JiraError

from test_jira_client import RawResponse, client_replying


@pytest.mark.parametrize("response", [
    RawResponse(200, b""),                                  # empty body
    RawResponse(200, b"[]", data=[]),                       # not an object
    RawResponse(200, b"{}", data={"issues": "nope"}),       # issues not a list
])
def test_malformed_search_reply_is_a_jira_error(response):
    client = client_replying(response)

    with pytest.raises(JiraError):
        client.find_epics("FX1")


def test_search_skips_entries_without_key():
    client = client_replying(RawResponse(200, b"{}", data={
        "issues": [None, {"fields": {}}, {"key": "SSUP-1", "fields": {"summary": "FX1"}}],
        "isLast": True,
    }))

    assert client.find_epics("FX1") == ["SSUP-1"]


def test_connection_pool_fits_workers_and_never_retries():
    client = JiraClient("https://x.atlassian.net", "a@b.c", "t", "SSUP")

    for prefix in ("https://", "http://"):
        adapter = client.session.get_adapter(f"{prefix}x.atlassian.net/")
        assert isinstance(adapter, HTTPAdapter)
        assert adapter._pool_maxsize == POOL_SIZE >= 16
        # No automatic retries: a retried create could duplicate an issue
        assert adapter.max_retries.total == 0


def test_lock_port_default_is_outside_ephemeral_ranges():
    # Linux hands out 32768-60999 and Windows 49152-65535 by default
    assert config.SINGLE_INSTANCE_PORT == 29517
    assert 1024 < config.SINGLE_INSTANCE_PORT < 32768
