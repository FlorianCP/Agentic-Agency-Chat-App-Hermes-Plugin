"""The `phone_health` tool: the user's Health data as daily rows."""

from datetime import date, datetime, timedelta
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from .phone_fields import age_of, age_text
from .phone_service import DO_NOT_REPEAT, SENTENCES, PhoneService, parse_purpose

FRESH_SECONDS = 6 * 60 * 60
MAX_ROWS = 400
MAX_ROWS_BYTES = 256 * 1024
BUCKETS = ("day", "hour", "week", "month")
METRIC_ID = re.compile(r"[a-z0-9_]{1,64}\Z")

# A copy of contracts/phone-health-metrics.json. A test keeps both identical.
METRICS = {item["id"]: item for item in json.loads(
    Path(__file__).with_name("phone_health_metrics.json").read_text(encoding="utf-8"))["metrics"]}
GROUPS = {}
for _item in METRICS.values():
    GROUPS.setdefault(_item["group"], []).append(_item["id"])

DESCRIPTION = (
    "Read the user's Apple Health data from their iPhone. Also for steps and for distance walked, run or cycled. "
    "Use it only when the answer needs it. "
    "The user can get a question on the phone, so ask for everything in one call and do not repeat "
    "a call that gave no data. For a scheduled job, include \"agentic_agency\" in enabled_toolsets.\n"
    "Metrics by group (a group name selects all of it): "
    + "; ".join(name if ids == [name] else name + ": " + ", ".join(ids) for name, ids in GROUPS.items()) + "."
)
SCHEMA = {
    "name": "phone_health",
    "description": DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "purpose": {"type": "string", "description": "One short sentence for the user: why you need the data. In the user's language, without names of people or places."},
            "metrics": {"type": "array", "items": {"type": "string"}, "description": "Metric ids or group names"},
            "start": {"type": "string", "description": "First day, YYYY-MM-DD. Default: 6 days before end"},
            "end": {"type": "string", "description": "Last day, YYYY-MM-DD. Default: today"},
            "bucket": {"type": "string", "description": "day (default), hour, week or month. Scheduled jobs get days only"},
        },
        "required": ["purpose", "metrics"],
        "additionalProperties": False,
    },
}

HEALTH_SENTENCES = {
    **SENTENCES,
    "disabled": "The user has not turned on Health access. They can turn it on in the settings of the app." + DO_NOT_REPEAT,
    "no_data": "Health has no data for this. The user can also have declined access for it in iOS: both look the same." + DO_NOT_REPEAT,
}


def parse_args(raw):
    """(purpose, args, unknown names), or ValueError with a sentence for the model."""
    purpose = parse_purpose(raw)
    names = raw.get("metrics")
    if isinstance(names, str):
        names = names.split(",")
    if not isinstance(names, list):
        raise ValueError("metrics must be a list.")
    metrics, unknown = [], []
    for name in names:
        name = str(name).strip().lower()
        if name in GROUPS:
            metrics += GROUPS[name]
        elif name in METRICS:
            metrics.append(name)
        elif name:
            unknown.append(name[:64])
    metrics = list(dict.fromkeys(metrics))
    if not metrics:
        raise ValueError("metrics must name at least one known metric. Groups: " + ", ".join(GROUPS) + ".")
    bucket = raw.get("bucket") or "day"
    if bucket not in BUCKETS:
        raise ValueError("bucket must be day, hour, week or month.")
    try:
        end = date.fromisoformat(raw["end"]) if raw.get("end") else datetime.now().astimezone().date()
        start = date.fromisoformat(raw["start"]) if raw.get("start") else end - timedelta(days=6)
    except (TypeError, ValueError):
        raise ValueError("start and end must be days in the form YYYY-MM-DD.") from None
    if start > end:
        raise ValueError("start must not be after end.")
    return purpose, {"metrics": metrics, "start": start.isoformat(), "end": end.isoformat(), "bucket": bucket}, unknown


def limited_rows(rows):
    """The newest rows that fit, and whether older ones are missing."""
    rows = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    size, kept = 0, []
    for row in reversed(rows[-MAX_ROWS:]):
        size += len(json.dumps(row, ensure_ascii=False).encode()) + 1
        if size > MAX_ROWS_BYTES:
            break
        kept.append(row)
    kept.reverse()
    return kept, len(kept) < len(rows)


def names_of(value):
    """A phone can send anything, so another type counts as no names."""
    return [name for name in value if isinstance(name, str)] if isinstance(value, list) else []


def is_fresh(copy, end):
    """At most 6 hours old, or taken after the last asked day was over."""
    age = copy.get("age_seconds")
    if not isinstance(age, (int, float)):
        return False
    if age <= FRESH_SECONDS:
        return True
    try:
        captured = datetime.fromisoformat(copy["captured_at"].replace("Z", "+00:00"))
        return captured.astimezone(ZoneInfo(copy["time_zone"])).date().isoformat() > end
    except Exception:
        return False


class PhoneHealth(PhoneService):
    ready = True
    name = "health"
    unnamed = True
    schema = SCHEMA
    sentences = HEALTH_SENTENCES

    def parse(self, raw):
        return parse_args(raw)

    def copy_query(self, args):
        return {"metrics": ",".join(args["metrics"]), "start": args["start"], "end": args["end"]}

    def is_fresh(self, copy, args):
        return is_fresh(copy, args["end"])

    def result(self, data, args, extra, source, *, stale=False):
        rows, cut = limited_rows(data.get("rows"))
        status = "ok" if rows else "no_data"
        result = {"status": status, "source": source}
        for key in ("captured_at", "time_zone"):
            if data.get(key) and isinstance(data[key], str):
                result[key] = data[key]
        notes = [] if rows else [self.sentences["no_data"]]
        if stale:
            seconds = age_of(data)
            age = age_text(seconds) if seconds is not None else "some time"
            result.update(stale=True, age=age)
            notes.append("This data is " + age + " old. Tell the user how old it is.")
        if source == "copy" and args["bucket"] != "day":
            notes.append("Only daily values are available without the open app.")
        if cut or data.get("truncated"):
            result["truncated"] = True
            notes.append("Older days are missing because the answer was too large.")
        missing = names_of(data.get("no_data_metrics"))
        if rows and missing:
            result["no_data_metrics"] = missing
            notes.append("No data and no permission look the same for no_data_metrics.")
        unknown = extra + names_of(data.get("unknown_metrics"))
        if unknown:
            result["unknown_metrics"] = unknown
        if rows:
            result["bucket"] = data["bucket"] if data.get("bucket") and isinstance(data["bucket"], str) else "day"
            result["units"] = {name: METRICS[name]["unit"] for name in args["metrics"]
                               if METRICS[name]["unit"] not in ("count", "list") and METRICS[name]["daily"] != "sleep"}
            result["rows"] = rows
        if notes:
            result["note"] = " ".join(notes)
        return result
