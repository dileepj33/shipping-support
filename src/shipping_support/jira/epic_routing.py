"""
Put a new support ticket under the Epic for its Shipment ID.

- exactly one Epic  -> set it as the parent
- no Epic           -> create one, e.g. "SVR8005 (Hyderabad - Delhi)",
                       and set it as the parent
- more than one     -> do not guess; leave the ticket unparented
                       and add the manual-review label

A new Epic is only created after a search that worked and found
nothing. A failed or timed-out lookup never leads to a create.

This mirrors the Jira Automation rule in docs/jira-automation.md,
so it can run in the app when that rule is not set up.
"""

import threading
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass

from shipping_support.followups import ACTIVE, UNRESOLVED
from shipping_support.jira.client import JiraOutcomeUnknownError
from shipping_support.polling import poll


LINKED_EXISTING = "linked_existing"
CREATED_EPIC = "created_epic"
NEEDS_REVIEW = "needs_review"

# When creating an Epic times out, Jira may still have created it.
# Look for it this long before giving up (new issues usually show
# up in search within a few seconds).
EPIC_CONFIRM_SECONDS = 30
EPIC_CONFIRM_INTERVAL = 2

# After that, keep looking in the background this often, while the
# Epic is pending (see RecentEpics)
PENDING_CHECK_INTERVAL = 30


class ReviewLabelError(Exception):
    """Adding the manual-review label failed (so retrying it is pointless)."""


@dataclass
class RoutingResult:
    outcome: str
    epic_key: str | None = None
    candidate_keys: tuple = ()

    # True when this request left an unconfirmed Epic create behind;
    # the caller should run confirm_pending_epic in the background
    epic_pending: bool = False


# ---------------------------------------------------------
# Epics created by this app (avoids duplicates)
# ---------------------------------------------------------

