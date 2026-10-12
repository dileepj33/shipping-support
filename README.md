# Shipping Support

Slack intake for shipping support requests, filed as tickets in the
Jira SSUP project and grouped under one Epic per Shipment ID.

## Flow

1. The requester opens the form in #shipping-support with
   `/shipping-support` or the pinned **Shipping support request**
   shortcut.
2. Ticket Type and Shipment ID are required. The Shipment ID is
   checked before the form closes:
   - trimmed, case preserved (but matched case-insensitively:
     `FX123` and `fx123` are the same shipment)
   - spaces or more than one ID → the form shows an error to fix
   - typing `NEW` (new shipment, no ID yet) → a placeholder ID like
     `NEW-20260929-4F1A9C2B` is used, and the ticket is not put under
     an Epic (see step 4)
3. A ticket is created in SSUP. The summary starts with the Shipment
   ID, the ID is stored in the Shipment ID field (if configured) and
   the ticket gets the `slack-intake` label. The description has a
   unique Request ID for this submission.

   The requester is told the ticket was created only once Jira
   confirms it. If Jira does not confirm the create (timeout, dropped
   connection, gateway error), the app looks the ticket up by Request
   ID instead of reporting a failure: for 30 seconds while the
   requester waits, then for 10 more minutes in the background,
   sending the link by DM if it shows up. If Jira cannot be searched
   at all, the requester is asked to check before submitting again.

   If Jira fails 3 times in a row (outage), the app stops calling it
   for 60 seconds: requesters are told straight away that Jira is not
   responding and to try again in a few minutes, instead of waiting
   on timeouts. Nothing is sent to Jira then, so nothing is
   duplicated.
4. The ticket is put under the Epic for its Shipment ID:
   - exactly one Epic → set as parent
   - none → a new Epic like `SVR8005 (Hyderabad - Delhi)` is created
     (Shipment ID + origin - destination) and set as parent. It gets
     the label `shipment-<id in lowercase>` (e.g. `shipment-svr8005`),
     which later searches match exactly. Epics without that label
     (older ones, or made by hand) are still found by text search.
     A new Epic is only created after a search that worked and found
     nothing; a failed or timed-out lookup never creates one.
   - more than one → left unparented with the `manual-review` label
     (never guessed)
   - new shipment (`NEW` placeholder ID) → `manual-review` label, no
     Epic; people link it once the real Shipment ID is known
   - routing fails → `manual-review` label
   - an earlier Epic create for the same Shipment ID was not
     confirmed by Jira → `manual-review` label, so no duplicate Epic
     is created; once the Epic shows up in Jira, these tickets are
     put under it and the label is removed. This "pending" state lasts
     up to 1 hour after the last such ticket; if the Epic is still not
     confirmed then, it is logged as unresolved (see Follow-ups) and
     the tickets keep their label for people to sort out

   This runs in the app (`EPIC_ROUTING = "app"` in `config.py`, the
   default) or in a Jira Automation rule (`EPIC_ROUTING = "jira"`, see
   [docs/jira-automation.md](docs/jira-automation.md)).
5. The requester gets a short DM with a link to the ticket. The form
   popup then shows separately whether the ticket was added to the
   shipment's Epic or flagged for review. Channel notifications come
   from the existing Jira Cloud for Slack app.

Request fields live in `models.py` so they can be mapped to
FreightPop shipment records later.

## Setup

1. Copy `.env.example` to `.env` and fill in the tokens. `.env` only
   holds the Slack and Jira credentials and project key; the other
   settings (issue type, labels, Epic routing, lock port, follow-up
   file) are fixed in `src/shipping_support/config.py`.
2. Install dependencies: `uv sync`
3. In the Slack app config:
   - Bot token scopes: `commands`, `chat:write`
   - Slash command: `/shipping-support`
   - Global shortcut with callback ID `shipping_support_intake`
     (pin it as a workflow/bookmark in #shipping-support)
   - Socket Mode on
4. In Jira (SSUP project):
   - Epic and the support issue type (`JIRA_ISSUE_TYPE` in
     `config.py`, Task) available
   - The **Labels** field on the create screen of both issue types
     (the app labels tickets and Epics). `scripts/check_jira.py`
     checks this for Epics.
   - Optional but recommended: a Short text field **Shipment ID** on
     both issue types; put its ID (e.g. `"customfield_10050"`) in
     `JIRA_SHIPMENT_ID_FIELD` in `config.py`

## Run

```
uv run shipping-support
```

Run only one copy of the app at a time. A second copy on the same
machine (any user) refuses to start; the app holds local port
`SINGLE_INSTANCE_PORT` (29517 in `config.py`, outside the ports Linux
and Windows hand out to outgoing connections) while it runs. Copies on
different machines are not detected and could each create an Epic
for the same new shipment.

### Follow-ups

Work that must survive a restart is saved in `FOLLOWUP_STATE_FILE`
(`state/followups.json` in `config.py`, relative to the working
directory; the folder must be writable):

- ticket checks: saved before each ticket create and removed once the
  ticket is confirmed and routed, or confirmed as not created
- Epics created in the last 10 minutes, and pending Epics with the
  tickets waiting for them

On start the app resumes these. Work it could not finish is kept and
printed at every start: ticket checks with `"status": "unresolved"`,
and Epics in the `unresolved_epics` section (the app never changes or
removes those; a saved entry that is invalid is also kept there, with
the original under `"original"`). Handle them in Jira, then delete
them from the file (with the app stopped). An
unreadable file is renamed to `followups.json.corrupt-<time>` and a
warning is printed; check it by hand, as its entries are not resumed.

The app refuses to start (with a message saying why) if the file's
folder is not writable, or if the file cannot be read and cannot be
moved aside, so restart recovery is never silently off and the file
is never overwritten.

Tickets and Epics are both recorded before Jira is asked to create
them, so a crash or restart at any point resumes the work instead of
creating a duplicate or losing a ticket. This still depends on running
one copy of the app with its follow-up file intact: two copies on
different machines, or deleting the file while work is in progress,
can still lead to a duplicate Epic.

## Check Jira settings

Read-only: checks credentials, project, issue types, the Shipment ID
field, that Epics can be created with labels, and the Epic search
(which also checks its JQL). Creates nothing.

```
uv run python scripts/check_jira.py FX123456789
```

## Tests

```
uv run pytest
```

## Project layout

```
src/shipping_support/
  main.py                entry point (starts Socket Mode)
  single_instance.py     stops a second copy starting on one machine
  followups.py           follow-up file (survives restarts)
  polling.py             retry a Jira lookup until search shows it
  config.py              loads and checks .env variables
  models.py              ShippingRequest (form data)
  shipment_id.py         Shipment ID validation and placeholder IDs
  slack/app.py           Bolt app, registers handlers
  slack/commands.py      opens the form (command + shortcut)
  slack/modals.py        modal layout
  slack/views.py         submit handler: validate, ticket, Epic, DM
  jira/client.py         JiraClient (tickets, Epic search, parent, labels)
  jira/epic_routing.py   one / none / several Epics decision
docs/jira-automation.md  same routing as a Jira Automation rule
scripts/check_jira.py
tests/
```
