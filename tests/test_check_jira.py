"""scripts/check_jira.py: the Epic labels check, with fake Jira metadata."""

import importlib.util
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check_jira.py"


@pytest.fixture
def script():
    spec = importlib.util.spec_from_file_location("check_jira", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # checks only run under __main__
    return module


class FakeJira:
    def __init__(self, issue_types, fields_by_type):
        self.issue_types = issue_types
        self.fields_by_type = fields_by_type
        self.methods = []

    def get(self, path, params=None):
        self.methods.append("GET")
        start = (params or {}).get("startAt", 0)

        if path.endswith("/issuetypes"):
            entries, key = self.issue_types, "issueTypes"
        else:
            entries, key = self.fields_by_type[path.rsplit("/", 1)[1]], "fields"

        # One entry per page, to exercise paging
        return {key: entries[start:start + 1], "total": len(entries)}


def test_labels_on_epic_screen_passes(script):
    script.jira = FakeJira(
        [{"id": "1", "name": "Task"}, {"id": "2", "name": "Epic"}],
        {"2": [{"fieldId": "summary"}, {"fieldId": "issuetype"}, {"fieldId": "labels"}]},
    )

    assert "Labels field is on the Epic create screen" in script.epic_labels()
    assert set(script.jira.methods) == {"GET"}  # read-only


def test_missing_labels_on_epic_screen_fails(script):
    script.jira = FakeJira(
        [{"id": "2", "name": "Epic"}],
        {"2": [{"fieldId": "summary"}]},
    )

    with pytest.raises(Exception, match="Labels field is not on the Epic create screen"):
        script.epic_labels()


def test_no_epic_type_fails(script):
    script.jira = FakeJira([{"id": "1", "name": "Task"}], {})

    with pytest.raises(Exception, match="cannot create Epics"):
        script.epic_labels()
