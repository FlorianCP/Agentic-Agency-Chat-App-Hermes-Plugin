"""The `phone_calendar` tool: read and change the events of the user.

Design: docs/PHONE_DATA_CALENDAR_REMINDERS_DESIGN.md.
"""

from datetime import date, timedelta
from zoneinfo import ZoneInfo

from .phone_fields import (FOREIGN, NAME_LIMIT, NOTES_LIMIT, TITLE_LIMIT, Fields, add_age, age_of, fitting, given, has_changes, head,
                           local_now, matches, noted, number, operation, parse_changes, picked, rows_of)
from .phone_service import DO_NOT_REPEAT, TOOL_SCHEMAS, PhoneService, parse_purpose, sentences_for

FRESH_SECONDS = 12 * 60 * 60
MAX_DAYS = 92
MAX_CHANGES = 10
MAX_ALERT = 4 * 7 * 24 * 60  # Minutes.
EVENT_TEXTS = ("id", "title", "start", "end", "calendar", "location")
EVENT_FLAGS = ("repeats", "from_others", "tentative", "can_change")
DETAILS = ("notes", "url", "guests", "organizer")
CHANGE_FIELDS = ("op", "id", "span", "title", "start", "end", "time_zone", "location", "notes", "calendar", "repeat", "alert_minutes")


def alert_minutes(fields):
    value = fields.raw.get("alert_minutes")
    if value is None or value == "":
        return value
    if number(value) is None or not 0 <= value <= MAX_ALERT or value != int(value):
        raise fields.error("alert_minutes", "must be a whole number from 0 to %d." % MAX_ALERT)
    return int(value)


def event_change(fields):
    """One entry of `changes`. The phone checks what needs the calendar."""
    fields.only(*CHANGE_FIELDS)
    change = operation(fields, without_id=("add",), with_id=("change", "delete"))
    new = change["op"] == "add"
    span = fields.one_of("span", ("this", "future"))
    if span and not new:
        change["span"] = span
    if change["op"] == "delete":
        return change
    title, start, end = fields.text("title", TITLE_LIMIT), fields.point("start"), fields.point("end")
    if title == "" or (new and title is None):
        raise fields.error("title", "is missing.")
    if new and not start:
        raise fields.error("start", "is missing.")
    if not new and "" in (start, end):
        raise fields.error("start" if start == "" else "end", "cannot be empty.")
    if start and end:
        if (start.kind == "day") != (end.kind == "day"):
            raise fields.error("end", "must have the same form as start.")
        if start.kind == end.kind and end.at < start.at:
            raise fields.error("end", "must not be before start.")
    zone = fields.filled("time_zone", 100)
    if zone:
        try:
            ZoneInfo(zone)
        except (ValueError, OSError):
            raise fields.error("time_zone", "must be an IANA name, for example America/New_York.") from None
        if not (start or end):
            raise fields.error("time_zone", "needs start or end.")
    before = len(change)
    given(change, title=title, start=start.text if start else None, end=end.text if end else None, time_zone=zone,
          location=fields.text("location", TITLE_LIMIT), notes=fields.text("notes", NOTES_LIMIT, lines=True),
          calendar=fields.filled("calendar", NAME_LIMIT), repeat=fields.rule("repeat"), alert_minutes=alert_minutes(fields))
    if new:
        return {name: value for name, value in change.items() if value != ""}
    if len(change) == before:
        raise ValueError(fields.label.rstrip(".") + " changes nothing.")
    return change


def parse_calendar(raw, now):
    """(purpose, args, True when the asked range was too long)."""
    purpose = parse_purpose(raw)
    if has_changes(raw, "start", "end", "query", "details"):
        return purpose, {"changes": parse_changes(raw, MAX_CHANGES, event_change)}, False
    fields = Fields(raw)
    start = fields.day("start") or now.date()
    end = fields.day("end") or start + timedelta(days=6)
    if end < start:
        raise ValueError("end must not be before start.")
    last = start + timedelta(days=MAX_DAYS - 1)
    args = given({"start": start.isoformat(), "end": min(end, last).isoformat()}, query=fields.filled("query", NAME_LIMIT))
    if raw.get("details") is True:
        args["details"] = True
    return purpose, args, end > last


def event_row(event, details):
    row = picked(event, EVENT_TEXTS, EVENT_FLAGS)
    if details:
        row.update(picked(event, ("notes",), limit=NOTES_LIMIT), **picked(event, ("url", "organizer")))
        guests = [picked(guest, ("name", "answer")) for guest in rows_of(event.get("guests"))[:30]]
        if guests:
            row["guests"] = guests
    return row


def range_of(data):
    """The days that the answer covers, or None."""
    days = data.get("range")
    try:
        return date.fromisoformat(days["start"]), date.fromisoformat(days["end"])
    except (TypeError, KeyError, ValueError):
        return None


class PhoneCalendar(PhoneService):
    ready = True
    name = "calendar"
    capabilities = ("read", "change")
    schema = TOOL_SCHEMAS["phone_calendar"]
    sentences = sentences_for(
        "calendar access",
        no_access="iOS does not give the app full access to the calendar. The user can choose Full Access in iOS Settings: Apps, this app, "
                  "Calendars. With Add Events Only, new events still work, but reading and changing do not." + DO_NOT_REPEAT)
    live_statuses = ("ok", "no_data", "denied", "no_access", "paused")
    entries = "events"
    now = staticmethod(local_now)

    def parse(self, raw):
        return parse_calendar(raw, self.now())

    def capability(self, args):
        return "change" if "changes" in args else "read"

    def copy_query(self, args):
        """Without the search word: the companion needs only the days."""
        return {"start": args["start"], "end": args["end"]}

    def is_fresh(self, copy, args):
        age, days = age_of(copy), range_of(copy)
        return (age is not None and age <= FRESH_SECONDS and days is not None
                and days[0] <= date.fromisoformat(args["start"]) and date.fromisoformat(args["end"]) <= days[1]
                and (not args.get("details") or copy.get("details") is True))

    def result(self, data, args, extra, source, *, stale=False):
        events = [event_row(event, args.get("details")) for event in rows_of(data.get("events"))]
        if source == "copy" and args.get("query"):
            events = [event for event in events if matches(args["query"], *event.values(), *(guest.get("name") for guest in event.get("guests", ())))]
        events, cut = fitting(events)
        result, notes = head(data, "ok" if events else "no_data", source), []
        add_age(result, data, stale, notes)
        result["range"] = {"start": args["start"], "end": args["end"]}
        days = range_of(data)
        if days:
            start, end = max(args["start"], days[0].isoformat()), min(args["end"], days[1].isoformat())
            if (start, end) != (args["start"], args["end"]) and start <= end:
                result["range"] = {"start": start, "end": end}
                notes.append("Only the days in range are known. Say this.")
        if extra:
            notes.append("One call reads at most %d days. Later days are missing." % MAX_DAYS)
        if cut or data.get("truncated") is True:
            result["truncated"] = True
            notes.append("There are more events. Read fewer days to get all of them.")
        if source == "copy" and args.get("details") and data.get("details") is not True:
            notes.append("Notes, links and guests are missing, because the phone did not answer.")
        if events:
            result["events"] = events
            notes.append(FOREIGN)
        else:
            notes.append("No event was found in these days.")
        return noted(result, notes)
