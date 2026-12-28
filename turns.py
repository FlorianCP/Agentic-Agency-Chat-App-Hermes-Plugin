"""Per-turn app instructions and the app chat registry.

The app sends its per-turn instructions with `plugin.agentic_agency.turn.instructions` before
`prompt.submit`, and registers its chats with `plugin.agentic_agency.session.register`.

Hermes stores `api_text` and `pre_llm_call` context in the row's `api_content` and replays it on
every later turn. So the text is added to the provider request only (`llm_request` middleware)
and is never stored. `pre_llm_call` only matches the turn: its user row carries the
`submission_id` of the admission it runs.
"""

from collections import OrderedDict
import hashlib
import logging
from pathlib import Path
import threading
import time

from .delivery import TARGET, atomic_json, diagnostic, file_lock, private_dir, read_json

logger = logging.getLogger(__name__)

MAX_SUBMISSION_ID = 256
MAX_INSTRUCTIONS = 200_000
MAX_FILE_BYTES = 2 * 1024 * 1024  # JSON escapes expand non-ASCII text.
PENDING_SECONDS = 24 * 60 * 60
MAX_PENDING = 200
MAX_SESSIONS = 5000
MAX_ACTIVE = 64

PREFIX = "[App instructions for this turn. The user did not write them.]"
SUFFIX = "[End of app instructions.]"


def _is_tool_result(content):
    return isinstance(content, list) and any(
        isinstance(part, dict) and (part.get("type") == "tool_result" or "toolResult" in part)
        for part in content)


def _text_part(key, content, text):
    types = {part.get("type") for part in content if isinstance(part, dict)}
    if key == "input":  # Responses API
        return {"type": "input_text", "text": text}
    if types - {None}:  # chat completions and Anthropic messages
        return {"type": "text", "text": text}
    return {"text": text}  # Bedrock Converse


def append_instructions(request, instructions):
    """A copy of the provider request with the instructions after this turn's user text, else None."""
    if not isinstance(request, dict):
        return None
    key = next((name for name in ("messages", "input") if isinstance(request.get(name), list)), None)
    if key is None:
        return None
    block = PREFIX + "\n" + instructions + "\n" + SUFFIX
    messages = list(request[key])
    for index in range(len(messages) - 1, -1, -1):
        item = messages[index]
        if not isinstance(item, dict) or item.get("role") != "user":
            continue
        content = item.get("content")
        if _is_tool_result(content):
            continue
        if isinstance(content, str):
            content = content + "\n\n" + block
        elif isinstance(content, list):
            content = content + [_text_part(key, content, block)]
        else:
            return None
        messages[index] = {**item, "content": content}
        return {**request, key: messages}
    return None


