"""What the plugin remembers about changes on the phone, and the line about a late outcome.

A change can wait up to 24 hours for the phone, but the tool returns after some seconds. The next turn
of the chat then gets one line with the outcome. The file has ids, counts and times, and no content.
"""

import logging
from pathlib import Path
import re
import threading
import time

from .delivery import atomic_json, file_lock, private_dir, read_json

logger = logging.getLogger(__name__)

HOUR = 60 * 60
MAX_PER_HOUR = 50  # Entries of all changes together, live and waiting.
WAITING_SECONDS = 8 * 24 * HOUR  # The companion keeps an outcome for 7 days.
MAX_WAITING = 200
MAX_FILE_BYTES = 256 * 1024
OUTCOME_TIMEOUT = 1  # A turn must not wait for the companion.
ENTRY_ID = re.compile(r"[A-Za-z0-9._:-]{1,64}\Z")
WORD = re.compile(r"[a-z][a-z_]{0,63}\Z")

LATE = {
    "saved": "saved",
    "denied": "not saved, because the user declined it",
    "expired": "not saved, because the phone did not answer in time",
    "canceled": "not saved, because it was canceled",
    "too_late": "not saved, because the time was over",
    "exists": "not saved, because this contact is there already",
    "unconfirmed": "not known. The phone took it, but never told the outcome",
}


def outcome_of(result):
    """The last word about a change: what the phone told, or how the request ended. None: it still waits."""
    status = result.get("outcome") or result.get("status")
    if not isinstance(status, str) or status == "pending":
        return None
    return status if status != "answered" and WORD.fullmatch(status) else "unconfirmed"


class ChangeLedger:
    """Several processes of one profile share the file. Without a folder it stays in memory."""

    def __init__(self, root=None, *, now=time.time):
        self.root = None if root is None else Path(root)
        self.now = now
        self._memory = {}
        self._lock = threading.Lock()

    def _load(self):
        value = self._memory
        if self.root is not None:
            try:
                value = read_json(self.root / "phone_changes.json", max_bytes=MAX_FILE_BYTES)
            except (OSError, ValueError):
                value = {}
        value = value if isinstance(value, dict) else {}
        now = self.now()
        def entries(name, lifetime):
            items = value.get(name)
            return [item for item in items if isinstance(item, dict) and isinstance(item.get("at"), (int, float))
                    and abs(now - item["at"]) < lifetime] if isinstance(items, list) else []
        return {"counted": entries("counted", HOUR), "waiting": entries("waiting", WAITING_SECONDS)}

    def _update(self, change):
        """`change` gets the state and returns (answer, True to save)."""
        with self._lock:
            if self.root is None:
                state = self._load()
                answer, _ = change(state)
                self._memory = state
                return answer
            private_dir(self.root)
            with file_lock(self.root / "phone_changes.lock"):
                state = self._load()
                answer, save = change(state)
                if save:
                    atomic_json(self.root / "phone_changes.json", state, max_bytes=MAX_FILE_BYTES)
                return answer

    def take(self, count):
        """False when `count` more entries are too many for this hour."""
        def change(state):
            if sum(item.get("count", 0) for item in state["counted"]) + count > MAX_PER_HOUR:
                return False, False
            state["counted"].append({"at": self.now(), "count": count})
            return True, True
        return self._update(change)

    def wait(self, session_id, request_id, service):
        """Remember a change whose outcome the chat does not know yet."""
        def change(state):
            state["waiting"] = [item for item in state["waiting"] if item.get("id") != request_id][1 - MAX_WAITING:]
            state["waiting"].append({"at": self.now(), "session": session_id, "id": request_id, "service": service})
            return None, True
        self._update(change)

    def waiting(self, session_id):
        return [item for item in self._load()["waiting"] if item.get("session") == session_id]

    def forget(self, request_ids):
        def change(state):
            state["waiting"] = [item for item in state["waiting"] if item.get("id") not in request_ids]
            return None, True
        self._update(change)


class LateOutcomes:
    """The `pre_llm_call` hook. Hermes keeps the returned text in the history of the chat. That is right here:
    the history also keeps the "not saved yet" of the tool. The app does not show a `[System note: ...]`."""

    def __init__(self, ledger, companion):
        self.ledger, self.companion = ledger, companion

    def pre_llm_call(self, session_id="", **kwargs):
        try:
            waiting = self.ledger.waiting(session_id) if isinstance(session_id, str) and session_id else []
            if not waiting:
                return None
            lines, known = [], set()
            for item in waiting:
                try:
                    result = self.companion.request_result(item["id"], timeout=OUTCOME_TIMEOUT)
                except Exception as error:
                    if getattr(error, "code", None) != "not_found":
                        break  # No answer. The next turn asks again.
                    known.add(item["id"])
                    continue
                status = outcome_of(result)
                if status is None:
                    continue
                known.add(item["id"])
                lines.append(self._line(item, status, result))
            if known:
                self.ledger.forget(known)
            if not lines:
                return None
            return {"context": "[System note: This is the outcome of earlier changes on the user's phone. "
                               + " ".join(lines) + " Tell the user if it matters for them.]"}
        except Exception as error:
            logger.warning("Agentic Agency could not read a late phone outcome: %s", type(error).__name__)
            return None

    @staticmethod
    def _line(item, status, result):
        text = "Request %s, %s: %s" % (item["id"][:8], item.get("service"), LATE.get(status) or "not saved (" + status + ")")
        entries = result.get("results")
        ids = [entry["id"] for entry in entries if isinstance(entry, dict) and isinstance(entry.get("id"), str)
               and ENTRY_ID.fullmatch(entry["id"])] if isinstance(entries, list) else []
        count = result.get("other_account_count")
        if status == "limit" and type(count) is int and count > 0:
            what = "place alerts" if item.get("service") == "location" else "alarms"
            text += ", %d of the %s belong to another account, and only the user can delete those" % (count, what)
        return text + (", ids " + ", ".join(ids) if ids and status == "saved" else "") + "."
