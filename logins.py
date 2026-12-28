"""Ask the user before the assistant uses a saved login of the Hermes vault.

`pre_tool_call` turns each use of a saved login into the normal Hermes approval. "Always" covers one
login. The first fill after "Save and sign in" runs inside `save_login`, so it does not ask again.
`transform_tool_result` replaces advice that an app user cannot follow.

Hermes can ignore a hook that fails, so each doubt and each error here is a `block`. Logs hold the
error type only: never a website, a user name or a handle.
"""

import contextvars
import hashlib
import importlib.util
import json
import logging
import re
from urllib.parse import urlsplit

from .platform import _app_chat

logger = logging.getLogger(__name__)

TOOL = "browser_vault"
# Hermes 0.21 to 0.22 had one tool for each action.
SINGLE_TOOLS = {TOOL + "_" + action: action for action in ("list", "fill", "save_login", "enter_code", "unlock")}
# These actions use no saved login: they list names, or they ask the user on their own.
FREE_ACTIONS = ("list", "save_login", "unlock")
HOOKS = ("pre_tool_call", "transform_tool_result")
MAX_HOSTS = 3
HOST = re.compile(r"[a-z0-9_.-]{1,253}|\[[0-9a-f:.]{2,45}\]")

PROMPT = "Never ask for a password or code in the chat. Use browser_vault."
UNKNOWN_LOGIN = "This saved login does not exist. Use browser_vault action=list."
UNKNOWN_ACTION = "This browser_vault action is not allowed. Use list, fill, save_login, enter_code or unlock."
LOCKED = "The password manager with this login is locked. Use browser_vault action=unlock, then try again."
FAILED = "The saved login could not be checked, so it was not used. Tell the user and do not try another way."
NEEDS_ALWAYS = ('A scheduled task can use this saved login only after the user chose "Always" for it in a chat. '
                "It was not used. Tell the user and do not try another way.")
ADVICE = "Ask the user to open the app and try again, or to add the login in Settings, Saved logins."
OUTDATED_ADVICE = re.compile(r"hermes vault add|desktop app|desktop \u2192", re.IGNORECASE)
SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def _block(message):
    return {"action": "block", "message": message}


def _host(origin):
    """The website as the browser compares it: ASCII host, and the port when it is not the default."""
    parts = urlsplit(origin)
    host = (parts.hostname or "").lower()
    if ":" in host:
        host = "[" + host + "]"
    elif not host.isascii():
        host = host.encode("idna").decode("ascii")
    if parts.scheme not in ("http", "https") or not HOST.fullmatch(host):
        raise ValueError("invalid origin")
    default = {"http": 80, "https": 443}[parts.scheme]
    return host if parts.port in (None, default) else f"{host}:{parts.port}"


def _websites(origins):
    hosts = list(dict.fromkeys(_host(origin) for origin in origins))
    if not hosts:
        raise ValueError("no origin")
    shown, more = hosts[:MAX_HOSTS], len(hosts) - MAX_HOSTS
    if more > 0:
        return ", ".join(shown) + f" and {more} more"
    return " and ".join(filter(None, (", ".join(shown[:-1]), shown[-1])))


def rule_key(handle, origins):
    """One key for one login on its websites.

    Hermes writes this key into its log and its configuration. A handle can contain the user name, so
    the key is a digest. It includes the websites: a login that moves to another website asks again.
    """
    value = json.dumps([handle, sorted(set(origins))])
    return "saved-login:" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]


def _find(handle):
    """(item, locked) for a handle. The item has no password."""
    from agent.vault_backends import UnlockRequired, backend_for_handle
    backend = backend_for_handle(handle)
    if backend is None:
        return None, False
    if backend.needs_unlock and not backend.is_unlocked():
        return None, True
    try:
        return backend.get_meta(handle), False
    except UnlockRequired:
        return None, True


def _approvals():
    from hermes_cli import config
    load = getattr(config, "load_config_readonly", None) or config.load_config
    return (load() or {}).get("approvals") or {}


def _asks():
    """False when the user turned off all approvals. YAML reads a bare `off` as False."""
    mode = _approvals().get("mode")
    return not (mode is False or str(mode).strip().lower() == "off")


def _scheduled():
    from gateway.session_context import get_session_env
    return str(get_session_env("HERMES_CRON_SESSION", "") or "").strip().lower() in ("1", "true", "yes", "on")


