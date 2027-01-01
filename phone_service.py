"""What all phone data tools share: the order of the paths and the calls to the companion.

Order of a read: ask the phone that shows this chat, then read the copy in the companion, then ask the
companion to notify the phone. Order of a change: the phone that shows this chat, then the companion,
where it waits for a phone. A subclass adds one service. Logs hold states and counts only: never a
value, an argument, a date or a purpose.
"""

import json
import logging
from pathlib import Path
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from .channel import _NoRedirect
from .delivery import diagnostic
from .phone_changes import WORD, ChangeLedger, outcome_of
from .phone_fields import change_notes
from .profile import HEADER, sender

logger = logging.getLogger(__name__)

ASK_TIMEOUT = 90
ALLOW_TIMEOUT = 25
REQUEST_WAIT = 60
POLL_SECONDS = 2
CHANGE_TIMEOUT = 120  # Level ask: the user reads a card with details.
QUEUE_WAIT = 25  # Level allow: the phone saves alone, or it does not run.
RESUME_SECONDS = 20
RESUME_TIMEOUT = 5
SEND_SECONDS = 10
NOBODY_SECONDS = 2  # A faster error means that no phone showed or saved the change.
HTTP_TIMEOUT = 5
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_PURPOSE = 500
ROUTES = "/v1/plugin/phone-data/"
LEVELS = ROUTES + "levels"
REQUESTS = ROUTES + "requests"

DO_NOT_REPEAT = " Do not call the tool again for this now."
SENTENCES = {
    "denied": "The user declined this request. Continue without the data." + DO_NOT_REPEAT,
    "needs_user": "The phone did not answer yet. The user must open the app to share the data. Say this in the answer." + DO_NOT_REPEAT,
    "timeout": "The user did not answer the question on the phone in time." + DO_NOT_REPEAT,
    "companion_unreachable": "The host could not reach the companion service that holds the phone data." + DO_NOT_REPEAT,
    "companion_outdated": "The companion service on the host is too old for phone data. The user must update it first. Tell the user this."
                          + DO_NOT_REPEAT,
    "stopped": "The user stopped this turn.",
    "failed": "The phone data could not be read." + DO_NOT_REPEAT,
    "paused": "The user paused access to phone data. Do not ask again in this chat until the user says that it is on.",
    "no_access": "iOS does not allow the app to use this. The user can allow it in iOS Settings." + DO_NOT_REPEAT,
    "changes_off": "Reading is on, but changes are off. Nothing was changed. The user can turn on changes in the settings of the app.",
    "queued": "Not saved yet. The phone did not answer. It will be saved as soon as the phone answers. Tell the user this. "
              "Do not say that it is done, and do not call the tool again for this.",
    "waiting": "Not saved yet. The question waits in the app until the user answers it. Tell the user this. "
               "Do not call the tool again for this.",
    "unconfirmed": "The connection to the phone was lost. It is not known if this was saved. Tell the user this. "
                   "Do not call the tool again for this.",
    "expired": "It was not saved: the phone did not answer in time. Tell the user this.",
    "canceled": "It was not saved: the request was canceled. Tell the user this.",
    "too_late": "The time was over before the phone answered. Nothing was set. Tell the user this.",
    "not_found": "This entry does not exist any more, or the id is wrong. Nothing was changed. Read again to get the ids.",
    "limit": "This is too much for now. Nothing was done. Tell the user this. Do not try again on your own.",
    "unavailable": "The phone could not read this now. Continue without the data." + DO_NOT_REPEAT,
    "locked": "The phone is locked, so iOS does not give this data. The user must unlock the phone first. Tell the user this." + DO_NOT_REPEAT,
    "no_exact": "iOS gives only the approximate position. The user can turn on Precise Location in iOS Settings." + DO_NOT_REPEAT,
    "no_background_access": "iOS does not allow the position when the app is closed. The user can set it to Always in iOS Settings."
                            + DO_NOT_REPEAT,
    "needs_place": "The app does not know this place yet. Ask the user for the address, then call again with place and address.",
}


def sentences_for(access, **more):
    """The shared sentences, the one for "off", and those that only this tool has."""
    return {**SENTENCES, "disabled": "The user has not turned on " + access + ". They can turn it on in the settings of the app."
            + DO_NOT_REPEAT, **more}