class Turns:
    """Pending instructions and the registry live on disk, so a gateway restart keeps them."""

    def __init__(self, home):
        self.root = Path(home) / "agentic_agency"
        private_dir(self.root)
        self.pending = self.root / "turns"
        private_dir(self.pending)
        self.registry = self.root / "app_sessions.json"
        self._active = OrderedDict()  # turn_id -> instructions of a running turn
        self._lock = threading.Lock()
        self.on_app_request = lambda: None  # Runs before each app turn, when the app calls an RPC.

    # Registry

    def _sessions(self):
        try:
            sessions = read_json(self.registry, max_bytes=MAX_FILE_BYTES)["sessions"]
            return [value for value in sessions if isinstance(value, str)]
        except (OSError, ValueError, KeyError, TypeError):
            return []

    def is_app_session(self, session_id):
        return isinstance(session_id, str) and bool(session_id) and session_id in self._sessions()

    def register_session(self, session_id):
        if not isinstance(session_id, str) or not TARGET.fullmatch(session_id):
            raise ValueError("invalid session")
        with file_lock(self.root / "app_sessions.lock"):
            sessions = self._sessions()
            if session_id in sessions:
                return
            atomic_json(self.registry, {"sessions": (sessions + [session_id])[-MAX_SESSIONS:]},
                        max_bytes=MAX_FILE_BYTES)

    # RPC handlers: `handler(params, *, session_id)`.

    def rpc_register(self, params, *, session_id=None, **kwargs):
        self.register_session(session_id)
        self.on_app_request()
        return {"status": "registered"}

    def rpc_instructions(self, params, *, session_id=None, **kwargs):
        submission_id = params.get("submission_id")
        instructions = params.get("instructions")
        if not isinstance(submission_id, str) or not 0 < len(submission_id) <= MAX_SUBMISSION_ID:
            raise ValueError("invalid submission_id")
        if not isinstance(instructions, str) or not 0 < len(instructions) <= MAX_INSTRUCTIONS:
            raise ValueError("invalid instructions")
        self.register_session(session_id)
        self.on_app_request()
        self._prune()
        atomic_json(self._path(submission_id), {
            "submission_id": submission_id, "session_id": session_id,
            "instructions": instructions, "created_at": time.time()}, max_bytes=MAX_FILE_BYTES)
        return {"status": "stored"}

    def _path(self, submission_id):
        return self.pending / (hashlib.sha256(submission_id.encode()).hexdigest() + ".json")

    def _prune(self):
        entries = []
        for path in self.pending.glob("*.json"):
            try:
                entries.append((path.stat().st_mtime, path))
            except FileNotFoundError:
                continue
        entries.sort(reverse=True)
        cutoff = time.time() - PENDING_SECONDS
        for index, (modified, path) in enumerate(entries):
            if modified < cutoff or index >= MAX_PENDING - 1:
                path.unlink(missing_ok=True)

    # Host hooks

    def pre_llm_call(self, session_id="", turn_id="", conversation_history=None, **kwargs):
        """Claim the pending instructions of this turn's submission. Returns no context."""
        try:
            row = next((item for item in reversed(conversation_history or [])
                        if isinstance(item, dict) and item.get("role") == "user"), None)
            submission_id = ((row or {}).get("display_metadata") or {}).get("submission_id")
            if not isinstance(submission_id, str) or not submission_id or not turn_id:
                return None
            path = self._path(submission_id)
            try:
                record = read_json(path, max_bytes=MAX_FILE_BYTES)
            except FileNotFoundError:
                return None
            path.unlink(missing_ok=True)
            if time.time() - record["created_at"] >= PENDING_SECONDS:
                return None
            with self._lock:
                self._active[turn_id] = record["instructions"]
                while len(self._active) > MAX_ACTIVE:
                    self._active.popitem(last=False)
            # A rotated session id still belongs to the same app chat.
            self.register_session(session_id)
        except Exception as error:
            logger.warning("Agentic Agency could not match turn instructions: %s", type(error).__name__)
        return None

    def llm_request(self, request=None, turn_id="", session_id="", api_call_count=None, **kwargs):
        """Add the instructions to every provider request of the turn (wire only)."""
        with self._lock:
            instructions = self._active.get(turn_id)
        if not instructions:
            return None
        rewritten = append_instructions(request, instructions)
        if rewritten is None:
            diagnostic("turns.instructions_skipped", session_id=session_id, reason="no_user_message")
            return None
        diagnostic("turns.instructions_applied", session_id=session_id, turn_id=turn_id,
                   api_call=api_call_count, chars=len(instructions))
        return {"request": rewritten, "source": "agentic_agency", "reason": "turn_instructions"}


def register_turns(ctx, home):
    """Register the two RPC methods, the hook and the middleware, or raise."""
    required = ("register_rpc", "register_hook", "register_middleware")
    if not all(callable(getattr(ctx, name, None)) for name in required):
        raise ValueError("host lacks plugin RPC support")
    turns = Turns(home)
    ctx.register_rpc("turn.instructions", turns.rpc_instructions)
    ctx.register_rpc("session.register", turns.rpc_register)
    ctx.register_hook("pre_llm_call", turns.pre_llm_call)
    ctx.register_middleware("llm_request", turns.llm_request)
    return turns
