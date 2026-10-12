"""
Follow-up work that must survive a restart, kept in a JSON file.

Two kinds of entries:

- ticket checks: Jira did not confirm a ticket create, so the app
  keeps looking for it by Request ID (and then routes it and sends
  the requester the link)
- Epics: Epics created in the last few minutes (Jira search can lag,
  so this stops a duplicate right after a restart), and pending Epics
  whose create Jira did not confirm; tickets for that Shipment ID
  wait (flagged for review) until the Epic shows up

Entries are written before the work starts and removed only after it
has finished. Work that could not be finished is kept as unresolved
(ticket checks with status "unresolved", Epics in their own
"unresolved_epics" section that the app never changes) and logged at
every start, so nothing is lost silently; remove those from the file
by hand once they are handled in Jira.

The file is replaced atomically (written to a temporary file, then
renamed), and all changes go through one lock, so parallel threads
cannot corrupt it. A file that cannot be read is moved aside, never
deleted, so it can be inspected.
"""

import contextlib
import copy
import json
import os
import tempfile
import threading
import time
from pathlib import Path


TICKET_CHECKS = "ticket_checks"
EPICS = "epics"
UNRESOLVED_EPICS = "unresolved_epics"

ACTIVE = "active"
UNRESOLVED = "unresolved"


class FollowUpFileError(RuntimeError):
    """The follow-up file cannot be used safely; the app must not start."""


class FollowUpStore:
    def __init__(self, path, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self._lock = threading.Lock()
        self._data = self._load()

    # -----------------------------------------------------
    # Read
    # -----------------------------------------------------

    def ticket_checks(self):
        return self._section(TICKET_CHECKS)

    def epics(self):
        return self._section(EPICS)

    def unresolved_epics(self):
        return self._section(UNRESOLVED_EPICS)

    def _section(self, name):
        with self._lock:
            return copy.deepcopy(self._data[name])

    # -----------------------------------------------------
    # Write (each change is saved straight away)
    # -----------------------------------------------------

    def put_ticket_check(self, request_id, entry):
        self._put(TICKET_CHECKS, request_id, entry)

    def remove_ticket_check(self, request_id):
        self._remove(TICKET_CHECKS, request_id)

    def put_epic(self, key, entry):
        self._put(EPICS, key, entry)

    def remove_epic(self, key):
        self._remove(EPICS, key)

    def move_epic_to_unresolved(self, key, entry):
        """
        Keep `entry` as an unresolved record, under a key of its own so
        later work for the same Shipment ID never replaces or removes
        it, and drop the live entry.
        """

        with self._lock:
            records = self._data[UNRESOLVED_EPICS]
            record_key = f"{key}@{self.clock():.0f}"
            number = 1
            while record_key in records:
                number += 1
                record_key = f"{key}@{self.clock():.0f}-{number}"

            records[record_key] = copy.deepcopy(entry)
            self._data[EPICS].pop(key, None)
            self._save()

    def _put(self, section, key, entry):
        with self._lock:
            self._data[section][key] = copy.deepcopy(entry)
            self._save()

    def _remove(self, section, key):
        with self._lock:
            if self._data[section].pop(key, None) is not None:
                self._save()

    # -----------------------------------------------------
    # File
    # -----------------------------------------------------

    def _load(self):
        empty = {TICKET_CHECKS: {}, EPICS: {}, UNRESOLVED_EPICS: {}}

        if not self.path.exists():
            return empty

        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("top level is not an object")
            for section in empty:
                if not isinstance(data.get(section, {}), dict):
                    raise ValueError(f"'{section}' is not an object")
        except (OSError, ValueError) as error:
            self._set_aside(error)
            return empty

        return {section: data.get(section, {}) for section in empty}

    def _set_aside(self, error):
        """Keep an unreadable file for inspection instead of losing it."""

        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(self.clock()))
        aside = self.path.with_name(f"{self.path.name}.corrupt-{stamp}")

        try:
            os.replace(self.path, aside)
            where = f"moved to {aside}"
        except OSError as move_error:
            # Starting would mean the next save overwrites the file and
            # whatever could still be recovered from it
            raise FollowUpFileError(
                f"Follow-up file {self.path} could not be read ({error}) "
                f"and could not be moved aside ({move_error}). Not "
                "starting, so it is not overwritten. Fix its permissions, "
                "or move it away by hand after checking it."
            ) from move_error

        print()
        print("=" * 60)
        print(f"WARNING: follow-up file {self.path} could not be read: {error}")
        print(f"The file was {where}.")
        print("Unfinished follow-ups in it were NOT resumed. Check it for")
        print("ticket checks and pending Epics to handle by hand in Jira.")
        print("=" * 60)
        print()

    def check_writable(self):
        """
        Save the file now, so an unwritable location stops the app at
        start instead of quietly turning restart recovery off.
        """

        with self._lock:
            try:
                self._write_file()
            except OSError as error:
                raise FollowUpFileError(
                    f"Follow-up file {self.path} cannot be written ({error}). "
                    "Make its folder writable for the app, or change "
                    "FOLLOWUP_STATE_FILE in config.py to a writable path."
                ) from error

    def _save(self):
        """Save after a change. Called with the lock held."""

        try:
            self._write_file()
        except OSError as error:
            # The work goes on from memory; only a restart would lose it
            print(f"ERROR: could not save follow-ups to {self.path}: {error}")

    def _write_file(self):
        """Replace the file atomically. Called with the lock held."""

        self.path.parent.mkdir(parents=True, exist_ok=True)

        handle, temp_path = tempfile.mkstemp(
            dir=self.path.parent, prefix=f".{self.path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as temp_file:
                json.dump(self._data, temp_file, indent=2, sort_keys=True)
                temp_file.flush()
                os.fsync(temp_file.fileno())
            os.replace(temp_path, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp_path)
            raise

        _sync_folder(self.path.parent)


def _sync_folder(folder):
    """
    Make the rename itself survive a power cut (Linux and macOS). Not
    possible or needed on Windows. Best effort: the file is already
    written either way.
    """

    if os.name == "nt":
        return

    with contextlib.suppress(OSError):
        folder_fd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(folder_fd)
        finally:
            os.close(folder_fd)
