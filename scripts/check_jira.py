"""
Check that the Jira settings in .env work, without creating anything.

- credentials are valid
- the project exists and has the configured issue type and Epic
- the Shipment ID custom field exists (if configured)
- Epics can be created with labels (the app labels each Epic with
  its Shipment ID, e.g. shipment-fx123)
- the Epic search runs (this also checks its JQL is valid)

Run with: uv run python scripts/check_jira.py [SHIPMENT_ID]
"""

import sys

from shipping_support import config
from shipping_support.jira.client import JiraClient


jira = JiraClient.from_config()


def check(label, func):
    try:
        result = func()
        print(f"OK    {label}" + (f": {result}" if result else ""))
        return True
    except Exception as error:
        print(f"FAIL  {label}\n      {error}")
        return False


def current_user():
    return jira.get("/rest/api/3/myself")["displayName"]


def issue_types():
    project = jira.get(f"/rest/api/3/project/{config.JIRA_PROJECT_KEY}")
    names = {t["name"] for t in project.get("issueTypes", [])}

    for needed in (config.JIRA_ISSUE_TYPE, "Epic"):
        if needed not in names:
            raise Exception(
                f"issue type '{needed}' not in project "
                f"(has: {', '.join(sorted(names))})"
            )

    return f"{config.JIRA_PROJECT_KEY} has {config.JIRA_ISSUE_TYPE} and Epic"


def shipment_field():
    if not config.JIRA_SHIPMENT_ID_FIELD:
        return "not set - Epics matched by summary prefix"

    fields = jira.get("/rest/api/3/field")
    for field in fields:
        if field["id"] == config.JIRA_SHIPMENT_ID_FIELD:
            field_type = field.get("schema", {}).get("type")
            if field_type != "string":
                raise Exception(
                    f"{field['id']} ('{field['name']}') is a "
                    f"{field_type} field; use a Short text field"
                )
            return f"{field['id']} = '{field['name']}'"

    raise Exception(f"{config.JIRA_SHIPMENT_ID_FIELD} not found")


def _pages(path, key):
    """All entries of a paged Jira list (createmeta pages use startAt)."""

    start = 0
    while True:
        page = jira.get(path, params={"startAt": start, "maxResults": 100})
        entries = page.get(key) or page.get("values") or []
        yield from entries

        start += len(entries)
        if not entries or start >= page.get("total", 0):
            return


def epic_labels():
    project = config.JIRA_PROJECT_KEY
    base = f"/rest/api/3/issue/createmeta/{project}/issuetypes"

    epic = next(
        (t for t in _pages(base, "issueTypes") if t.get("name") == "Epic"),
        None,
    )
    if epic is None:
        raise Exception(f"cannot create Epics in {project}")

    field_ids = {
        f.get("fieldId") for f in _pages(f"{base}/{epic['id']}", "fields")
    }
    if "labels" not in field_ids:
        raise Exception(
            "the Labels field is not on the Epic create screen in "
            f"{project}; add it, or new Epics cannot be created"
        )

    return "Labels field is on the Epic create screen"


def epic_search():
    shipment_id = sys.argv[1] if len(sys.argv) > 1 else "FX123456789"
    return f"{shipment_id} -> {jira.find_epics(shipment_id) or 'no Epics'}"


if __name__ == "__main__":
    results = [
        check("Credentials", current_user),
        check("Project and issue types", issue_types),
        check("Shipment ID field", shipment_field),
        check("Epic labels", epic_labels),
        check("Epic search", epic_search),
    ]

    sys.exit(0 if all(results) else 1)