class RecentEpics:
    """
    What this app knows about Epics that Jira search may not show yet,
    plus a lock per Shipment ID.

    Jira search can take a few seconds to show a new Epic, and Slack
    submissions are handled in parallel. Without this, two requests
    for the same new shipment could each create an Epic.

    Each Shipment ID has at most one entry:

    - created: the Epic key, kept `ttl_seconds` so requests link to it
      while search catches up
    - pending: Jira did not confirm the Epic create (no key yet). No
      other Epic is created for this Shipment ID; tickets that arrive
      meanwhile are flagged for review and listed as waiting, then put
      under the Epic once it shows up. Held for `pending_hold_seconds`
      after the last activity; if still unconfirmed by then, the entry
      is kept as "unresolved" (logged, in the follow-up file) and the
      tickets keep their review label.

    With a FollowUpStore, entries are saved so a restart resumes them.
    This prevents duplicates within one running app and across
    restarts, but is not a guarantee: two app copies, or a crash in the
    moment between Jira creating an Epic and the app saving it, can
    still lead to a duplicate.

    Shipment IDs are case-insensitive: FX1 and fx1 share an entry.
    """

    def __init__(
        self,
        ttl_seconds=600,
        pending_hold_seconds=3600,
        clock=time.time,
        store=None,
    ):
        self.ttl_seconds = ttl_seconds
        self.pending_hold_seconds = pending_hold_seconds
        self.clock = clock
        self.store = store
        self._guard = threading.Lock()
        self._entries = {}

        # Shipment ID -> [lock, number of requests using it]
        self._locks = {}

        if store is not None:
            self._restore()

    @contextmanager
    def lock(self, shipment_id):
        """
        Held while one request routes this Shipment ID. Other
        Shipment IDs never wait. A lock is dropped once no request
        uses it, so memory does not grow per Shipment ID.
        """

        key = _key(shipment_id)

        with self._guard:
            entry = self._locks.setdefault(key, [threading.Lock(), 0])
            entry[1] += 1

        try:
            with entry[0]:
                yield
        finally:
            with self._guard:
                entry[1] -= 1
                if entry[1] == 0:
                    del self._locks[key]

    # -----------------------------------------------------
    # Read
    # -----------------------------------------------------

    def get(self, shipment_id):
        """Key of the Epic known for this Shipment ID, or None."""

        entry = self._entry(shipment_id)
        return entry["epic_key"] if entry else None

    def is_pending(self, shipment_id):
        """True while an unconfirmed Epic create blocks new Epics."""

        entry = self._entry(shipment_id)
        return entry is not None and entry["epic_key"] is None

    def has_unfinished(self, shipment_id):
        """True while the Epic is pending or waiting tickets remain."""

        entry = self._entry(shipment_id)
        return entry is not None and _unfinished(entry)

    def waiting(self, shipment_id):
        entry = self._entry(shipment_id)
        return list(entry["waiting"]) if entry else []

    def unfinished_shipments(self):
        """Shipment IDs whose pending work should be resumed."""

        with self._guard:
            self._prune()
            return [
                entry["shipment_id"]
                for entry in self._entries.values()
                if _unfinished(entry)
            ]

    # -----------------------------------------------------
    # Change
    # -----------------------------------------------------

    def add(self, shipment_id, epic_key):
        """
        Remember the Epic. Returns the tickets still waiting for it
        (flagged while it was pending), to be put under it now.

        Only a newly known Epic counts as activity. Calling this again
        for the same Epic (retrying waiting tickets) does not extend
        the hold, so a ticket that can never be linked ends up
        unresolved instead of being retried forever.
        """

        with self._guard:
            self._prune()
            entry = self._get_or_new(shipment_id)
            if entry["epic_key"] != epic_key:
                entry["epic_key"] = epic_key
                entry["last_activity"] = self.clock()
                self._save(shipment_id, entry)
            return list(entry["waiting"])

    def mark_pending(self, shipment_id, waiting_issue_key):
        """
        Epic create not confirmed: block new Epics for this Shipment ID
        and remember a ticket waiting for it. Each new ticket extends
        the hold.
        """

        with self._guard:
            self._prune()
            entry = self._get_or_new(shipment_id)
            if waiting_issue_key not in entry["waiting"]:
                entry["waiting"].append(waiting_issue_key)
            entry["last_activity"] = self.clock()
            self._save(shipment_id, entry)

    def ticket_resolved(self, shipment_id, issue_key):
        """A waiting ticket is now under the Epic and unflagged."""

        with self._guard:
            entry = self._entries.get(_key(shipment_id))
            if entry and issue_key in entry["waiting"]:
                entry["waiting"].remove(issue_key)
                self._save(shipment_id, entry)

    def cancel_pending(self, shipment_id, issue_key):
        """
        Undo a write-ahead record after a create that definitely did
        not happen. Only removes it when nothing else depends on it.
        """

        with self._guard:
            key = _key(shipment_id)
            entry = self._entries.get(key)
            if entry and entry["epic_key"] is None and entry["waiting"] == [issue_key]:
                del self._entries[key]
                if self.store is not None:
                    self.store.remove_epic(key)

    def give_up(self, shipment_id, reason):
        """Stop automatic handling; keep the entry for people to check."""

        with self._guard:
            entry = self._entries.get(_key(shipment_id))
            if entry:
                self._mark_unresolved(entry, reason)

    # -----------------------------------------------------
    # Internals (called with self._guard held, except _restore)
    # -----------------------------------------------------

    def _new(self, shipment_id):
        now = self.clock()
        entry = {
            "shipment_id": shipment_id,
            "status": ACTIVE,
            "epic_key": None,
            "waiting": [],
            "since": now,
            "last_activity": now,
        }
        self._entries[_key(shipment_id)] = entry
        return entry

    def _get_or_new(self, shipment_id):
        return self._entries.get(_key(shipment_id)) or self._new(shipment_id)

    def _entry(self, shipment_id):
        with self._guard:
            self._prune()
            return self._entries.get(_key(shipment_id))

    def _save(self, shipment_id, entry):
        if self.store is not None:
            self.store.put_epic(_key(shipment_id), entry)

    def _prune(self):
        now = self.clock()

        for key, entry in list(self._entries.items()):
            age = now - entry["last_activity"]

            if not _unfinished(entry):
                if age > self.ttl_seconds:
                    del self._entries[key]
                    if self.store is not None:
                        self.store.remove_epic(key)

            elif age > self.pending_hold_seconds:
                self._mark_unresolved(
                    entry,
                    f"not finished within {self.pending_hold_seconds // 60} "
                    "minutes of the last activity",
                )

    def _mark_unresolved(self, entry, reason):
        entry["status"] = UNRESOLVED
        entry["reason"] = reason
        self._entries.pop(_key(entry["shipment_id"]), None)
        if self.store is not None:
            # Kept apart, so later work for this Shipment ID cannot
            # replace or remove the record
            self.store.move_epic_to_unresolved(_key(entry["shipment_id"]), entry)
        log_unresolved_epic(entry, self.store)

    def _restore(self):
        for record in self.store.unresolved_epics().values():
            log_unresolved_epic(record, self.store)

        for key, entry in self.store.epics().items():
            problem = _entry_problem(entry)

            if problem:
                # Never crash on start, never drop it: keep it for people
                print(f"WARNING: saved Epic entry '{key}' is invalid ({problem})")
                self.store.move_epic_to_unresolved(key, {
                    "shipment_id": str(entry.get("shipment_id", key))
                    if isinstance(entry, dict) else key,
                    "epic_key": None,
                    "waiting": [],
                    "status": UNRESOLVED,
                    "reason": f"invalid saved entry: {problem}",
                    "original": entry,
                })
            elif entry["status"] == UNRESOLVED:
                # Written by an older version into the live section
                self.store.move_epic_to_unresolved(key, entry)
                log_unresolved_epic(entry, self.store)
            else:
                self._entries[key] = entry

        with self._guard:
            self._prune()