# Why a phone has no data for a read. After these an old copy still helps. After the other ones the user or
# iOS does not want the data to be used.
REASONS_WITH_COPY = ("unavailable", "locked", "failed")
REASONS = REASONS_WITH_COPY + ("no_access", "no_exact", "paused", "limit")

# For a change. They replace the sentences above, which are about a read.
CHANGE_SENTENCES = {
    "denied": "The user declined this change. Nothing was changed." + DO_NOT_REPEAT,
    "timeout": "The user did not answer the question on the phone in time. Nothing was changed." + DO_NOT_REPEAT,
    "companion_unreachable": "No phone answered, and the host could not reach the companion service. Nothing was changed. "
                             "Tell the user this." + DO_NOT_REPEAT,
    "companion_outdated": "No phone answered, and the companion service on the host is too old for phone data. Nothing was changed. "
                          "The user must update it first. Tell the user this." + DO_NOT_REPEAT,
    "failed": "The phone could not save this. Nothing was changed. Tell the user this." + DO_NOT_REPEAT,
    "no_data": "The phone found nothing for these values. Nothing was changed. index is the entry in changes, from 0.",
    "read_only": "This entry cannot be changed. Nothing was changed.",
    "invalid_arguments": "These values are not possible. Nothing was changed. index is the entry in changes, from 0, and problem the field.",
    "request_open": "An earlier question about this still waits in the app, so this change was not sent. Nothing was changed. "
                    "The user must answer the earlier question first. Tell the user this." + DO_NOT_REPEAT,
}
# The limit of this plugin and of the companion. The phone has its own ones, with other sentences.
TOO_MANY = {"status": "limit", "note": SENTENCES["limit"]}
REPEATED = "It was there already. Nothing was added again."
CHANGED_SINCE = "The entry changed since you read it. Nothing was changed. Read it again first."
MAYBE_SAVED = " The connection to the phone was lost, so it can also be saved already."

LEVELS_BY_RANK = ("off", "ask", "allow")

# A copy of contracts/phone-tool-schemas.json. A test keeps both identical.
TOOL_SCHEMAS = json.loads(Path(__file__).with_name("phone_tool_schemas.json").read_text(encoding="utf-8"))


OUTDATED = "companion_outdated"  # Also the status for the model.


class CompanionError(Exception):
    """`code` is the error word of the companion, or None when it did not answer correctly. OUTDATED: it does
    not know the route. `refused`: it is sure that the companion did not take the request."""
    def __init__(self, code=None, *, refused=None):
        super().__init__(code or "unreachable")
        self.code = code
        self.refused = code is not None if refused is None else refused


