"""The `phone_alarms` tool: set, list and delete alarms and timers of the app.

Design: docs/PHONE_DATA_CONTACTS_ALARMS_DESIGN.md, section 2.
"""

from datetime import timedelta, timezone
import re

from .phone_fields import WEEKDAYS, NAME_LIMIT, age_of, given, has_changes, local_now, noted, number, operation, parse_changes, picked, rows_of
from .phone_service import TOOL_SCHEMAS, PhoneService, parse_purpose, sentences_for

MAX_CHANGES = 5
MAX_ALARMS = 50
MAX_TIMER = 24 * 60 * 60
FRESH_SECONDS = 5 * 60
CLOCK = re.compile(r"(\d|[01]\d|2[0-3]):([0-5]\d)\Z", re.ASCII)
LAST_ZONE = timezone(timedelta(hours=-12))

# Only for changes, next to the common ones. Somebody can rely on an alarm, so they are clear.
CHANGE_SENTENCES = {
    "queued": "The alarm is NOT set yet. The phone did not answer. The user must open the app to be sure. Tell the user this now. "
              "Do not call the tool again for this.",
    "waiting": "The alarm is NOT set yet. The question waits in the app until the user answers it. Tell the user this now. "
               "Do not call the tool again for this.",
    "unconfirmed": "The connection to the phone was lost. It is not known if the alarm is set. The user must look in the app. Tell the user this now. "
                   "Do not call the tool again for this.",
    "expired": "The alarm was NOT set: the phone did not answer in time. Tell the user this.",
    "canceled": "The alarm was NOT set: the request was canceled. Tell the user this.",
    "too_late": "The time was over before the phone could set it. Nothing was set. Tell the user this.",
    "limit": "This app has no room for more alarms and timers: the most is 20. Nothing was set and nothing was deleted. "
             "List the alarms and ask the user which one to delete. You can delete it and set the new one in one call.",
    "not_found": "This alarm does not exist, or it rang already. Nothing was changed. List the alarms to get the ids.",
}

OTHER_ACCOUNT = ("Entries with other_account belong to another account of this phone. You cannot see their title or delete them. "
                 "The user can do that in the app, on the page Alarms.")


def alarm_change(fields, now):
    """One entry of `changes`. A timer gets its end here, so the wait for the phone does not make it longer."""
    fields.only("op", "id", "title", "at", "time", "days", "minutes")
    change = operation(fields, without_id=("alarm", "timer"), with_id=("delete",))
    if change["op"] == "delete":
        return change
    title, at, time = fields.filled("title", NAME_LIMIT), fields.point("at"), fields.filled("time", 10)
    days, minutes = fields.raw.get("days") or None, fields.raw.get("minutes")
    given(change, title=title)
    if change["op"] == "timer":
        if at or time or days:
            raise fields.error("minutes", "is the only time of a timer.")
        length = number(minutes)
        seconds = round(length * 60) if length is not None and 0 < length <= MAX_TIMER else 0
        if not 1 <= seconds <= MAX_TIMER:
            raise fields.error("minutes", "must be a number, at most 1440.")
        return {**change, "seconds": seconds, "ends_at": (now + timedelta(seconds=seconds)).isoformat(timespec="seconds")}
    if minutes is not None:
        raise fields.error("minutes", "is only for a timer.")
    if bool(at) == bool(time or days):
        raise fields.error("at", "is for one alarm, time and days are for a weekly alarm. Give one of both.")
    if at:
        if at.kind != "clock":
            raise fields.error("at", "must be a local time without a zone, 2027-01-08T06:30.")
        # The zone of the phone is not known here. It is only sure when the time is over everywhere. The phone checks again.
        if at.at.replace(tzinfo=LAST_ZONE) < now:
            raise fields.error("at", "is in the past.")
        return {**change, "at": at.text}
    match = CLOCK.fullmatch(time or "")
    if not match:
        raise fields.error("time", "must be a time such as 06:30.")
    chosen = {day.strip().upper() if isinstance(day, str) else None for day in days} if isinstance(days, list) else set()
    if not chosen or not chosen <= set(WEEKDAYS):
        raise fields.error("days", "must be a list of " + ", ".join(WEEKDAYS) + ". For one alarm use at.")
    return {**change, "time": match.group(1).zfill(2) + ":" + match.group(2), "days": [day for day in WEEKDAYS if day in chosen]}


def parse_alarms(raw, now):
    purpose = parse_purpose(raw)
    if not has_changes(raw):
        return purpose, {}, None
    return purpose, {"changes": parse_changes(raw, MAX_CHANGES, lambda fields: alarm_change(fields, now))}, None


class PhoneAlarms(PhoneService):
    ready = True
    name = "alarms"
    capabilities = ("change",)
    schema = TOOL_SCHEMAS["phone_alarms"]
    sentences = sentences_for("alarms and timers")
    live_statuses = ("ok", "no_data", "denied", "no_access", "paused")
    change_sentences = {**PhoneService.change_sentences, **CHANGE_SENTENCES}
    entries = "alarms"
    now = staticmethod(local_now)

    def parse(self, raw):
        return parse_alarms(raw, self.now())

    def copy_query(self, args):
        return {}

    def is_fresh(self, copy, args):
        """There is no copy. The answer to this question is new."""
        age = age_of(copy)
        return age is not None and age <= FRESH_SECONDS

    def result(self, data, args, extra, source, *, stale=False):
        """"No alarm" is an answer too, so an empty list is `ok`."""
        alarms = []
        for row in rows_of(data.get("alarms"))[:MAX_ALARMS]:
            alarm = picked(row, ("id", "kind", "title", "at", "time", "ends_at"), ("other_account",))
            if isinstance(row.get("days"), list):
                alarm["days"] = [day for day in WEEKDAYS if day in row["days"]]
            alarms.append(alarm)
        note = "These are only the alarms of this app. The tool cannot see the alarms of the Clock app."
        if not alarms:
            note = "This app has no alarm and no timer. The user can have alarms in the Clock app: the tool cannot see them."
        notes = [note, OTHER_ACCOUNT] if any(alarm.get("other_account") for alarm in alarms) else [note]
        return noted({"status": "ok", "source": source, "alarms": alarms}, notes)

    def change_result(self, data, args):
        result = super().change_result(data, args)
        count = data.get("other_account_count")
        if result["status"] == "limit" and type(count) is int and 0 < count <= MAX_ALARMS:
            result["other_account_count"] = count
            result["note"] += " %d of them belong to another account. Only the user can delete those, in the app on the page Alarms." % count
        return result