def _always(key):
    """True when "Always" is stored for this key. The session name is no real one, so only that counts."""
    from tools.approval import is_approved
    return is_approved("agentic_agency.logins", "plugin_rule:" + key)


def decide(tool_name, args):
    """The `pre_tool_call` answer: None, an approval for one login, or a block."""
    if tool_name != TOOL and tool_name not in SINGLE_TOOLS:
        return None
    args = args if isinstance(args, dict) else {}
    action = SINGLE_TOOLS.get(tool_name) or args.get("action")
    if action in FREE_ACTIONS:
        return None
    if action not in ("fill", "enter_code"):
        return _block(UNKNOWN_ACTION)
    handle = args.get("handle")
    if action == "enter_code" and not handle:
        return None  # Hermes asks the user for the code. No saved login is used.
    if not isinstance(handle, str) or not handle:
        return _block(UNKNOWN_LOGIN)
    item, locked = _find(handle)
    if locked:
        return _block(LOCKED)
    if item is None:
        return _block(UNKNOWN_LOGIN)
    if action == "fill" and item.kind in ("payment", "address"):
        # Hermes asks before each use of a card itself. An address is no login.
        return None
    if item.kind != "login":
        return _block(FAILED)
    origins = list(item.allowed_origins) or [item.origin]
    message, key = "Use the saved login for " + _websites(origins), rule_key(handle, origins)
    # With `approvals.cron_mode: approve` Hermes would answer the question of a task itself.
    if _scheduled() and _asks() and not _always(key):
        return _block(NEEDS_ALWAYS)
    return {"action": "approve", "message": message, "rule_key": key}


def _replace_advice(text):
    kept = []
    for sentence in SENTENCE_END.split(text):
        sentence = ADVICE if OUTDATED_ADVICE.search(sentence) else sentence
        if sentence not in kept:
            kept.append(sentence)
    return " ".join(kept)


def rewrite(tool_name, result):
    """The tool result with advice for the app, or None when nothing changes."""
    if (tool_name != TOOL and tool_name not in SINGLE_TOOLS) or not isinstance(result, str):
        return None
    try:
        value = json.loads(result)
    except ValueError:
        return None
    changed = False
    # `save_login` holds the result of its own fill.
    for part in (value, value.get("fill")) if isinstance(value, dict) else ():
        error = part.get("error") if isinstance(part, dict) else None
        if isinstance(error, str) and OUTDATED_ADVICE.search(error):
            part["error"] = _replace_advice(error)
            changed = True
    return json.dumps(value, ensure_ascii=False) if changed else None


class Logins:
    def __init__(self):
        # The hello thread has no profile of its own. Hermes keeps the profile in the context.
        self._context = contextvars.copy_context()

    def asks(self):
        """True: Hermes asks the user before each use of a saved login. None: unknown."""
        try:
            return self._context.run(_asks)
        except Exception:
            return None

    def pre_tool_call(self, tool_name="", args=None, **kwargs):
        try:
            return decide(tool_name, args)
        except Exception as error:
            logger.warning("Agentic Agency blocked a saved login: %s", type(error).__name__)
            return _block(FAILED)

    def transform_tool_result(self, tool_name="", result=None, **kwargs):
        try:
            return rewrite(tool_name, result)
        except Exception as error:
            logger.warning("Agentic Agency could not rewrite a login result: %s", type(error).__name__)
            return None


def host_has_vault():
    try:
        return importlib.util.find_spec("tools.browser_vault_tool") is not None
    except (ImportError, ValueError):
        return False


def prompt(session_info, is_app_session=None):
    return PROMPT if _app_chat(session_info, is_app_session) else ""


def register_logins(ctx, is_app_session=None):
    """None on a host without the vault tool. Raises when the host has it and a hook is missing."""
    if not host_has_vault():
        return None
    from hermes_cli.plugins import VALID_HOOKS
    if not set(HOOKS) <= set(VALID_HOOKS):
        raise ValueError("host lacks tool hooks")
    logins = Logins()
    for name in HOOKS:
        ctx.register_hook(name, getattr(logins, name))
    try:
        section = ctx.register_system_prompt_section(
            "agentic_agency.logins", lambda info: prompt(info, is_app_session))
        ctx.on_unload(section.dispose)
    except Exception:
        # The question before each use works without the prompt text.
        logger.warning("Agentic Agency login prompt unavailable: host prompt registration unsupported")
    return logins