class Companion:
    def __init__(self, config, profile="default"):
        self.url = config["bff_url"].rstrip("/")
        self.headers = {"Authorization": "Bearer " + config["secret"], "Content-Type": "application/json", HEADER: profile}
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def call(self, path, body=None, *, timeout=HTTP_TIMEOUT):
        data = None if body is None else json.dumps(body, allow_nan=False).encode()
        request = urllib.request.Request(self.url + path, data=data, method="GET" if data is None else "POST", headers=self.headers)
        try:
            with self.opener.open(request, timeout=timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
            value = json.loads(raw) if len(raw) <= MAX_RESPONSE_BYTES else None
        except urllib.error.HTTPError as error:
            code = None
            with error:  # The error holds the response open.
                if error.code in (404, 409):
                    try:
                        code = json.loads(error.read(4096)).get("error")
                    except (ValueError, OSError, AttributeError):
                        # Each version with this route has an error word. Without one the route is missing.
                        code = OUTDATED if error.code == 404 else None
            raise CompanionError(code, refused=400 <= error.code < 500) from None
        except (OSError, ValueError) as error:
            # Without a connection nothing was sent. After a lost answer nobody knows.
            raise CompanionError(refused=isinstance(getattr(error, "reason", error), ConnectionRefusedError)) from None
        if not isinstance(value, dict):
            raise CompanionError()
        return value

    def access(self, *, timeout=HTTP_TIMEOUT):
        """({service: {capability: level}}, paused), in one call for all services."""
        answer = self.call(LEVELS, timeout=timeout)
        levels = answer.get("levels")
        if not isinstance(levels, dict):
            raise CompanionError()
        return levels, answer.get("paused") is True

    def levels(self, *, timeout=HTTP_TIMEOUT):
        return self.access(timeout=timeout)[0]

    def read(self, service, query, request_id=None, reader=None):
        """`reader` names the task or the chat for the activity list of the user. It is only for the copy."""
        query = {**query, "request_id": request_id} if request_id else {**query, **(reader or {})}
        return self.call(ROUTES + service + "?" + urllib.parse.urlencode(query))

    def request(self, body):
        return self.call(REQUESTS, body)

    def request_result(self, request_id, *, timeout=HTTP_TIMEOUT):
        return self.call(REQUESTS + "/" + urllib.parse.quote(request_id, safe=""), timeout=timeout)


MAX_SOURCE_SESSION = 200  # The key service drops a longer id. Phone data takes 256, so 200 fits both.


def source_field(session_id):
    """`{"source_session_id": ...}`, or {} when the companion cannot use the id."""
    if isinstance(session_id, str) and 0 < len(session_id) <= MAX_SOURCE_SESSION and all(33 <= ord(char) <= 126 for char in session_id):
        return {"source_session_id": session_id}
    return {}


def level_of(levels, service, capability):
    """A service or a capability that the companion does not name is off."""
    service = levels.get(service)
    return service.get(capability, "off") if isinstance(service, dict) else "off"


def stricter(*levels):
    """The strictest level. An unknown one is off."""
    return min((level if level in LEVELS_BY_RANK else "off" for level in levels), key=LEVELS_BY_RANK.index)


def _stopped():
    """True after the user pressed Stop: then the phone must not get a notification."""
    try:
        from tools import context
        if context.is_interrupted():
            return True
        # The end of the turn clears the interrupt. This mark stays for a call that Hermes gave up.
        gone = context.call_abandoned.get() if hasattr(context, "call_abandoned") else None
        return gone is not None and gone.is_set()
    except Exception:
        return False


def parse_purpose(raw):
    """The sentence for the user, or ValueError with a sentence for the model."""
    if not isinstance(raw, dict):
        raise ValueError("The arguments must be an object.")
    purpose = " ".join(raw["purpose"].split()) if isinstance(raw.get("purpose"), str) else ""
    if not 0 < len(purpose) <= MAX_PURPOSE:
        raise ValueError("purpose must be one short sentence.")
    return purpose


class PhoneService:
    """One tool for one kind of phone data. A subclass sets the fields and the methods below. A call with
    `changes` in its arguments is a change: `change` runs it, and the subclass can add to `change_result`."""

    ready = False  # Hermes gets the tool only when all its parts work. Then also list it in plugin.yaml.
    name = ""  # In the messages and routes. Two tools can use one service.
    # Each capability has its own level, and the tool appears when one of them is on. The first one is the
    # main one: it controls the copy.
    capabilities = ("read",)
    has_copy = True  # False: only the phone knows the answer.
    unnamed = False  # True: messages do not name the main capability. Only Health, the oldest service.
    schema = {}  # Its "name" is the name of the tool.
    sentences = SENTENCES  # Add at least "disabled".
    live_statuses = ("ok", "no_data", "denied", "paused")  # Answers of an open app that end the call.
    change_sentences = CHANGE_SENTENCES
    # What a phone answers to a change. Another word is `unconfirmed`.
    change_statuses = ("saved", "denied", "paused", "no_access", "not_found", "read_only", "invalid_arguments", "failed",
                       "no_data", "needs_place", "no_background_access", "no_exact", "too_late", "limit")
    entries = "rows"  # The list in the result that the log counts.

    def parse(self, raw):
        """(purpose, args for the phone, a value that only `result` gets). ValueError: a sentence for the model."""
        raise NotImplementedError

    def capability(self, args):
        """The capability that this call needs."""
        return self.capabilities[0]

    def settled(self, args, extra, levels, session_id):
        """The arguments for the phone, when they depend on the levels. The model does not see the levels."""
        return args

    def needs(self, args):
        """All capabilities that this call needs. The strictest level counts."""
        return (self.capability(args),)

    def live_timeout(self, level, args):
        return ALLOW_TIMEOUT if level == "allow" else ASK_TIMEOUT

    def copy_query(self, args):
        """The query of the read route. The companion part of the service defines it."""
        raise NotImplementedError

    def is_fresh(self, copy, args):
        """True when the copy answers this call without a notification."""
        raise NotImplementedError

    def can_answer(self, copy, args):
        """False when only the phone can answer this, also when the copy is fresh."""
        return True

    def result(self, data, args, extra, source, *, stale=False):
        """The tool result. `source` is "phone" or "copy". The status of `data` is ok or no_data, or another
        one of `live_statuses` that has no sentence."""
        raise NotImplementedError

    @classmethod
    def key(cls):
        """The name of the tool in the marker file: `phone_health` is "health"."""
        return cls.schema["name"].removeprefix("phone_")

    def __init__(self, ctx, companion, *, ledger=None, clock=time.monotonic, sleep=time.sleep, stopped=_stopped):
        self.ctx = ctx
        self.companion = companion
        self.ledger = ledger or ChangeLedger()
        self.clock, self.sleep, self.stopped = clock, sleep, stopped

    def __call__(self, args=None, session_id=None, **kwargs):
        source = None
        try:
            try:
                call = self.parse(args)
            except ValueError as error:
                result = {"status": "invalid_arguments", "note": str(error)}
            else:
                result, source = self._run(*call, session_id)
        except Exception as error:
            logger.warning("Agentic Agency phone data failed: %s", type(error).__name__)
            result = self.plain("failed")
        diagnostic("phone.tool_finished", session_id=session_id, service=self.name, status=result["status"],
                   source=source, stale=result.get("stale", False), row_count=len(result.get(self.entries) or result.get("results") or ()))
        return json.dumps(result, ensure_ascii=False, separators=(",", ":"))

    def plain(self, status):
        return {"status": status, "note": self.sentences[status]}

    def _finish(self, data, args, extra, source, *, stale=False):
        if data["status"] not in ("ok", "no_data") and data["status"] in self.sentences:
            return self.plain(data["status"])
        return self.result(data, args, extra, source, stale=stale)

    def _run(self, purpose, args, extra, session_id):
        paused, unreachable = False, "companion_unreachable"
        try:
            levels, paused = self.companion.access()
            args = self.settled(args, extra, levels, session_id)
            level = stricter(*(level_of(levels, self.name, name) for name in self.needs(args)))
            copy_level = level_of(levels, self.name, self.capabilities[0])
        except CompanionError as error:
            level = copy_level = None
            unreachable = OUTDATED if error.code == OUTDATED else unreachable
        if paused:
            return self.plain("paused"), None
        if level == "off":
            main_only = self.capabilities[0] in self.needs(args)
            return self.plain("disabled" if main_only or copy_level == "off" or not args.get("changes") else "changes_off"), None
        if args.get("changes"):
            return self.change(purpose, args, level, session_id)

        limit = self.live_timeout(level, args)
        answer, waited = self._live(purpose, args, session_id, limit)
        if answer is not None:
            return self._finish(answer, args, extra, "phone"), "phone"
        if self.stopped():
            return self.plain("stopped"), None
        if level != "allow" and waited:
            # The question was on the screen. A notification would ask the same again.
            return self.plain("timeout"), None
        if level is None:
            return self.plain(unreachable), None

        try:
            if copy_level == "allow" and self.has_copy:
                copy = self.companion.read(self.name, self.copy_query(args), reader=self._reader(session_id))
                if copy.get("status") in ("ok", "no_data") and self.is_fresh(copy, args) and self.can_answer(copy, args):
                    return self._finish(copy, args, extra, "copy"), "copy"
            else:
                copy = None
            return self._ask_companion(purpose, args, extra, copy, session_id)
        except CompanionError as error:
            return self.plain(error.code if error.code in ("disabled", "paused", OUTDATED) else "companion_unreachable"), None

    def _reader(self, session_id):
        """Who reads the copy: the scheduled task, or the chat. Each with its assistant."""
        source = source_field(session_id)
        try:
            job = self.ctx.current_cron_execution()
            if job is not None and job.job_id:
                return {"job_id": str(job.job_id), "job_name": str(job.job_name or "")[:200], "profile": sender(self.ctx), **source}
        except Exception:
            pass  # An older host.
        return {"session_id": session_id, "profile": sender(self.ctx), **source} if isinstance(session_id, str) and session_id else {}

    def _message(self, purpose, args, session_id=None):
        # Only companion requests name the session. Live questions to an open app do not.
        message = {"v": 1, "service": self.name, "purpose": purpose, "args": args, "profile": sender(self.ctx), **source_field(session_id)}
        capability = self.capability(args)
        if not self.unnamed or capability != self.capabilities[0]:
            message["capability"] = capability
        return message

    def _live(self, purpose, args, session_id, limit):
        """(answer, False), or (None, True) when a phone let the whole time pass."""
        if not isinstance(session_id, str) or not session_id:
            return None, False
        started = self.clock()
        try:
            answer = self.ctx.request_client(session_id, "device.query", {
                **self._message(purpose, args), "request_id": uuid.uuid4().hex}, timeout=limit)
        except Exception:
            # No viewer, every viewer declined, the turn was stopped, or the time is over.
            return None, self.clock() - started >= limit - 1
        known = isinstance(answer, dict) and answer.get("service") == self.name and answer.get("status") in self.live_statuses
        return (answer if known else None), False

    def _ask_companion(self, purpose, args, extra, copy, session_id):
        """Notify the phone and wait a moment. Then use the best data that there is."""
        message = self._message(purpose, args, session_id)
        if not self.unnamed and "session_id" in self._reader(session_id):
            message["user_asked"] = True  # A chat, not a scheduled task: the phone can get more silent pushes.
        try:
            request = self.companion.request(message)
            request_id = request["request_id"]
        except CompanionError as error:
            if error.code != "request_open":
                raise
            # Another question of the assistant still waits on the phone. An old copy is better than nothing.
            return self._copy_or_nothing(copy, args, extra)
        except KeyError:
            raise CompanionError() from None
        if request.get("notification") == "skipped":
            return self._copy_or_nothing(copy, args, extra)  # The phone got enough pushes, so nothing will wake it.
        state, reason, deadline = "pending", None, self.clock() + REQUEST_WAIT
        while state == "pending" and self.clock() < deadline:
            self.sleep(POLL_SECONDS)
            if self.stopped():
                return self.plain("stopped"), None
            try:
                answer = self.companion.request_result(request_id)
            except CompanionError:
                continue  # A restart of the companion must not end the wait.
            # An open request has the reason of one phone, while another one can still answer.
            state = answer.get("status")
            reason = answer.get("reason") if state == "pending" else state
        if state in ("denied", "canceled"):
            return self.plain("denied" if state == "denied" else "paused"), None
        if state == "answered":
            copy = self.companion.read(self.name, self.copy_query(args), request_id)
        if copy is not None and copy.get("status") == "disabled":
            return self.plain("disabled"), None  # The user turned it off during the wait.
        if reason in REASONS and reason not in REASONS_WITH_COPY:
            return self.plain(reason), None
        return self._copy_or_nothing(copy, args, extra, reason if reason in REASONS else "needs_user")

    def _copy_or_nothing(self, copy, args, extra, otherwise="needs_user"):
        if copy is None or copy.get("status") not in ("ok", "no_data"):
            return self.plain(otherwise), None
        return self._finish(copy, args, extra, "copy", stale=not self.is_fresh(copy, args)), "copy"

    # MARK: Changes. One `request_id` on all paths: the phone never saves the same id twice.

    def change(self, purpose, args, level, session_id):
        """(result, source). `level` is None when the companion does not answer."""
        if not self._take(len(args["changes"])):
            return TOO_MANY, None
        request_id = uuid.uuid4().hex
        body = {**self._message(purpose, args), "request_id": request_id}
        answer, lost, waited = self._change_live(body, session_id, level)
        if answer is not None and answer["status"] != "closed":
            return self._change_finish(answer, args), "phone"
        if self.stopped():
            # A card closes with the turn. Without a card the phone can have saved it.
            return self.plain_change("unconfirmed" if lost and level == "allow" else "stopped"), None
        if waited and not lost and level != "allow":
            return self.plain_change("timeout"), None  # The card was on the screen for the whole time.
        return self._change_wait(body, args, level, session_id, lost)

    def change_result(self, data, args):
        """The tool result for an answer of the phone. A late answer has only ids and words."""
        status, index, problem = data["status"], data.get("index"), data.get("problem")
        result = {"status": status}
        if type(index) is int:
            result["index"] = index
        if isinstance(problem, str) and WORD.fullmatch(problem):
            result["problem"] = problem
        if status != "saved":
            result["note"] = CHANGED_SINCE if status == "failed" and problem == "changed" else self.plain_change(status)["note"]
        elif data.get("repeated") is True:
            result.update(repeated=True, note=REPEATED)
        return change_notes(result, data)

    def plain_change(self, status):
        return {"status": status, "note": self.change_sentences.get(status) or self.sentences[status]}

    def _change_finish(self, data, args):
        if data["status"] not in self.change_statuses:
            return self.plain_change("unconfirmed")
        return self.change_result(data, args)

    def _take(self, count):
        try:
            return self.ledger.take(count)
        except Exception as error:
            # The companion still counts the changes that wait.
            logger.warning("Agentic Agency could not count phone changes: %s", type(error).__name__)
            return True

    def _change_live(self, body, session_id, level):
        """(answer, lost, waited). `lost`: a phone can have saved it, but its answer did not arrive."""
        if not isinstance(session_id, str) or not session_id:
            return None, False, False
        limit = QUEUE_WAIT if level == "allow" else CHANGE_TIMEOUT
        started = self.clock()

        def ask(resume, timeout):
            try:
                answer = self.ctx.request_client(session_id, "device.change", {**body, "resume": resume}, timeout=timeout)
            except Exception:
                return None  # No viewer, every viewer declined, the turn was stopped, or the time is over.
            valid = isinstance(answer, dict) and answer.get("service") == self.name and isinstance(answer.get("status"), str)
            return answer if valid else {"status": "unconfirmed"}

        answer = ask(False, limit)
        elapsed = self.clock() - started
        if answer is not None or elapsed < NOBODY_SECONDS:
            return answer, False, False
        if elapsed >= limit - 1:
            answer = None if self.stopped() else ask(True, RESUME_TIMEOUT)
            return answer, answer is None, True
        # Only the phone that knows the id answers. It can show its card again, so give the user the rest of the time.
        lost_at, end = self.clock(), started + limit + RESUME_SECONDS
        while self.clock() < min(lost_at + RESUME_SECONDS, end) and not self.stopped():
            self.sleep(POLL_SECONDS)
            asked_at = self.clock()
            answer = ask(True, max(RESUME_TIMEOUT, started + limit - asked_at))
            if answer is not None:
                return answer, False, False
            if self.clock() - asked_at >= NOBODY_SECONDS:
                lost_at = self.clock()
        return None, True, False

    def _change_wait(self, body, args, level, session_id, lost):
        """Give the change to the companion, and wait a moment for a phone that wakes up."""
        body = {**body, **source_field(session_id)}  # The live question above sent no session.
        request_id, refusal, sent = None, None, self.clock()
        while request_id is None:
            try:
                answer = self.companion.request(body)
                # At level ask, equal content joins the question that is open already.
                request_id = answer.get("request_id") if isinstance(answer.get("request_id"), str) else body["request_id"]
            except CompanionError as error:
                # The same id never makes a second request, so it is safe to send it again.
                lost = lost or not error.refused
                if error.code is not None or self.clock() - sent >= SEND_SECONDS or self.stopped():
                    refusal = error.code or "companion_unreachable"
                    break
                self.sleep(POLL_SECONDS)
        if refusal is not None:
            if lost:
                self._remember(session_id, body["request_id"])  # The companion can have it.
                return self.plain_change("unconfirmed"), None
            if refusal == "request_open":
                return {"status": "waiting", "note": self.change_sentences["request_open"]}, None
            if refusal == "limit":
                return TOO_MANY, None
            known = refusal in ("disabled", "paused", "too_late", OUTDATED)
            return self.plain_change(refusal if known else "companion_unreachable"), None

        deadline = self.clock() + (QUEUE_WAIT if level == "allow" else REQUEST_WAIT)
        while self.clock() < deadline and not self.stopped():
            self.sleep(POLL_SECONDS)
            try:
                result = self.companion.request_result(request_id)
            except CompanionError:
                continue  # A restart of the companion must not end the wait.
            status = outcome_of(result)
            if status is None:
                continue
            if status in ("expired", "canceled"):
                return self.plain_change("unconfirmed" if lost else status), None
            return self._change_finish({**result, "status": status}, args), "companion"
        self._remember(session_id, request_id)
        waiting = self.plain_change("queued" if level == "allow" else "waiting")
        return {**waiting, "request": request_id[:8], "note": waiting["note"] + (MAYBE_SAVED if lost else "")}, None

    def _remember(self, session_id, request_id):
        """The next turn of this chat gets the outcome."""
        try:
            if isinstance(session_id, str) and session_id:
                self.ledger.wait(session_id, request_id, self.name)
        except Exception as error:
            logger.warning("Agentic Agency could not remember a phone change: %s", type(error).__name__)
