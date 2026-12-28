"""The `phone_reminders` tool: read and change the reminders of the user.

Design: docs/PHONE_DATA_CALENDAR_REMINDERS_DESIGN.md.
"""

from .phone_fields import (FOREIGN, NAME_LIMIT, NOTES_LIMIT, TITLE_LIMIT, Fields, add_age, age_of, change_notes, fitting, folded, given,
                           has_changes, head, matches, noted, operation, parse_changes, picked, rows_of)
from .phone_service import TOOL_SCHEMAS, PhoneService, parse_purpose, sentences_for

FRESH_SECONDS = 12 * 60 * 60
MAX_CHANGES = 20
PLACE_LIMIT = 100
CHANGE_FIELDS = ("op", "id", "title", "due", "list", "notes", "priority", "repeat", "place", "address", "when")


def reminder_change(fields):
    """One entry of `changes`. The phone checks what the reminder has already."""
    fields.only(*CHANGE_FIELDS)
    change = operation(fields, without_id=("add",), with_id=("change", "complete", "delete"))
    if change["op"] in ("complete", "delete"):
        return change
    new = change["op"] == "add"
    title, due, repeat = fields.text("title", TITLE_LIMIT), fields.point("due"), fields.rule("repeat")
    if title == "" or (new and title is None):
        raise fields.error("title", "is missing.")
    place, address = fields.text("place", PLACE_LIMIT), fields.text("address", TITLE_LIMIT)
    when = fields.one_of("when", ("arrive", "leave"))
    if place or address:
        if due or repeat:
            raise fields.error("place", "and a time do not go together. Use two reminders, or only one of them.")
        # An empty text next to the other one means "not given".
        place, address = place or None, address or None
    elif when and (new or "" in (place, address)):
        raise fields.error("when", "needs place or address.")
    if new and repeat and not due:
        raise fields.error("repeat", "needs due.")
    before = len(change)
    given(change, title=title, due=due.text if due else due, list=fields.filled("list", NAME_LIMIT),
          notes=fields.text("notes", NOTES_LIMIT, lines=True), priority=fields.one_of("priority", ("none", "low", "medium", "high")),
          repeat=repeat, place=place, address=address, when=when)
    if new:
        return {name: value for name, value in change.items() if value != ""}
    if len(change) == before:
        raise ValueError(fields.label.rstrip(".") + " changes nothing.")
    return change


def parse_reminders(raw):
    purpose = parse_purpose(raw)
    if has_changes(raw, "list", "query", "due_by", "done_since"):
        return purpose, {"changes": parse_changes(raw, MAX_CHANGES, reminder_change)}, None
    fields = Fields(raw)
    due_by, done_since = fields.day("due_by"), fields.day("done_since")
    return purpose, given({}, list=fields.filled("list", NAME_LIMIT), query=fields.filled("query", NAME_LIMIT),
                          due_by=due_by and due_by.isoformat(), done_since=done_since and done_since.isoformat()), None


def in_list(name, wanted):
    """Two lists with one name have the account behind it: "Home (iCloud)"."""
    name, wanted = folded(name), folded(wanted)
    return wanted in (name, name.rpartition(" (")[0])


def knows_list(data, wanted):
    return any(in_list(row.get("list", ""), wanted) for row in rows_of(data.get("reminders")))


class PhoneReminders(PhoneService):
    ready = True
    name = "reminders"
    capabilities = ("read", "change")
    schema = TOOL_SCHEMAS["phone_reminders"]
    sentences = sentences_for("reminders access")
    live_statuses = ("ok", "no_data", "denied", "no_access", "paused", "invalid_arguments")
    entries = "reminders"

    def parse(self, raw):
        return parse_reminders(raw)

    def capability(self, args):
        return "change" if "changes" in args else "read"

    def copy_query(self, args):
        """Without the list and the search word: the companion needs only the days."""
        return {name: args[name] for name in ("due_by", "done_since") if name in args}

    def is_fresh(self, copy, args):
        age = age_of(copy)
        return age is not None and age <= FRESH_SECONDS

    def can_answer(self, copy, args):
        """The copy has no empty lists. So a list that is not in it is empty, or it does not exist."""
        return "list" not in args or knows_list(copy, args["list"])

    def result(self, data, args, extra, source, *, stale=False):
        if data.get("unknown_list") is True:  # The answer of the phone, through the companion.
            data = {"status": "invalid_arguments", "problem": "list", "names": data.get("names")}
        if data["status"] == "invalid_arguments":  # Only the phone knows the names of the lists.
            return change_notes({"status": "invalid_arguments", "note": "Nothing was read."}, data)
        is_known = source == "phone" or "list" not in args or knows_list(data, args["list"])
        rows = [picked(row, ("id", "title", "due", "list", "priority", "place", "when", "done"), ("repeats",))
                | picked(row, ("notes",), limit=NOTES_LIMIT) for row in rows_of(data.get("reminders"))]
        if source == "copy":
            rows = [row for row in rows if ("list" not in args or in_list(row.get("list", ""), args["list"]))
                    and ("query" not in args or matches(args["query"], row.get("title"), row.get("notes")))]
        rows, cut = fitting(rows)
        result, notes = head(data, "ok" if rows else "no_data", source), []
        add_age(result, data, stale, notes)
        if cut or data.get("truncated") is True:
            result["truncated"] = True
            notes.append("There are more reminders. Use list, query or due_by to get fewer.")
        if source == "copy" and "done_since" not in args:
            notes.append("Notes and places can be missing, because this is a copy.")
        if rows:
            result["reminders"] = rows
            notes.append(FOREIGN)
        elif is_known:
            notes.append("No reminder was found for this.")
        else:
            notes.append("The copy has no open reminder in a list with this name. The list can be empty, or it does not exist. Say this.")
        return noted(result, notes)
