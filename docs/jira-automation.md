# Jira Automation rule: route SSUP tickets to Shipment Epics

Use this when `EPIC_ROUTING = "jira"` in
`src/shipping_support/config.py`. It does the same thing as
`src/shipping_support/jira/epic_routing.py`. Turn on only one of
the two, or tickets get routed twice.

Assumes a Short text custom field named **Shipment ID** on both the
support issue type and Epic in the SSUP project
(`JIRA_SHIPMENT_ID_FIELD` in `config.py`).

## Rule

**Project settings → Automation → Create rule**

1. **Trigger:** Work item created
2. **Condition:** Work item fields condition
   - Labels contains any of `slack-intake`
   - Labels does not contain `new-shipment` (the app flags those for
     manual review; a placeholder ID has no Epic)
   - Work item type is not Epic
3. **Action:** Lookup work items
   JQL:
   ```
   project = SSUP AND issuetype = Epic AND (labels = "shipment-{{issue.Shipment ID.toLowerCase()}}" OR "Shipment ID" ~ "\"{{issue.Shipment ID}}\"")
   ```
   Epics created by the app (and by this rule, see step 4) carry the
   label `shipment-<Shipment ID in lowercase>`, which matches
   exactly. The text search part finds older Epics without the
   label, but it is fuzzy: the phrase `FX1` also finds an Epic for
   `FX1-2`, and IDs made of common words (e.g. `IT-1`) can be missed.
   Keep only exact matches with an Advanced compare condition
   (`{{Shipment ID}}` equals `{{issue.Shipment ID}}`) inside each
   branch. The app (`EPIC_ROUTING = "app"`) does this exact match for you.

   Check the rule's audit log after the first runs: the smart value
   `.toLowerCase()` has not been tested against your Jira from here.
4. **If/else block**
   - **If** `{{lookupIssues.size}}` equals `1`
     → Edit work item: **Parent** = `{{lookupIssues.first.key}}`
   - **Else if** `{{lookupIssues.size}}` equals `0`
     → Create work item: type **Epic**, summary
       `{{issue.Shipment ID}}`, Shipment ID `{{issue.Shipment ID}}`,
       label `shipment-{{issue.Shipment ID.toLowerCase()}}` (the
       Labels field must be on the Epic create screen)

       Origin and destination are only in the ticket description,
       not in fields, so the rule cannot add them to the Epic name.
       Use `EPIC_ROUTING = "app"` to get names like
       `SVR8005 (Hyderabad - Delhi)`.
     → Edit work item (the trigger issue): **Parent** =
       `{{createdIssue.key}}`
   - **Else** (more than one — do not guess)
     → Edit work item: add label `manual-review`

## Notifications

The requester gets a lightweight DM from the app. Team
notifications to #shipping-support come from the existing Jira
Cloud for Slack subscription on the SSUP project — nothing to set
up in this app.