def _key(shipment_id):
    return shipment_id.casefold()


def _several_epics(epics):
    return f"several Epics found: {', '.join(epics)}"


def _unfinished(entry):
    return entry["epic_key"] is None or bool(entry["waiting"])


def _entry_problem(entry):
    """What is wrong with a saved Epic entry, or None if it is usable."""

    if not isinstance(entry, dict):
        return "not an object"
    if not isinstance(entry.get("shipment_id"), str) or not entry["shipment_id"]:
        return "missing shipment_id"
    if entry.get("status") not in (ACTIVE, UNRESOLVED):
        return f"unknown status {entry.get('status')!r}"
    if entry.get("epic_key") is not None and not isinstance(entry["epic_key"], str):
        return "epic_key is not text"
    waiting = entry.get("waiting")
    if not isinstance(waiting, list) or not all(isinstance(k, str) for k in waiting):
        return "waiting is not a list of issue keys"
    if not isinstance(entry.get("last_activity"), (int, float)):
        return "missing last_activity"
    return None


def log_unresolved_epic(entry, store=None):
    # Tolerates hand-edited records: logging must never stop a start
    entry = entry if isinstance(entry, dict) else {"reason": repr(entry)}
    waiting = entry.get("waiting")
    waiting = [str(k) for k in waiting] if isinstance(waiting, list) else []
    where = f" Remove it from {store.path} once handled." if store else ""

    print(
        f"UNRESOLVED EPIC for Shipment ID {entry.get('shipment_id', '?')} "
        f"({entry.get('reason', 'unknown reason')}). "
        f"Epic: {entry.get('epic_key') or 'not confirmed by Jira'}. "
        f"Tickets still flagged for review: "
        f"{', '.join(waiting) or 'none'}. Check in Jira.{where}"
    )


# ---------------------------------------------------------
# Routing
# ---------------------------------------------------------

def route_to_epic(
    jira,
    issue_key,
    shipment_id,
    manual_review_label,
    origin=None,
    destination=None,
    recent=None,
    sleep=time.sleep,
):
    """
    `jira` is a JiraClient (or anything with the same methods).
    Origin and destination are only used to name a new Epic.
    Pass a shared RecentEpics as `recent` to avoid duplicate Epics.
    """

    with recent.lock(shipment_id) if recent is not None else nullcontext():
        return _route(
            jira, issue_key, shipment_id, manual_review_label,
            origin, destination, recent, sleep,
        )


def _route(
    jira,
    issue_key,
    shipment_id,
    manual_review_label,
    origin,
    destination,
    recent,
    sleep,
):
    # A failed lookup raises here, before any create
    epics = _find_epics(jira, shipment_id, recent)
    pending = recent is not None and recent.is_pending(shipment_id)

    if len(epics) == 1:
        if recent is not None and recent.has_unfinished(shipment_id):
            # The unconfirmed Epic now shows in search
            _resolve_pending(
                jira, recent, shipment_id, epics[0], manual_review_label
            )
        return _link(jira, issue_key, epics[0], LINKED_EXISTING)

    if epics:
        return _needs_review(jira, issue_key, epics, manual_review_label)

    if pending:
        # An earlier Epic create was not confirmed and may still
        # appear in search; creating another could duplicate it.
        # This ticket is put under it once it shows.
        recent.mark_pending(shipment_id, issue_key)
        return _needs_review(jira, issue_key, epics, manual_review_label)

    # Write-ahead: saved as pending (with this ticket waiting) before
    # the create is sent. If the app stops during or right after the
    # create, the restart finds this Shipment ID pending and waits for
    # the Epic to show up instead of creating a second one.
    if recent is not None:
        recent.mark_pending(shipment_id, issue_key)

    try:
        epic_key = jira.create_epic(shipment_id, origin, destination)
    except JiraOutcomeUnknownError:
        # Jira may have created it anyway. Do not create another
        # one; wait for it to show up in search instead.
        epics = _wait_for_epics(jira, shipment_id, recent, sleep)

        if not epics:
            # Not found yet, or lookups failing: stays pending, so no
            # other Epic is created; flag this ticket meanwhile
            result = _needs_review(jira, issue_key, epics, manual_review_label)
            result.epic_pending = recent is not None
            return result

        if len(epics) > 1:
            # Do not guess; keep the record for people to check
            if recent is not None:
                recent.give_up(
                    shipment_id, _several_epics(epics)
                )
            return _needs_review(jira, issue_key, epics, manual_review_label)

        epic_key = epics[0]
    except Exception:
        # Definitely not created (e.g. rejected by Jira): drop the
        # write-ahead record so this Shipment ID is not blocked
        if recent is not None:
            recent.cancel_pending(shipment_id, issue_key)
        raise

    if recent is not None:
        recent.add(shipment_id, epic_key)

    result = _link(jira, issue_key, epic_key, CREATED_EPIC)
    if recent is not None:
        recent.ticket_resolved(shipment_id, issue_key)
    return result


