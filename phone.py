"""Registers the tools for the phone data that a phone turned on."""

import json
import logging
from pathlib import Path
import threading

from .delivery import atomic_json, diagnostic, private_dir
from .phone_alarms import PhoneAlarms
from .phone_calendar import PhoneCalendar
from .phone_changes import ChangeLedger, LateOutcomes
from .phone_contacts import PhoneContacts
from .phone_events import PhoneTasks, register_events
from .phone_health import PhoneHealth
from .phone_location import PhoneLocation
from .phone_place_alerts import PhonePlaceAlerts
from .phone_reminders import PhoneReminders
from .phone_service import Companion, CompanionError, level_of
from .profile import sender

logger = logging.getLogger(__name__)

PROBE_TIMEOUT = 1
TOOLS = (PhoneHealth, PhoneLocation, PhonePlaceAlerts, PhoneCalendar, PhoneReminders, PhoneContacts, PhoneAlarms)
SERVICES = tuple(tool for tool in TOOLS if tool.ready)


class PhoneTools:
    """Registers a tool when a phone turned on one of its capabilities for the first time.

    Until then the model does not see it. Hermes keeps the tools of a running chat, also when a
    `check_fn` changes its answer, but it adds a newly registered tool. So a tool is registered
    late, and a marker file keeps it for the next start.
    """

    def __init__(self, ctx, config, home, *, companion=None, services=SERVICES):
        self.ctx = ctx
        self.root = Path(home) / "agentic_agency"
        self.marker = self.root / "phone_data.json"
        self.companion = companion or Companion(config, sender(ctx))
        self.ledger = ChangeLedger(self.root)
        self._lock = threading.Lock()
        self._waiting = {service.key(): service for service in services}
        self._handles = []
        self._on = set()

    def start(self):
        for name in self._marked():
            self._turn_on(name)

    def probe(self):
        """One short call to the companion, until each tool is registered."""
        if not self._waiting:
            return
        try:
            levels = self.companion.levels(timeout=PROBE_TIMEOUT)
        except CompanionError:
            return
        for name, service in list(self._waiting.items()):
            if any(level_of(levels, service.name, capability) in ("ask", "allow") for capability in service.capabilities):
                self._turn_on(name, mark=True)

    def _marked(self):
        """The tools that were on before. The first version wrote {"enabled": true} for Health."""
        try:
            value = json.loads(self.marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(value, dict):
            return []
        names = value.get("services", ["health"] if value.get("enabled") is True else [])
        return [name for name in names if isinstance(name, str)] if isinstance(names, list) else []

    def _turn_on(self, name, *, mark=False):
        with self._lock:
            service = self._waiting.pop(name, None)  # After a failure too: one warning, not one for each heartbeat.
            if service is None:
                return
            try:
                if mark:
                    private_dir(self.root)
                    atomic_json(self.marker, {"services": sorted({name, *self._marked()})})
                self._handles.append(self.ctx.register_tool(
                    service.schema["name"], "agentic_agency", service.schema, service(self.ctx, self.companion, ledger=self.ledger),
                    description=service.schema["description"]))
            except Exception as error:
                logger.warning("Agentic Agency phone data tool unavailable: %s", type(error).__name__)
                return
        self._on.add(name)
        diagnostic("phone.tool_registered", service=name)

    def has(self, name):
        """True when the model can use this tool."""
        return name in self._on

    def stop(self, **kwargs):
        with self._lock:
            handles, self._handles, self._waiting, self._on = self._handles, [], {}, set()
        for handle in handles:
            try:
                handle.dispose()
            except Exception:
                pass


def register_phone(ctx, config, home, deliveries=None):
    """None on a host that cannot ask an app window (Hermes before 1.1.1)."""
    if not all(callable(getattr(ctx, name, None)) for name in ("request_client", "register_tool", "on_unload")):
        return None
    tools = PhoneTools(ctx, config, home)
    ctx.on_unload(tools.stop)
    if PhonePlaceAlerts.ready:
        register_events(ctx, PhoneTasks(tools.root), deliveries)
    tools.start()
    if callable(getattr(ctx, "register_hook", None)):
        ctx.register_hook("pre_llm_call", LateOutcomes(tools.ledger, tools.companion).pre_llm_call)
    return tools