def confirm_pending_epic(
    jira,
    shipment_id,
    manual_review_label,
    recent,
    sleep=time.sleep,
):
    """
    Background follow-up after an unconfirmed Epic create: once the
    Epic shows in search, put the tickets flagged meanwhile under it.

    Runs while there is unfinished work. It stops when that work is
    done, or when the entry is marked unresolved (pending hold passed,
    or several Epics found); unresolved entries stay in the follow-up
    file and the tickets keep their review label. Errors never drop
    the pending state; the next check tries again.
    """

    while True:
        sleep(PENDING_CHECK_INTERVAL)

        with recent.lock(shipment_id):
            if not recent.has_unfinished(shipment_id):
                return

            try:
                epic_key = recent.get(shipment_id)

                if epic_key is None:
                    epics = jira.find_epics(shipment_id)

                    if not epics:
                        continue

                    if len(epics) > 1:
                        recent.give_up(
                            shipment_id,
                            _several_epics(epics),
                        )
                        return

                    epic_key = epics[0]

                _resolve_pending(
                    jira, recent, shipment_id, epic_key, manual_review_label
                )
            except Exception as error:
                print(f"  Pending Epic check for {shipment_id} failed, retrying: {error}")


def _resolve_pending(jira, recent, shipment_id, epic_key, manual_review_label):
    """
    Put the tickets flagged while the Epic was pending under it. Each
    ticket is only removed from the waiting list once that worked, so
    a failure is retried on the next check.
    """

    for waiting_key in recent.add(shipment_id, epic_key):
        try:
            jira.set_parent(waiting_key, epic_key)
            jira.remove_label(waiting_key, manual_review_label)
        except Exception as error:
            # It keeps its review label, so people still see it
            print(f"  Could not put {waiting_key} under {epic_key} yet: {error}")
            continue

        recent.ticket_resolved(shipment_id, waiting_key)
        print(f"  {waiting_key} put under pending Epic {epic_key}")


def _find_epics(jira, shipment_id, recent):
    epics = list(jira.find_epics(shipment_id))

    # A recently created Epic may not show up in search yet
    if recent is not None:
        known_key = recent.get(shipment_id)
        if known_key and known_key not in epics:
            epics.append(known_key)

    return epics


def _wait_for_epics(jira, shipment_id, recent, sleep):
    """
    Look for an Epic whose create was not confirmed. A lookup that
    fails counts as "not found yet", never as a reason to create one.
    """

    found = poll(
        lambda: _find_epics(jira, shipment_id, recent),
        EPIC_CONFIRM_SECONDS // EPIC_CONFIRM_INTERVAL,
        EPIC_CONFIRM_INTERVAL,
        sleep,
        f"Epic lookup for {shipment_id}",
    )
    return found or []


def _link(jira, issue_key, epic_key, outcome):
    jira.set_parent(issue_key, epic_key)
    return RoutingResult(outcome, epic_key=epic_key)


def _needs_review(jira, issue_key, epics, manual_review_label):
    try:
        jira.add_label(issue_key, manual_review_label)
    except Exception as error:
        raise ReviewLabelError(
            f"Could not add {manual_review_label} to {issue_key}: {error}"
        ) from error

    return RoutingResult(NEEDS_REVIEW, candidate_keys=tuple(epics))
